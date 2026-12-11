"""DECIMAL generation keeps the observed precision, and validation reads the result.

A decimal column used to be generated through `float`, which rounds to ~15 significant digits:
`9007199254740993.11..13` produced `9007199254740994.0` — the scale gone and the value outside
the range the profile reported.
"""

from __future__ import annotations

import random
from decimal import Decimal

from qc.domain.enums import Confidence, LogicalType, Measurement, SamplingMethod
from qc.domain.models import (
    ColumnProfile,
    DatasetRef,
    DatasetSchema,
    FalsyStats,
    GenerationPlan,
    NumericSummary,
    ProfileArtifact,
)
from qc.generation.strategies import GenerationContext, NumericDistribution
from qc.generation.validation import validate_generation


def decimal_column(minimum: str, maximum: str, scale: int = 2) -> ColumnProfile:
    return ColumnProfile(
        column_id="ds#amount",
        name="amount",
        ordinal=0,
        source_type="numeric(30,2)",
        logical_type=LogicalType.DECIMAL,
        type_confidence=Confidence.HIGH,
        row_count_seen=100,
        falsy=FalsyStats(null_count=0, null_measurement=Measurement.EXACT, empty_string_count=0),
        numeric=NumericSummary(minimum=minimum, maximum=maximum, scale=scale),
        confidence=Confidence.HIGH,
        sampling_method=SamplingMethod.FIXTURE,
        sample_size=100,
    )


def artifact(column: ColumnProfile) -> ProfileArtifact:
    dataset = DatasetRef(source_id="src_test", name="t")
    return ProfileArtifact(
        tool_version="test",
        source_id="src_test",
        source_fingerprint="fp",
        schema_fingerprint="fp",
        dataset=dataset,
        dataset_schema=DatasetSchema(dataset=dataset, source_fingerprint="fp", columns=[]),
        columns=[column],
        row_count=100,
        row_count_measurement=Measurement.EXACT,
    )


def generated(column: ColumnProfile, seed: int = 7) -> object:
    plan = GenerationPlan(
        profile_ids=["p"], dataset=DatasetRef(source_id="src_test", name="t"), rows=1
    )
    context = GenerationContext(plan=plan, profiles={}, faker=None, rng=random.Random(seed))
    strategy = NumericDistribution()
    return strategy.generate(strategy.plan(column, context), context)


def test_a_decimal_column_generates_an_exact_decimal_inside_the_range() -> None:
    column = decimal_column("9007199254740993.11", "9007199254740993.13")
    value = generated(column)

    assert isinstance(value, Decimal)
    assert Decimal("9007199254740993.11") <= value <= Decimal("9007199254740993.13")
    assert value.as_tuple().exponent == -2
    # The float conversion this pins rounded to exactly this value, outside the range.
    assert value != Decimal("9007199254740994")


def test_validation_accepts_the_decimal_and_measures_its_range() -> None:
    column = decimal_column("10.00", "20.00")
    rows = [{"amount": Decimal("10.50")}, {"amount": Decimal("19.50")}]

    metrics = validate_generation(rows, artifact(column))
    type_metric = next(m for m in metrics if m.name == "amount:type_validity")
    assert type_metric.passed
    range_metric = next(m for m in metrics if m.name == "amount:range")
    assert range_metric.passed
    assert range_metric.generated == 0.0
