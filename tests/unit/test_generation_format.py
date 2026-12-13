"""Identifier generation preserves the *dominant* observed shape.

`FormatGenerator` picked the longest normalized pattern, so a column observed 90% as `AB-1234` and
10% as `AB-123456` generated the rare six-digit shape for every row.
"""

from __future__ import annotations

import asyncio
import json
import re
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
    FormatPattern,
    LengthSummary,
    ProfileArtifact,
    SourceConfig,
)


def project_with_ticket_column(tmp_path: Path) -> tuple[Runtime, str]:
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
        column_id="t#ticket",
        name="ticket",
        ordinal=0,
        source_type="text",
        logical_type=LogicalType.IDENTIFIER,
        type_confidence=Confidence.HIGH,
        nullable_declared=False,
        row_count_seen=100,
        falsy=FalsyStats(null_count=0, null_measurement=Measurement.EXACT, empty_string_count=0),
        distinct_count=100,
        unique=False,
        unique_measurement=Measurement.UNKNOWN,
        length=LengthSummary(minimum=7, maximum=9),
        format_patterns=[
            FormatPattern(
                pattern_id="fmt_dom",
                regex="ab-9999",
                occurrences=90,
                coverage=0.9,
                measurement=Measurement.EXACT,
            ),
            FormatPattern(
                pattern_id="fmt_rare",
                regex="ab-999999",
                occurrences=10,
                coverage=0.1,
                measurement=Measurement.EXACT,
            ),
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


def test_the_dominant_identifier_shape_is_the_one_generated(tmp_path: Path) -> None:
    rt, profile_id = project_with_ticket_column(tmp_path)
    plan = create_plan(rt, profile_ref=profile_id, rows=100, seed=1)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan.json_safe()), encoding="utf-8")

    result = asyncio.run(run_generation(rt, plan_file=plan_file, output=tmp_path / "out.jsonl"))
    values = [
        json.loads(line)["ticket"]
        for line in Path(result["output"]).read_text(encoding="utf-8").splitlines()
    ]

    # `max(len)` used the rare six-digit shape for every row. The skeleton is lower-cased at
    # profile time (a pinned, documented choice), so the letters stay `ab-`.
    assert all(re.fullmatch(r"ab-\d{4}", value) for value in values)
