"""MySQL's `length_stats` percentiles use the same nearest-rank offsets as SQLite.

MySQL 8 has no `percentile_cont`, so the connector reads the p50/p90 rows with
`ORDER BY 1 LIMIT 1 OFFSET ?`. Those offsets were `total // 2` and `int(total * 0.9)` (0-based),
which return the upper middle and, for a ten-row sample, the maximum as p90 — one rank above
the `ceil(n*p)` definition SQLite documents.
"""

from __future__ import annotations

import pytest

from qc.connectors.base import ProfileQuery
from qc.connectors.mysql import MySQLConnector
from qc.domain.models import DatasetRef, SourceConfig


class _FakeFetch:
    """Answers the four queries `length_stats` issues, recording each call."""

    def __init__(self, total: int) -> None:
        self.total = total
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    async def __call__(
        self, config: SourceConfig, sql: str, params: tuple[object, ...] = ()
    ) -> list[tuple[object, ...]]:
        self.calls.append((sql, params))
        if sql.startswith("SELECT MIN(CHAR_LENGTH"):
            return [(1, self.total)]
        if sql.startswith("SELECT COUNT(*)"):
            return [(self.total,)]
        return [(1,)]

    @property
    def offsets(self) -> list[object]:
        return [params[-1] for sql, params in self.calls if sql.rstrip().endswith("OFFSET %s")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("total", "expected"), [(10, [4, 8]), (2, [0, 1]), (1, [0, 0])])
async def test_offsets_are_nearest_rank(total: int, expected: list[int]) -> None:
    connector = MySQLConnector()
    fake = _FakeFetch(total)
    connector._fetch = fake  # type: ignore[method-assign]

    config = SourceConfig(
        name="src", connector="mysql", connection_ref="env:NOT_USED", default_schema="db"
    )
    await connector.execute_profile_query(
        config,
        ProfileQuery(
            kind="length_stats",
            dataset=DatasetRef(source_id="src", name="t", locator="db.t"),
            params={"column": "s"},
        ),
    )

    assert fake.offsets == expected
