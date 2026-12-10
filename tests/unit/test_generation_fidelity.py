"""Fidelity validation (SPEC 9.5, 9.6): the documented metric table, pinned.

`docs/synthetic-data.md` publishes each metric's kind and tolerance. The numbers existed only
in `DEFAULT_TOLERANCES`, and two of the documented rows (`referential_integrity`,
`length_distance`) named metrics the module never emits — so the table could drift in either
direction without a failing test.
"""

from __future__ import annotations

from qc.domain.enums import Confidence, LogicalType, Measurement, SamplingMethod
from qc.domain.models import (
    CategorySummary,
    ColumnProfile,
    DatasetRef,
    DatasetSchema,
    FalsyStats,
    ProfileArtifact,
)
from qc.generation.validation import DEFAULT_TOLERANCES, validate_generation


def column(
    name: str,
    logical: LogicalType,
    *,
    null_count: int = 0,
    unique: bool | None = None,
    distinct_count: int | None = None,
    categories: dict[str, int] | None = None,
    row_count: int = 100,
) -> ColumnProfile:
    return ColumnProfile(
        column_id=f"ds#{name}",
        name=name,
        ordinal=0,
        source_type="test",
        logical_type=logical,
        type_confidence=Confidence.HIGH,
        nullable_declared=null_count > 0,
        row_count_seen=row_count,
        falsy=FalsyStats(
            null_count=null_count, null_measurement=Measurement.EXACT, empty_string_count=0
        ),
        unique=unique,
        unique_measurement=Measurement.EXACT if unique is not None else Measurement.UNKNOWN,
        distinct_count=distinct_count,
        top_categories=[
            CategorySummary(value_key=key, display=key, count=count)
            for key, count in (categories or {}).items()
        ],
        confidence=Confidence.HIGH,
        sampling_method=SamplingMethod.FIXTURE,
        sample_size=row_count,
    )


def artifact(columns: list[ColumnProfile], rows: int = 100) -> ProfileArtifact:
    return ProfileArtifact(
        tool_version="test",
        source_id="src_test",
        source_fingerprint="fp",
        schema_fingerprint="fp",
        dataset=DatasetRef(source_id="src_test", name="t"),
        dataset_schema=DatasetSchema(
            dataset=DatasetRef(source_id="src_test", name="t"),
            source_fingerprint="fp",
            columns=[],
        ),
        columns=columns,
        row_count=rows,
        row_count_measurement=Measurement.EXACT,
    )


def metric(metrics: list, name: str):  # type: ignore[no-untyped-def]
    return next(metric for metric in metrics if metric.name == name)


def test_the_documented_tolerances_are_the_shipped_ones() -> None:
    assert DEFAULT_TOLERANCES == {
        "null_rate": 0.05,
        "numeric_quantile": 0.10,
        "categorical_tvd": 0.15,
        "format_validity": 0.95,
        "uniqueness_rate": 0.01,
    }


def test_type_validity_is_hard_and_uses_the_documented_095() -> None:
    col = column("age", LogicalType.INTEGER, row_count=20)
    profile = artifact([col], rows=20)

    at_threshold = [{"age": 30}] * 19 + [{"age": "oops"}]
    passing = metric(validate_generation(at_threshold, profile), "age:type_validity")
    assert passing.hard is True
    assert passing.tolerance == 0.95
    assert passing.generated == 0.95
    assert passing.passed is True  # >= 0.95

    below = [{"age": 30}] * 18 + [{"age": "oops"}, {"age": "also"}]
    failing = metric(validate_generation(below, profile), "age:type_validity")
    assert failing.passed is False


def test_null_rate_is_soft_and_tolerates_exactly_005_drift() -> None:
    col = column("note", LogicalType.STRING, null_count=5, row_count=100)
    profile = artifact([col], rows=100)

    at_threshold = [{"note": None}] * 10 + [{"note": "x"}] * 90
    passing = metric(validate_generation(at_threshold, profile), "note:null_rate")
    assert passing.hard is False
    assert passing.tolerance == 0.05
    assert passing.distance == 0.05
    assert passing.passed is True  # <= 0.05

    beyond = [{"note": None}] * 15 + [{"note": "x"}] * 85
    failing = metric(validate_generation(beyond, profile), "note:null_rate")
    assert failing.passed is False


def test_categorical_tvd_is_soft_and_folds_into_the_other_bucket() -> None:
    col = column(
        "plan",
        LogicalType.CATEGORICAL_STRING,
        distinct_count=2,
        categories={"pro": 50, "free": 50},
        row_count=100,
    )
    profile = artifact([col], rows=100)

    # Exactly on the documented tolerance: 0.5 * (0.15 + 0.15) = 0.15.
    at_threshold = [{"plan": "pro"}] * 35 + [{"plan": "free"}] * 65
    passing = metric(validate_generation(at_threshold, profile), "plan:categorical_tvd")
    assert passing.hard is False
    assert passing.distance == 0.15
    assert passing.passed is True  # <= 0.15

    shifted = [{"plan": "pro"}] * 70 + [{"plan": "free"}] * 30
    failing = metric(validate_generation(shifted, profile), "plan:categorical_tvd")
    assert failing.distance == 0.2
    assert failing.passed is False  # 0.2 > 0.15


def test_uniqueness_is_hard_only_for_key_like_columns() -> None:
    key = column("customer_id", LogicalType.IDENTIFIER, unique=True, distinct_count=10)
    measure = column("amount", LogicalType.INTEGER, unique=True, distinct_count=10)
    profile = artifact([key, measure], rows=10)

    duplicated = [{"customer_id": "c1", "amount": 1}] * 10
    metrics = validate_generation(duplicated, profile)

    uniqueness = metric(metrics, "customer_id:uniqueness")
    assert uniqueness.hard is True
    assert uniqueness.distance == 0.9
    assert uniqueness.passed is False  # 0.9 < 0.99
    # A measure is not a key: no uniqueness constraint is invented for it.
    assert not any(item.name == "amount:uniqueness" for item in metrics)


def test_no_rows_is_a_hard_row_count_failure() -> None:
    profile = artifact([column("id", LogicalType.IDENTIFIER)], rows=100)

    metrics = validate_generation([], profile)

    assert len(metrics) == 1
    assert metrics[0].name == "row_count"
    assert metrics[0].hard is True
    assert metrics[0].passed is False
