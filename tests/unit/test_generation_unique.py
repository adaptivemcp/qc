"""Unique integer columns are drawn without replacement.

`_ensure_unique` rejected sampled collisions and retried up to 100 times. That cannot fill the
last slots of a tight range: with 100 unique ids in `[1, 100]` the final value needs ~100 draws
on average, and 3 of 5 seeds failed a *feasible* plan with "could not produce a unique value for
column 'id' within 100 attempts". The pool makes the run deterministic.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from qc.application.generation import create_plan, run_generation
from qc.application.runtime import Runtime
from qc.application.sources import SourceRegistry
from qc.artifacts.profiles import save_profile
from qc.domain.enums import Confidence, LogicalType, Measurement, SamplingMethod
from qc.domain.models import (
    ColumnProfile,
    DatasetRef,
    DatasetSchema,
    FalsyStats,
    NumericSummary,
    ProfileArtifact,
    SourceConfig,
)


def project_with_id_column(tmp_path: Path, values: int) -> tuple[Runtime, str]:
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

    column = ColumnProfile(
        column_id="t#id",
        name="id",
        ordinal=0,
        source_type="integer",
        logical_type=LogicalType.INTEGER,
        type_confidence=Confidence.HIGH,
        nullable_declared=False,
        row_count_seen=values,
        falsy=FalsyStats(null_count=0, null_measurement=Measurement.EXACT, empty_string_count=0),
        distinct_count=values,
        unique=True,
        unique_measurement=Measurement.EXACT,
        numeric=NumericSummary(
            minimum="1",
            maximum=str(values),
            measurement=Measurement.EXACT,
        ),
        confidence=Confidence.HIGH,
        sampling_method=SamplingMethod.FIXTURE,
        sample_size=values,
    )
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
        columns=[column],
        row_count=values,
        row_count_measurement=Measurement.EXACT,
    )
    path = save_profile(rt.paths.profiles, artifact)
    rt.state.index_profile(artifact, path)
    return rt, artifact.profile_id


def test_a_tight_unique_integer_range_fills_every_row(tmp_path: Path) -> None:
    # Seed 1 failed before the pool existed ("could not produce a unique value … within 100
    # attempts"): the plan is feasible, so that was a false failure.
    rt, profile_id = project_with_id_column(tmp_path, values=100)
    plan = create_plan(rt, profile_ref=profile_id, rows=100, seed=1)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan.json_safe()), encoding="utf-8")

    result = asyncio.run(run_generation(rt, plan_file=plan_file, output=tmp_path / "out.jsonl"))
    ids = [
        json.loads(line)["id"]
        for line in Path(result["output"]).read_text(encoding="utf-8").splitlines()
    ]

    assert len(ids) == 100
    assert len(set(ids)) == 100
    # The pool is the observed range: nothing invented outside it.
    assert set(ids) == set(range(1, 101))


def test_the_same_seed_produces_the_same_rows(tmp_path: Path) -> None:
    rt, profile_id = project_with_id_column(tmp_path, values=20)
    plan = create_plan(rt, profile_ref=profile_id, rows=20, seed=3)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan.json_safe()), encoding="utf-8")

    first = asyncio.run(run_generation(rt, plan_file=plan_file, output=tmp_path / "a.jsonl"))
    second = asyncio.run(run_generation(rt, plan_file=plan_file, output=tmp_path / "b.jsonl"))

    assert Path(first["output"]).read_text() == Path(second["output"]).read_text()
