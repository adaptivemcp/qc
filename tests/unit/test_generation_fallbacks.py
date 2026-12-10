"""Fail-closed strategy resolution (SPEC 9.1/9.6).

`docs/synthetic-data.md`: "Fail closed — `unsupported-field` error unless `--allow-fallbacks`
is passed (recorded as a strategy fallback)". The refusal and the recorded fallback are two
outputs of the same branch, and neither was exercised through the real plan → generate path.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from qc.application.generation import create_plan, run_generation
from qc.application.runtime import Runtime
from qc.application.sources import SourceRegistry
from qc.artifacts.profiles import save_profile
from qc.domain.enums import Confidence, LogicalType, Measurement, SamplingMethod
from qc.domain.errors import GenerationError
from qc.domain.models import (
    ColumnProfile,
    DatasetRef,
    DatasetSchema,
    FalsyStats,
    ProfileArtifact,
    SourceConfig,
)


def column(name: str, logical: LogicalType) -> ColumnProfile:
    return ColumnProfile(
        column_id=f"t#{name}",
        name=name,
        ordinal=0,
        source_type="test",
        logical_type=logical,
        type_confidence=Confidence.HIGH,
        nullable_declared=True,
        row_count_seen=10,
        falsy=FalsyStats(null_count=0, null_measurement=Measurement.EXACT, empty_string_count=0),
        confidence=Confidence.HIGH,
        sampling_method=SamplingMethod.FIXTURE,
        sample_size=10,
    )


def project_with_profile(tmp_path: Path) -> tuple[Runtime, str]:
    """A project whose profile has one column no strategy supports."""
    root = tmp_path / "proj"
    (root / "policies").mkdir(parents=True)
    (root / "qc.toml").write_text('version = 1\ndefault_policy = "strict-local"\n')
    (root / "policies" / "strict-local.yaml").write_text(
        """
name: strict-local
defaults:
  source_access: deny
sources:
  demo:
    access: read
    datasets: [t]
""",
        encoding="utf-8",
    )
    rt = Runtime(root=root)
    source = SourceConfig(name="demo", connector="fixture", connection_ref="env:QC_UNUSED")
    SourceRegistry(rt.paths.sources_file).add(source)

    artifact = ProfileArtifact(
        tool_version="test",
        source_id=source.id,
        source_fingerprint="fp",
        schema_fingerprint="fp",
        dataset=DatasetRef(source_id=source.id, name="t"),
        dataset_schema=DatasetSchema(
            dataset=DatasetRef(source_id=source.id, name="t"),
            source_fingerprint="fp",
            columns=[],
        ),
        columns=[column("label", LogicalType.STRING), column("blob", LogicalType.BINARY)],
        row_count=10,
        row_count_measurement=Measurement.EXACT,
    )
    path = save_profile(rt.paths.profiles, artifact)
    rt.state.index_profile(artifact, path)
    return rt, artifact.profile_id


def plan_file_for(rt: Runtime, profile_id: str, tmp_path: Path) -> Path:
    plan = create_plan(rt, profile_ref=profile_id, rows=3, seed=1)
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan.json_safe()), encoding="utf-8")
    return path


def test_an_unsupported_column_fails_closed_without_allow_fallbacks(tmp_path: Path) -> None:
    rt, profile_id = project_with_profile(tmp_path)
    plan_file = plan_file_for(rt, profile_id, tmp_path)
    output = tmp_path / "out.jsonl"

    with pytest.raises(GenerationError) as caught:
        asyncio.run(run_generation(rt, plan_file=plan_file, output=output))

    assert "no strategy can generate column 'blob'" in caught.value.message
    assert "logical_type=binary" in caught.value.message
    assert "--allow-fallbacks" in caught.value.message
    # Fail closed: nothing half-written is left behind.
    assert not output.exists()


def test_allow_fallbacks_records_the_fallback_and_fills_null(tmp_path: Path) -> None:
    rt, profile_id = project_with_profile(tmp_path)
    plan_file = plan_file_for(rt, profile_id, tmp_path)
    output = tmp_path / "out.jsonl"

    result = asyncio.run(
        run_generation(rt, plan_file=plan_file, output=output, allow_fallbacks=True)
    )

    report = result["report"]
    assert report.strategy_fallbacks == ["blob"]
    assert any("fallback strategies used for: blob" in warning for warning in report.warnings)
    rows = [
        json.loads(line) for line in Path(result["output"]).read_text(encoding="utf-8").splitlines()
    ]
    assert rows
    # The documented fallback is a type-aware generic; for a binary column that is null.
    assert all(row["blob"] is None for row in rows)
    assert all(row["label"] is not None for row in rows)
