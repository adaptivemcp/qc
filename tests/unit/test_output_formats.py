"""Output-format tests: CSV options, JSONL precision, null patterns
(SPEC 10.1, 10.2, 11.2)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from qc.application.sanitize import _null_patterns
from qc.exports.csv_writer import csv_safe, write_csv_rows
from qc.exports.jsonl import json_scalar, to_json_line, write_jsonl


class TestNullSentinelEscape:
    def test_a_literal_sentinel_survives_both_cells(self, tmp_path: Path) -> None:
        # `\\N` marks null, so the writer escapes a real value with one leading backslash; both
        # CSV readers of our own output (the database export and generation validation) undo it.
        from qc.application.exports import _read_rows
        from qc.application.generation import _maybe_number

        path = tmp_path / "out.csv"
        write_csv_rows(path, [{"a": None, "b": "\\N", "c": "\\\\N"}])
        assert path.read_text(encoding="utf-8").splitlines()[1] == "\\N,\\\\N,\\\\\\N"

        assert _read_rows(path) == [{"a": None, "b": "\\N", "c": "\\\\N"}]
        assert [
            _maybe_number(v) for v in path.read_text(encoding="utf-8").splitlines()[1].split(",")
        ] == [
            None,
            "\\N",
            "\\\\N",
        ]

    def test_both_helpers_are_inverse(self) -> None:
        from qc.exports.csv_writer import escape_null_sentinel, unescape_null_sentinel

        for text in ["\\N", "\\\\N", "\\\\\\N"]:
            assert unescape_null_sentinel(escape_null_sentinel(text)) == text
        for text in ["", "plain", "xN", "\\x"]:
            assert escape_null_sentinel(text) == text
            assert unescape_null_sentinel(text) == text


class TestJsonlPrecision:
    def test_exact_integer_decimal_becomes_number(self) -> None:
        assert json_scalar(Decimal("42")) == 42

    def test_round_tripping_decimal_becomes_number(self) -> None:
        assert json_scalar(Decimal("1.5")) == 1.5

    def test_unrepresentable_decimal_stays_string(self) -> None:
        # many decimals cannot round-trip through float; keep lossless string
        value = Decimal("0.123456789012345678901234567890")
        assert json_scalar(value) == str(value)

    def test_bytes_base64(self) -> None:
        assert json_scalar(b"\x00\x01") == "AAE="

    def test_nested_scalars(self) -> None:
        out = json_scalar({"a": [Decimal("1"), Decimal("2.25")]})
        assert out == {"a": [1, 2.25]}

    def test_write_jsonl_stable_order(self, tmp_path: Path) -> None:
        path = tmp_path / "out.jsonl"
        write_jsonl(
            path,
            [{"b": 2, "a": 1, "c": None}],
            field_order=["a", "b", "c"],
        )
        line = path.read_text().strip()
        assert line.index('"a"') < line.index('"b"') < line.index('"c"')
        assert json.loads(line)["c"] is None  # JSON null preserved

    def test_to_json_line_utf8(self) -> None:
        line = to_json_line({"name": "café"})
        assert "café" in line


class TestCsvOptions:
    def test_custom_delimiter(self, tmp_path: Path) -> None:
        path = tmp_path / "out.csv"
        write_csv_rows(path, [{"a": 1, "b": 2}], delimiter=";")
        content = path.read_text()
        assert "a;b" in content
        assert "1;2" in content

    def test_no_header(self, tmp_path: Path) -> None:
        path = tmp_path / "out.csv"
        write_csv_rows(path, [{"a": 1, "b": 2}], header=False)
        lines = path.read_text().strip().splitlines()
        assert len(lines) == 1
        assert "a" not in lines[0]

    def test_formula_protection_toggle(self) -> None:
        assert csv_safe("=SUM(A1)", protect_formulas=True).startswith("'")
        assert csv_safe("=SUM(A1)", protect_formulas=False) == "=SUM(A1)"

    def test_formula_protection_covers_the_header(self, tmp_path: Path) -> None:
        # Column names come from the source schema and reach the same cells as values; only
        # the values were escaped, so a column named `=SUM(A1)` was still a live formula.
        path = tmp_path / "out.csv"
        write_csv_rows(path, [{"=SUM(A1:A9)": "x", "@cmd": "y"}])
        header = path.read_text().splitlines()[0]
        assert header.startswith("'=SUM(A1:A9)")
        assert "'@cmd" in header

    def test_header_protection_follows_the_toggle(self, tmp_path: Path) -> None:
        path = tmp_path / "out.csv"
        write_csv_rows(path, [{"=SUM(A1)": "x"}], protect_formulas=False)
        assert path.read_text().splitlines()[0] == "=SUM(A1)"

    def test_null_sentinel(self) -> None:
        assert csv_safe(None) == "\\N"
        assert csv_safe("") == ""

    def test_numbers_are_not_escaped(self) -> None:
        # Escaping the sign turned exported numeric columns into text: a spreadsheet shows
        # `'-1.5` literally, and the value is no longer a number.
        from decimal import Decimal

        assert csv_safe(-1) == "-1"
        assert csv_safe(-1.5) == "-1.5"
        assert csv_safe(Decimal("-2.5")) == "-2.5"
        assert csv_safe(3) == "3"

    def test_a_numeric_looking_string_is_still_escaped(self) -> None:
        # The conservative rule stays for strings: `-cmd|…` is not a number, and QC cannot
        # know which of the two a text cell is meant to be.
        assert csv_safe("-1") == "'-1"
        assert csv_safe("+1") == "'+1"
        assert csv_safe("-cmd|calc") == "'-cmd|calc"

    def test_a_written_file_keeps_negative_numbers_numeric(self, tmp_path: Path) -> None:
        out = tmp_path / "numbers.csv"
        write_csv_rows(out, [{"x": -1.5}, {"x": -2}])

        lines = out.read_text(encoding="utf-8").splitlines()
        assert lines[1:] == ["-1.5", "-2"]


class TestNonFiniteSerialization:
    """JSON has no NaN or Infinity, so the writer must not emit the bare tokens."""

    @staticmethod
    def _strict(text: str) -> object:
        def reject(token: str) -> None:
            raise ValueError(f"non-standard JSON token {token}")

        import json

        return json.loads(text, parse_constant=reject)

    def test_float_nan_and_infinity_become_canonical_strings(self) -> None:
        for value, expected in [
            (float("nan"), "NaN"),
            (float("inf"), "Infinity"),
            (float("-inf"), "-Infinity"),
        ]:
            line = to_json_line({"x": value})
            # A strict parser rejects `NaN`/`Infinity`; a quoted string is valid JSON.
            assert self._strict(line) == {"x": expected}

    def test_decimal_infinity_does_not_crash(self) -> None:
        # `int(Decimal("Infinity"))` raised OverflowError before the finite check.
        from decimal import Decimal

        assert self._strict(to_json_line({"x": Decimal("Infinity")})) == {"x": "Infinity"}
        assert self._strict(to_json_line({"x": Decimal("-Infinity")})) == {"x": "-Infinity"}
        assert self._strict(to_json_line({"x": Decimal("NaN")})) == {"x": "NaN"}

    def test_finite_values_are_unchanged(self) -> None:
        from decimal import Decimal

        assert self._strict(to_json_line({"x": Decimal("1.5")})) == {"x": 1.5}
        assert self._strict(to_json_line({"x": 3})) == {"x": 3}
        assert self._strict(to_json_line({"x": [float("nan")]})) == {"x": ["NaN"]}


class TestNullPatterns:
    def test_counts_distinct_representations(self) -> None:
        rows = [
            {"c": None},
            {"c": ""},
            {"c": "   "},
            {"c": "null"},
            {"c": "N/A"},
            {"c": "real"},
        ]
        out = _null_patterns(rows, ["c"])
        p = out["c"]
        assert p["sql_null"] == 1
        assert p["empty_string"] == 1
        assert p["whitespace_only"] == 1
        assert p["string_null"] == 1
        assert p["literal_na"] == 1
        # no raw values leaked
        assert "real" not in json.dumps(out)

    def test_multiple_columns(self) -> None:
        rows = [{"a": None, "b": "x"}, {"a": 1, "b": None}]
        out = _null_patterns(rows, ["a", "b"])
        assert out["a"]["sql_null"] == 1
        assert out["b"]["sql_null"] == 1
