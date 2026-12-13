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


def test_a_decimal_range_is_not_an_integer_pool() -> None:
    # `_unique_pool` truncated any numeric range to integers, so a unique amount column observed as
    # [0.50, 2.50] generated 0, 1, 2 — one value below the minimum and none of the column's type —
    # and the feasibility check refused a 4-row plan because "[0.50, 2.50] holds only 3". A
    # decimal range is continuous; rejection sampling gives distinct values without inventing any.
    import random
    from decimal import Decimal
    from types import SimpleNamespace

    from qc.application.generation import _check_unique_feasibility, _ensure_unique

    profile = SimpleNamespace(
        name="amount",
        logical_type=LogicalType.DECIMAL,
        numeric=SimpleNamespace(minimum="0.50", maximum="2.50", scale=2),
    )
    plan = SimpleNamespace(strategy="numeric_distribution", profile=profile, column_profile=profile)
    context = SimpleNamespace(rng=random.Random(7), unique_pools={})
    seen: set[str] = set()

    values = [
        _ensure_unique(Decimal(value), "amount", seen, plan, context)
        for value in ("0.70", "0.80", "0.90")
    ]
    assert values == [Decimal("0.70"), Decimal("0.80"), Decimal("0.90")]

    # Four distinct decimals fit a [0.50, 2.50] range; the integer-space arithmetic must not say
    # otherwise.
    _check_unique_feasibility({"amount": plan}, {"amount"}, 4)

    # An integer column's pool still applies: [1, 3] cannot hold four distinct values.
    integer_profile = SimpleNamespace(
        name="id",
        logical_type=LogicalType.INTEGER,
        numeric=SimpleNamespace(minimum="1", maximum="3", scale=None),
    )
    integer_plan = SimpleNamespace(
        strategy="numeric_distribution",
        profile=integer_profile,
        column_profile=integer_profile,
    )
    from qc.domain.errors import GenerationError

    try:
        _check_unique_feasibility({"id": integer_plan}, {"id"}, 4)
    except GenerationError as error:
        assert "holds only 3" in str(error)
    else:  # pragma: no cover - the guard this test pins
        raise AssertionError("an integer range of 3 values accepted 4 unique rows")


def test_a_big_integer_range_keeps_its_observed_bounds() -> None:
    # 2**53 + 1 is not representable as a float: `int(float("9007199254740993"))` is 2**53, so the
    # pool invented a value below the observed minimum and omitted the maximum. The bounds are
    # stored as strings and must be parsed exactly.
    import random
    from types import SimpleNamespace

    from qc.application.generation import _check_unique_feasibility, _ensure_unique
    from qc.domain.enums import LogicalType
    from qc.domain.errors import GenerationError

    minimum, maximum = "9007199254740993", "9007199254740997"
    values = list(range(int(minimum), int(maximum) + 1))
    profile = SimpleNamespace(
        name="id",
        logical_type=LogicalType.INTEGER,
        numeric=SimpleNamespace(minimum=minimum, maximum=maximum, scale=None),
    )
    plan = SimpleNamespace(strategy="numeric_distribution", profile=profile, column_profile=profile)
    context = SimpleNamespace(rng=random.Random(1), unique_pools={})
    seen: set[str] = set()

    generated = [_ensure_unique(0, "id", seen, plan, context) for _ in values]

    assert sorted(generated) == values

    # A 3-value range cannot hold 4 rows; float rounding made it look like 5.
    tight = SimpleNamespace(
        name="id",
        logical_type=LogicalType.INTEGER,
        numeric=SimpleNamespace(minimum=minimum, maximum="9007199254740995", scale=None),
    )
    tight_plan = SimpleNamespace(
        strategy="numeric_distribution", profile=tight, column_profile=tight
    )
    try:
        _check_unique_feasibility({"id": tight_plan}, {"id"}, 4)
    except GenerationError as error:
        assert "holds only 3" in str(error)
    else:  # pragma: no cover - the guard this test pins
        raise AssertionError("a 3-value big-integer range accepted 4 unique rows")


def test_the_same_seed_produces_the_same_rows(tmp_path: Path) -> None:
    rt, profile_id = project_with_id_column(tmp_path, values=20)
    plan = create_plan(rt, profile_ref=profile_id, rows=20, seed=3)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan.json_safe()), encoding="utf-8")

    first = asyncio.run(run_generation(rt, plan_file=plan_file, output=tmp_path / "a.jsonl"))
    second = asyncio.run(run_generation(rt, plan_file=plan_file, output=tmp_path / "b.jsonl"))

    assert Path(first["output"]).read_text() == Path(second["output"]).read_text()
