"""`length_stats` percentiles: one nearest-rank definition, and the connector that used it.

The fixture, Google Sheets and Lark Sheets connectors computed these in Python — `len // 2`
for p50 and `int(0.9 * n) - 1` for p90 — while SQLite documented nearest-rank `ceil(n*p)`.
Two values disagreed: for lengths 1..10 the fixture reported p50 = 6 where SQLite reports 5,
and a two-row sample reported its *minimum* as p90.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qc.connectors.base import ProfileQuery
from qc.connectors.fixture import FixtureConnector
from qc.connectors.percentiles import nearest_rank, nearest_rank_index
from qc.domain.models import DatasetRef, SourceConfig


def test_nearest_rank_matches_the_definition_sqlite_asserts() -> None:
    # `tests/unit/test_sqlite_connector.py` pins these for the same 1..10 sample.
    ten = list(range(1, 11))

    assert nearest_rank(ten, 0.5) == 5
    assert nearest_rank(ten, 0.9) == 9


def test_a_two_row_sample_reports_its_maximum_as_p90() -> None:
    # `int(0.9 * 2) - 1` is index 0, so the minimum was reported as the 90th percentile.
    assert nearest_rank([1, 10], 0.9) == 10
    # Nearest-rank p50 of two values is the lower one, not the upper one.
    assert nearest_rank([1, 10], 0.5) == 1


@pytest.mark.parametrize(
    ("count", "p", "expected"),
    [(1, 0.5, 0), (1, 0.9, 0), (2, 0.9, 1), (3, 0.9, 2), (4, 0.5, 1), (10, 0.5, 4), (10, 0.9, 8)],
)
def test_nearest_rank_indices(count: int, p: float, expected: int) -> None:
    assert nearest_rank_index(count, p) == expected


def test_refuses_an_empty_sample_or_an_impossible_percentile() -> None:
    with pytest.raises(ValueError):
        nearest_rank_index(0, 0.5)
    for p in (0, -0.1, 1.1):
        with pytest.raises(ValueError):
            nearest_rank_index(10, p)


def _root(tmp_path: Path, lengths: list[int]) -> Path:
    (tmp_path / "rows.jsonl").write_text(
        "\n".join(json.dumps({"label": "x" * n}) for n in lengths), encoding="utf-8"
    )
    return tmp_path


async def _length_stats(root: Path) -> dict[str, int]:
    config = SourceConfig(name="src", connector="fixture", connection_ref="env:NOT_USED")
    connector = FixtureConnector(root)
    try:
        result = await connector.execute_profile_query(
            config,
            ProfileQuery(
                kind="length_stats",
                dataset=DatasetRef(source_id="src", name="rows.jsonl", locator="rows.jsonl"),
                params={"column": "label"},
            ),
        )
    finally:
        await connector.close()
    return result.data


@pytest.mark.asyncio
async def test_the_fixture_connector_agrees_with_sqlite(tmp_path: Path) -> None:
    data = await _length_stats(_root(tmp_path, list(range(1, 11))))

    assert data["p50"] == 5
    assert data["p90"] == 9


@pytest.mark.asyncio
async def test_the_fixture_connector_does_not_report_the_minimum_as_p90(tmp_path: Path) -> None:
    data = await _length_stats(_root(tmp_path, [1, 10]))

    assert data["min"] == 1
    assert data["p90"] == 10
    assert data["p90"] == data["max"]
