"""The sanitize preview's column set is the whole file, not its first row."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from qc.application.sanitize import export_rows, preview_rows
from qc.domain.enums import ColumnAction
from qc.domain.errors import PolicyDeniedError, ValidationError
from qc.domain.models import ColumnPolicy


class _Policy:
    version = 1
    export_allowed = True
    budget = SimpleNamespace(max_rows=1000)

    def dataset_permitted(self, source: str, qualified: str) -> bool:
        return True


class _Engine:
    def __init__(self, actions: dict[str, ColumnPolicy]) -> None:
        self.policy = _Policy()
        self.actions = actions

    def require(self, operation: Any, context: Any) -> Any:
        return SimpleNamespace(verdict="allow")

    def check(self, operation: Any, context: Any) -> Any:
        return SimpleNamespace(allowed=False)

    def columns_needing_review(self, source: str, columns: list[str]) -> list[str]:
        return [column for column in columns if column not in self.actions]

    def column_action(self, source: str, column: str) -> ColumnPolicy:
        return self.actions.get(column, ColumnPolicy(action=ColumnAction.MANUAL_REVIEW))


class _Connector:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def sample_rows(self, config: Any, request: Any) -> Any:
        for row in self.rows:
            yield SimpleNamespace(values=row)

    async def close(self) -> None:
        return None


class _Audit:
    def record(self, *args: Any, **kwargs: Any) -> None:
        return None


class _Runtime:
    def __init__(self, rows: list[dict[str, Any]], actions: dict[str, ColumnPolicy]) -> None:
        self.connector = _Connector(rows)
        self.engine_ = _Engine(actions)
        self.audit = _Audit()
        self.ceiling = SimpleNamespace(max_rows=1000)

    def engine(self, name: str | None = None) -> _Engine:
        return self.engine_

    def source(self, name: str) -> Any:
        return SimpleNamespace(id="src", name=name, connector="fixture")

    def connector_for(self, config: Any) -> _Connector:
        return self.connector


def _preview(rows: list[dict[str, Any]], actions: dict[str, ColumnPolicy]) -> dict[str, Any]:
    return asyncio.run(
        preview_rows(
            _Runtime(rows, actions),  # type: ignore[arg-type]
            source="fixtures",
            dataset="rows.jsonl",
            policy_name="p",
            limit=10,
            inline=False,
        )
    )


def test_a_column_that_appears_after_the_first_row_is_transformed() -> None:
    # The first row omits `nickname`; the policy keeps it. Taking `rows[0].keys()` meant the
    # action was never consulted and the value was silently nulled.
    rows = [{"name": "a"}, {"name": "b", "nickname": "bee"}]
    actions = {
        "name": ColumnPolicy(action=ColumnAction.KEEP),
        "nickname": ColumnPolicy(action=ColumnAction.KEEP),
    }

    result = _preview(rows, actions)

    assert result["rows"][1]["nickname"] == "bee"
    assert result["blocked"] == []


def _export(
    rows: list[dict[str, Any]],
    actions: dict[str, ColumnPolicy],
    output: Any,
    *,
    fmt: str = "jsonl",
) -> Any:
    return asyncio.run(
        export_rows(
            _Runtime(rows, actions),  # type: ignore[arg-type]
            source="fixtures",
            dataset="rows.jsonl",
            policy_name="p",
            output=output,
            fmt=fmt,
            write_manifest=False,
        )
    )


def test_an_explicit_manual_review_column_blocks_the_export(tmp_path: Any) -> None:
    # docs/policies.md: `manual_review` blocks export until a human decides. The export used to
    # null the column and write the file (and `blocked` was empty for an explicit entry, because
    # only *missing* columns were counted as needing review).
    output = tmp_path / "out.jsonl"
    actions = {
        "name": ColumnPolicy(action=ColumnAction.KEEP),
        "secret": ColumnPolicy(action=ColumnAction.MANUAL_REVIEW),
    }

    with pytest.raises(PolicyDeniedError) as caught:
        _export([{"name": "a", "secret": "s"}], actions, output)

    assert "secret" in str(caught.value)
    assert not output.exists()


def test_an_unlisted_column_blocks_the_export(tmp_path: Any) -> None:
    output = tmp_path / "out.jsonl"
    actions = {"name": ColumnPolicy(action=ColumnAction.KEEP)}

    with pytest.raises(PolicyDeniedError) as caught:
        _export([{"name": "a", "secret": "s"}], actions, output)

    assert "secret" in str(caught.value)
    assert not output.exists()


@pytest.mark.parametrize("fmt", ["jsonl", "csv"])
def test_an_export_with_every_column_dropped_is_refused(tmp_path: Any, fmt: str) -> None:
    # The file would be `{}` records (JSONL) or blank lines with no header (CSV): no data, and
    # not a well-formed CSV. Reporting "2 rows" for that is a false success.
    output = tmp_path / f"out.{fmt}"
    actions = {
        "name": ColumnPolicy(action=ColumnAction.DROP),
        "secret": ColumnPolicy(action=ColumnAction.DROP),
    }

    with pytest.raises(ValidationError) as caught:
        _export([{"name": "a", "secret": "s"}], actions, output, fmt=fmt)

    assert "no columns remain" in str(caught.value)
    assert not output.exists()


def test_a_partial_drop_exports_the_remaining_column(tmp_path: Any) -> None:
    output = tmp_path / "out.jsonl"
    actions = {
        "name": ColumnPolicy(action=ColumnAction.KEEP),
        "secret": ColumnPolicy(action=ColumnAction.DROP),
    }

    result = _export([{"name": "a", "secret": "s"}], actions, output)

    assert result["rows"] == 1
    text = output.read_text(encoding="utf-8")
    assert '"name": "a"' in text
    assert "secret" not in text


def test_a_fully_reviewed_policy_exports(tmp_path: Any) -> None:
    output = tmp_path / "out.jsonl"
    actions = {
        "name": ColumnPolicy(action=ColumnAction.KEEP),
        "secret": ColumnPolicy(action=ColumnAction.MASK),
    }

    result = _export([{"name": "a", "secret": "s"}], actions, output)

    assert result["rows"] == 1
    assert '"secret": "*"' in output.read_text(encoding="utf-8")


def test_a_later_only_unreviewed_column_is_reported_blocked() -> None:
    rows = [{"name": "a"}, {"name": "b", "secret": "s"}]
    actions = {"name": ColumnPolicy(action=ColumnAction.KEEP)}

    result = _preview(rows, actions)

    assert result["blocked"] == ["secret"]
    assert result["rows"][1]["secret"] is None
    assert result["warnings"]
