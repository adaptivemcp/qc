"""Categorical privacy in generated output (SPEC 9.2, 9.5).

`docs/synthetic-data.md` claimed "generated distributions include an `__other__` bucket rather
than rare individuals". Generation never emits such a bucket: the profile's surviving
categories are the whole value space, and a category outside it is folded into `__other__`
only in the *fidelity metric*. These tests pin that split, because "the tail is measured" and
"the tail is emitted" are different promises.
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
from qc.generation.validation import validate_generation


def categorical_column(categories: dict[str, int], rows: int = 100) -> ColumnProfile:
    return ColumnProfile(
        column_id="t#plan",
        name="plan",
        ordinal=0,
        source_type="test",
        logical_type=LogicalType.CATEGORICAL_STRING,
        type_confidence=Confidence.HIGH,
        nullable_declared=False,
        row_count_seen=rows,
        falsy=FalsyStats(null_count=0, null_measurement=Measurement.EXACT, empty_string_count=0),
        distinct_count=len(categories),
        top_categories=[
            CategorySummary(value_key=name, display=name, count=count)
            for name, count in categories.items()
        ],
        confidence=Confidence.HIGH,
        sampling_method=SamplingMethod.FIXTURE,
        sample_size=rows,
    )


def project_with_profile(tmp_path: Path) -> tuple[Runtime, str]:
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
        # Only the categories that survived profile-time suppression are present.
        columns=[categorical_column({"pro": 70, "free": 30})],
        row_count=100,
        row_count_measurement=Measurement.EXACT,
    )
    path = save_profile(rt.paths.profiles, artifact)
    rt.state.index_profile(artifact, path)
    return rt, artifact.profile_id


def test_generated_categories_are_the_surviving_ones_and_never_an_other_bucket(
    tmp_path: Path,
) -> None:
    rt, profile_id = project_with_profile(tmp_path)
    plan = create_plan(rt, profile_ref=profile_id, rows=200, seed=5)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan.json_safe()), encoding="utf-8")

    result = asyncio.run(run_generation(rt, plan_file=plan_file, output=tmp_path / "out.jsonl"))
    rows = [
        json.loads(line) for line in Path(result["output"]).read_text(encoding="utf-8").splitlines()
    ]

    values = {row["plan"] for row in rows}
    # A suppressed rare value cannot be generated: it is not in the profile the sampler reads.
    assert values <= {"pro", "free"}
    # Both surviving categories appear (200 draws at 70/30), and the metric's synthetic
    # bucket is never emitted as data.
    assert values == {"pro", "free"}
    assert "__other__" not in values


def test_the_metric_folds_unexpected_categories_into_other() -> None:
    # Observed: one category. Generated: the profile's category plus a value outside it.
    # The TVD metric compares them with `__other__`; generation itself never emits it.
    column = categorical_column({"a": 10})
    profile = ProfileArtifact(
        tool_version="test",
        source_id="src",
        source_fingerprint="fp",
        schema_fingerprint="fp",
        dataset=DatasetRef(source_id="src", name="t"),
        dataset_schema=DatasetSchema(
            dataset=DatasetRef(source_id="src", name="t"),
            source_fingerprint="fp",
            columns=[],
        ),
        columns=[column],
        row_count=10,
        row_count_measurement=Measurement.EXACT,
    )

    metrics = validate_generation([{"plan": "a"}, {"plan": "b"}], profile)

    tvd = next(metric for metric in metrics if metric.name == "plan:categorical_tvd")
    # obs {a: 1, other: 0}, gen {a: 0.5, b folded into other: 0.5}
    # → 0.5 * (|1 - 0.5| + |0 - 0.5|) = 0.5
    assert tvd.distance == 0.5
    assert tvd.hard is False
