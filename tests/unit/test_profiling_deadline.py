"""The runtime deadline bounds profiling, and a zero budget means "none allowed".

`docs/operations.md` said budget/runtime deadlines abort profiling, and `docs/policies.md`
said a zero budget means "none allowed, not unlimited". What ships: the deadline is checked
*before* each probe, so it stops new probes — an in-flight query is not interrupted, the
connector timeout owns that — and the profile completes with the skipped probes recorded in
`incomplete_checks`. A declared `0` used to fall back to the policy ceiling because of an
`or`, which is the opposite of "none allowed".

The clock is injected, so crossing the deadline is arithmetic rather than a sleep.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from qc.connectors.fixture import FixtureConnector
from qc.domain.enums import Budget
from qc.profiling.engine import Profiler, ProfileSettings


class ClockedConnector(FixtureConnector):
    """Advances a fake clock once per aggregate probe, standing in for query time."""

    def __init__(self, root: Path, clock: list[float], step: float) -> None:
        super().__init__(root)
        self._clock = clock
        self._step = step

    async def execute_profile_query(self, source, query):  # type: ignore[no-untyped-def]
        result = await super().execute_profile_query(source, query)
        self._clock[0] += self._step
        return result


@pytest.fixture
def project(tmp_path: Path, edge_rows: list[dict]) -> Path:
    """A fixture source plus a policy that can read it."""
    root = tmp_path / "proj"
    (root / "data").mkdir(parents=True)
    (root / "data" / "people.jsonl").write_text(
        "\n".join(json.dumps(r) for r in edge_rows), encoding="utf-8"
    )
    (root / "policies").mkdir()
    (root / "policies" / "strict-local.yaml").write_text(
        """
name: strict-local
sources:
  demo:
    access: read
    datasets: [people.jsonl]
""",
        encoding="utf-8",
    )
    (root / "qc.toml").write_text("version = 1\n", encoding="utf-8")
    return root


def _profile(project: Path, clock: list[float], *, step: float, runtime_budget: float):  # type: ignore[no-untyped-def]
    from qc.application.runtime import Runtime
    from qc.application.sources import SourceRegistry
    from qc.cli.app import _parse_dataset_ref
    from qc.domain.models import SourceConfig

    rt = Runtime(root=project)
    SourceRegistry(project / "sources.json").add(
        SourceConfig(
            name="demo",
            connector="fixture",
            connection_ref="env:QC_UNUSED",
            options={"root": str(project / "data")},
        )
    )
    cfg = rt.source("demo")

    async def run():  # type: ignore[no-untyped-def]
        connector = ClockedConnector(project / "data", clock, step)
        try:
            profiler = Profiler(connector, rt.engine(), now=lambda: clock[0])
            settings = ProfileSettings(
                sample_size=50, budget=Budget(max_runtime_seconds=runtime_budget)
            )
            return await profiler.profile(cfg, _parse_dataset_ref(cfg, "people.jsonl"), settings)
        finally:
            await connector.close()

    return asyncio.run(run())


def test_the_deadline_stops_new_probes_and_records_them(project: Path) -> None:
    # Sampling counts as one query; the first aggregate probe takes 90s of a 60s budget, so
    # every later probe is refused before it runs.
    result = _profile(project, [0.0], step=90.0, runtime_budget=60.0)

    assert result.budget_usage.queries == 2
    refused = [d for d in result.decisions if d.reason == "runtime_deadline"]
    assert refused, "the skipped probes must say why"
    assert all(not d.selected for d in refused)
    # Skipping is recorded on the artifact, not silent (operations.md's promise).
    assert result.artifact.incomplete_checks


def test_a_request_cannot_widen_the_runtime_budget_past_the_ceiling(project: Path) -> None:
    # docs/policies.md: every budget is "narrowed by the server ceiling", and the ceiling is
    # a "hard cap" that a request can only narrow further. The request used to win outright
    # for the runtime budget, so asking for an hour beat a server cap of five seconds.
    (project / "qc.toml").write_text(
        "version = 1\n[budgets]\nmax_runtime_seconds = 5\n", encoding="utf-8"
    )

    # 90s per probe against a 5s cap: sampling runs, then every aggregate probe is late.
    # Under the old behaviour the request's 3600s applied and nothing was refused.
    result = _profile(project, [0.0], step=90.0, runtime_budget=3600.0)

    assert result.artifact.budget.max_runtime_seconds == 5
    assert any(d.reason == "runtime_deadline" for d in result.decisions)
    assert result.artifact.incomplete_checks


def test_a_zero_runtime_budget_allows_no_probe(project: Path) -> None:
    # docs/policies.md: "0 means 'none allowed', not 'unlimited'". The deadline is *now*, so
    # the first probe is already too late; before the fix, `0 or max_runtime` re-enabled the
    # policy's 120s and probes ran.
    result = _profile(project, [0.0], step=1.0, runtime_budget=0.0)

    # Only the sampling read remains; every aggregate probe was refused by the deadline.
    assert result.budget_usage.queries == 1
    assert any(d.reason == "runtime_deadline" for d in result.decisions)
