"""Falsy counts must say which population they describe.

`analyze_falsy` accepted a dataset total alongside a *sample* of values, and subtracted the
sample's null count from that total: `analyze_falsy(["x", None], row_count=100, exact=False)`
reported `present: 99` for a two-value sample. A number nobody can support is worse than no
number, so the raw and normalized views are now scoped to what was actually seen, and `basis`
says which population that is.
"""

from __future__ import annotations

from qc.profiling.falsy import analyze_falsy


def test_a_sample_is_counted_over_the_sample_not_the_dataset() -> None:
    analysis = analyze_falsy(["x", None], row_count=100, exact=False)

    assert analysis.raw_interpretation["rows_seen"] == 2
    assert analysis.raw_interpretation["basis"] == "sample"
    assert analysis.normalized_interpretation == {
        "missing": 1,
        "present": 1,
        "rows_seen": 2,
        "basis": "sample",
    }


def test_exact_counts_name_the_rows_they_saw() -> None:
    analysis = analyze_falsy(["x", None] * 5, row_count=10, exact=True)

    assert analysis.raw_interpretation["rows_seen"] == 10
    assert analysis.raw_interpretation["basis"] == "rows"
    assert analysis.normalized_interpretation["present"] == 5


def test_an_exact_scan_without_a_reported_total_uses_what_it_saw() -> None:
    analysis = analyze_falsy(["x", None], exact=True)

    assert analysis.normalized_interpretation["rows_seen"] == 2
    assert analysis.normalized_interpretation["present"] == 1
    assert analysis.normalized_interpretation["basis"] == "rows"


def test_the_classification_still_distinguishes_the_variants() -> None:
    analysis = analyze_falsy([None, "", "   ", "0", "false", 0, False, float("nan")])
    stats = analysis.stats

    assert stats.null_count == 1
    assert stats.empty_string_count == 1
    assert stats.whitespace_only_count == 1
    assert stats.string_zero_count == 1
    assert stats.string_false_count == 1
    assert stats.zero_count == 1
    assert stats.false_count == 1
    assert stats.nan_count == 1
