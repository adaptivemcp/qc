"""A positive byte budget refuses probes once the bytes a connector reports add up.

`docs/policies.md` scopes `max_bytes` to what a probe *reports or estimates*: the fixture
connector reports none, so its byte budget is a no-op (pinned in the CLI journey). The branch
that does bind — accumulated `bytes_returned` crossing the cap — had no test, because no
bundled connector reports bytes. A subclass makes the fixture report them.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path

from qc.config.policies import parse_policy
from qc.connectors.base import ProfileQueryResult
from qc.connectors.fixture import FixtureConnector
from qc.domain.enums import Budget
from qc.domain.models import DatasetRef, SourceConfig
from qc.profiling.engine import Profiler, ProfileSettings
from qc.security.policy import PolicyEngine

ROWS = [
    {"id": 1, "name": "a", "email": "a@x.io", "country": "DE"},
    {"id": 2, "name": "b", "email": "b@y.io", "country": "FR"},
    {"id": 3, "name": "c", "email": "c@z.io", "country": "US"},
]

BYTES_PER_QUERY = 40


class ByteReportingConnector(FixtureConnector):
    """The fixture, but every aggregate result claims `BYTES_PER_QUERY` bytes."""

    async def execute_profile_query(self, source, query):  # type: ignore[no-untyped-def]
        result: ProfileQueryResult = await super().execute_profile_query(source, query)
        return replace(result, bytes_returned=BYTES_PER_QUERY)


def _policy() -> PolicyEngine:
    return PolicyEngine(
        parse_policy(
            """
name: test
sources:
  fixtures:
    access: read
    datasets: [people.jsonl]
"""
        )
    )


def _profile(root: Path, budget: Budget):  # type: ignore[no-untyped-def]
    connector = ByteReportingConnector(root)
    source = SourceConfig(
        name="fixtures", connector="fixture", connection_ref="env:QC_FIXTURE_ROOT_NOT_USED"
    )
    dataset = DatasetRef(source_id="src", name="people.jsonl", locator="people.jsonl")

    async def run():  # type: ignore[no-untyped-def]
        try:
            profiler = Profiler(connector, _policy())
            return await profiler.profile(
                source, dataset, ProfileSettings(sample_size=10, budget=budget)
            )
        finally:
            await connector.close()

    return asyncio.run(run())


def test_a_positive_byte_budget_stops_probes_once_the_reported_bytes_add_up(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data"
    root.mkdir()
    (root / "people.jsonl").write_text("\n".join(json.dumps(row) for row in ROWS))

    result = _profile(root, Budget(max_bytes=2 * BYTES_PER_QUERY))

    # Two probes fit exactly at the boundary (2 * 40 bytes); the third is refused.
    assert result.budget_usage.bytes >= 2 * BYTES_PER_QUERY
    assert any(d.reason == "budget_gate" and not d.selected for d in result.decisions)
    # The refusal is recorded, and the budget it ran under is in the artifact.
    assert result.artifact.incomplete_checks
    assert result.artifact.budget.max_bytes == 2 * BYTES_PER_QUERY
    # And it really is the byte budget: a run with room to spare does not refuse.
    roomy = _profile(root, Budget(max_bytes=1024))
    assert not any(d.reason == "budget_gate" for d in roomy.decisions)
