"""Relationship inference (SPEC 7.8): hypotheses are labelled, never asserted.

`docs/profiling.md`: inferred keys require sampled uniqueness + nullability and are marked
`medium`/`low` with `verified: false`. The module had no tests at all, which is how the page
kept claiming inferred foreign keys that the code never emits.
"""

from __future__ import annotations

from qc.domain.enums import Confidence
from qc.domain.models import ColumnSchema
from qc.profiling.relationships import discover_relationships


def columns(*names: str) -> list[ColumnSchema]:
    return [ColumnSchema(name=name, ordinal=i, source_type="text") for i, name in enumerate(names)]


def test_a_unique_non_null_id_column_is_a_low_confidence_key_candidate() -> None:
    rows = [{"customer_id": f"c{i}"} for i in range(5)]

    relationships = discover_relationships("sales.orders", columns("customer_id"), rows)

    assert len(relationships) == 1
    relationship = relationships[0]
    assert relationship.kind == "key_candidate"
    assert relationship.from_columns == ["customer_id"]
    assert relationship.verified is False
    assert relationship.declared is False
    assert relationship.confidence == Confidence.LOW  # small sample
    assert relationship.evidence_refs == ["sample_uniqueness:n=5"]


def test_thirty_sampled_rows_raise_the_key_confidence_to_medium() -> None:
    rows = [{"order_id": i} for i in range(30)]

    relationship = discover_relationships("sales.orders", columns("order_id"), rows)[0]

    assert relationship.kind == "key_candidate"
    assert relationship.confidence == Confidence.MEDIUM  # n >= 30


def test_duplicates_disqualify_a_key_candidate() -> None:
    rows = [{"customer_id": "c1"}, {"customer_id": "c1"}]

    assert discover_relationships("d", columns("customer_id"), rows) == []


def test_a_null_in_the_sample_disqualifies_a_key_candidate() -> None:
    # "uniqueness + nullability": unique-but-nullable is not a key.
    rows = [{"customer_id": "c1"}, {"customer_id": None}]

    assert discover_relationships("d", columns("customer_id"), rows) == []


def test_a_unique_column_that_is_not_named_like_an_id_is_not_a_key() -> None:
    rows = [{"email": f"u{i}@example.com"} for i in range(3)]

    assert discover_relationships("d", columns("email"), rows) == []


def test_identical_sampled_value_sets_are_a_low_confidence_dependency_hint() -> None:
    rows = [{"country": "US", "region": "US"}, {"country": "DE", "region": "DE"}]

    relationships = discover_relationships("d", columns("country", "region"), rows)

    dependencies = [
        relationship for relationship in relationships if relationship.kind == "dependency"
    ]
    assert len(dependencies) == 1
    dependency = dependencies[0]
    assert {tuple(dependency.from_columns), tuple(dependency.to_columns)} == {
        ("country",),
        ("region",),
    }
    assert dependency.confidence == Confidence.LOW
    assert dependency.verified is False
    assert dependency.evidence_refs == ["identical_values_in_sample:n=2"]


def test_different_columns_are_not_a_dependency_hint() -> None:
    rows = [{"a": "1", "b": "2"}, {"a": "1", "b": "3"}]

    assert discover_relationships("d", columns("a", "b"), rows) == []


def test_an_empty_sample_infers_nothing() -> None:
    assert discover_relationships("d", columns("id"), []) == []
