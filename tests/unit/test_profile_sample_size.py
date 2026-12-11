"""A negative sample size is refused before anything runs.

`sample_size > 0` is what turns sampling on, so `-5` silently produced an aggregates-only
profile and then recorded `profile_config.sample_size = -5` — a number the artifact cannot
honour and nothing warned about. Zero stays legal: it is a real request for aggregates only,
and the representativeness record says "no sampling was performed".
"""

from __future__ import annotations

from pathlib import Path

import pytest

from qc.config.policies import parse_policy
from qc.connectors.fixture import FixtureConnector
from qc.domain.errors import InvalidArgumentsError
from qc.domain.models import DatasetRef, SourceConfig
from qc.profiling.engine import Profiler, ProfileSettings
from qc.security.policy import PolicyEngine


def _setup(root: Path) -> tuple[FixtureConnector, Profiler]:
    data = root / "data"
    data.mkdir()
    (data / "x.jsonl").write_text('{"a": 1}\n{"a": 2}\n', encoding="utf-8")
    policy = PolicyEngine(
        parse_policy(
            """
name: t
sources:
  src:
    access: read
    datasets: [x.jsonl]
"""
        )
    )
    connector = FixtureConnector(data)
    return connector, Profiler(connector, policy)


@pytest.mark.asyncio
async def test_a_negative_sample_size_is_refused(tmp_path: Path) -> None:
    _, profiler = _setup(tmp_path)

    with pytest.raises(InvalidArgumentsError) as raised:
        await profiler.profile(
            SourceConfig(name="src", connector="fixture", connection_ref="env:NOT_USED"),
            DatasetRef(source_id="src", name="x.jsonl", locator="x.jsonl"),
            ProfileSettings(sample_size=-5),
        )

    assert "sample_size" in str(raised.value)


@pytest.mark.asyncio
async def test_zero_is_a_real_request_for_aggregates_only(tmp_path: Path) -> None:
    # The refusal must not swallow the documented-adjacent "do not sample" mode.
    connector, profiler = _setup(tmp_path)
    try:
        result = await profiler.profile(
            SourceConfig(name="src", connector="fixture", connection_ref="env:NOT_USED"),
            DatasetRef(source_id="src", name="x.jsonl", locator="x.jsonl"),
            ProfileSettings(sample_size=0),
        )
    finally:
        await connector.close()

    assert result.artifact.profile_config["sample_size"] == 0
    assert result.artifact.representativeness is not None
    assert result.artifact.representativeness.sampled_rows == 0
