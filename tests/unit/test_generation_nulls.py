"""Nulls are reproduced by the null-rate path, not a second time by a category.

A categorical column's top-k includes a falsy group for NULL (display `None`). The sampler mapped
that group to `None` *and* `run_generation` emitted `None` at the profile's null rate, so a column
observed as 20% null generated about 35% nulls.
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
    CategorySummary,
    ColumnProfile,
    DatasetRef,
    DatasetSchema,
    FalsyStats,
    ProfileArtifact,
    SourceConfig,
)


def project_with_category_column(tmp_path: Path) -> tuple[Runtime, str]:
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
        column_id="t#status",
        name="status",
        ordinal=0,
        source_type="text",
        logical_type=LogicalType.CATEGORICAL_STRING,
        type_confidence=Confidence.HIGH,
        nullable_declared=True,
        row_count_seen=100,
        falsy=FalsyStats(null_count=20, null_measurement=Measurement.EXACT, empty_string_count=0),
        distinct_count=2,
        unique=False,
        unique_measurement=Measurement.UNKNOWN,
        top_categories=[
            CategorySummary(value_key="v_null", display=None, count=20, is_falsy_variant=True),
            CategorySummary(value_key="v_a", display="a", count=80),
        ],
        confidence=Confidence.HIGH,
        sampling_method=SamplingMethod.FIXTURE,
        sample_size=100,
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
        row_count=100,
        row_count_measurement=Measurement.EXACT,
    )
    path = save_profile(rt.paths.profiles, artifact)
    rt.state.index_profile(artifact, path)
    return rt, artifact.profile_id


def test_a_categorical_null_group_is_not_counted_twice(tmp_path: Path) -> None:
    rt, profile_id = project_with_category_column(tmp_path)
    plan = create_plan(rt, profile_ref=profile_id, rows=400, seed=1)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan.json_safe()), encoding="utf-8")

    result = asyncio.run(run_generation(rt, plan_file=plan_file, output=tmp_path / "out.jsonl"))
    rows = [
        json.loads(line) for line in Path(result["output"]).read_text(encoding="utf-8").splitlines()
    ]

    nulls = sum(1 for row in rows if row["status"] is None)
    # The profile says 20% null; the documented null-rate tolerance is 5 points.
    assert 0.15 <= nulls / len(rows) <= 0.25
    # Every non-null row is the observed category, sampled by frequency.
    assert {row["status"] for row in rows if row["status"] is not None} == {"a"}
