"""Database destination export: the whole file defines the columns, not its first row."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from qc.application import exports
from qc.application.exports import export_to_database
from qc.domain.models import SourceConfig


class _Policy:
    write_allowed = True
    version = 1


class _Engine:
    policy = _Policy()

    def require(self, operation: Any, context: Any) -> None:
        return None


class _Audit:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def record(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(kwargs)


class _Runtime:
    def __init__(self) -> None:
        self.audit = _Audit()

    def engine(self, name: str | None = None) -> _Engine:
        return _Engine()

    def source(self, name: str) -> SourceConfig:
        return SourceConfig(name=name, connector="postgres", connection_ref="env:QC_DSN")


class _Writer:
    def __init__(self) -> None:
        self.columns: list[str] = []
        self.rows: list[dict[str, Any]] = []
        self.closed = False

    async def write_rows(
        self,
        config: SourceConfig,
        table: str,
        columns: list[str],
        rows: list[dict[str, Any]],
        *,
        mode: str = "create",
    ) -> int:
        self.columns = list(columns)
        self.rows = list(rows)
        return len(rows)

    async def close(self) -> None:
        self.closed = True


def test_decimal_values_create_a_numeric_column() -> None:
    # Generation produces exact Decimals for a decimal column; writing them to a destination
    # must not turn the column into text (or back into a lossy double).
    from decimal import Decimal

    from qc.exports.db_writer import _ddl_mysql, _ddl_postgres, _types_for

    rows = [{"amount": Decimal("1.50")}]
    assert _types_for(["amount"], rows) == {"amount": "numeric"}
    assert '"amount" numeric' in _ddl_postgres("t", None, ["amount"], rows)
    assert "`amount` DECIMAL(65,30)" in _ddl_mysql("t", None, ["amount"], rows)


def test_a_whole_number_beside_a_fraction_is_a_numeric_column() -> None:
    # JSON writes a whole number as `1` and a fractional one as `2.5`; both are numbers, but any
    # disagreement between rows typed the column `text`, losing numeric ordering at the
    # destination.
    from decimal import Decimal

    from qc.exports.db_writer import _ddl_mysql, _ddl_postgres, _types_for

    rows = [{"amount": 1}, {"amount": 2.5}]
    assert _types_for(["amount"], rows) == {"amount": "double precision"}
    assert '"amount" double precision' in _ddl_postgres("t", None, ["amount"], rows)
    assert "`amount` DOUBLE" in _ddl_mysql("t", None, ["amount"], rows)

    # A whole number beside an exact Decimal is a decimal column, not a lossy double.
    decimal_rows = [{"amount": 1}, {"amount": Decimal("1.50")}]
    assert _types_for(["amount"], decimal_rows) == {"amount": "numeric"}

    # Different kinds are still text: a number and a string are not one column.
    assert _types_for(["v"], [{"v": 1}, {"v": "x"}]) == {"v": "text"}
    assert _types_for(["flag"], [{"flag": True}, {"flag": 1}]) == {"flag": "text"}


def test_a_nested_jsonl_value_is_written_as_json_text(tmp_path: Path) -> None:
    # A JSONL export keeps a nested object/array, and the destination insert handed that dict to
    # the driver: the DDL typed the column `text` from the same value, then the write failed with
    # "cannot adapt type 'dict'". The CSV path already stores `json.dumps` of it.
    path = tmp_path / "nested.jsonl"
    path.write_text(
        json.dumps({"id": 1, "meta": {"a": 1}})
        + "\n"
        + json.dumps({"id": 2, "meta": [1, 2], "flag": True})
        + "\n",
        encoding="utf-8",
    )

    rows = exports._read_rows(path)

    assert rows == [
        {"id": 1, "meta": '{"a": 1}'},
        {"id": 2, "meta": "[1, 2]", "flag": True},
    ]
    assert all(isinstance(row["meta"], str) for row in rows)


class _RecordingCursor:
    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self.log = log

    async def execute(self, sql: str, params: Any = None) -> None:
        self.log.append((sql, params))


class _RecordingConnection:
    def __init__(self) -> None:
        self.log: list[tuple[str, Any]] = []

    async def execute(self, sql: str) -> None:
        self.log.append((sql, None))

    def cursor(self) -> _RecordingCursor:
        return _RecordingCursor(self.log)

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


def test_a_text_column_receives_text_values(tmp_path: Path) -> None:
    # A CSV column with `true` beside `1` reads as a bool and an int, so it is typed `text`. The
    # insert then sent a boolean parameter to a text column, which Postgres rejects (no assignment
    # cast) — and MySQL would store `1` instead of the `true` the CSV carried.
    from qc.exports.db_writer import PostgresDestination

    path = tmp_path / "mixed.csv"
    path.write_text("v\ntrue\n1\n", encoding="utf-8")
    rows = exports._read_rows(path)
    assert rows == [{"v": True}, {"v": 1}]

    connection = _RecordingConnection()
    destination = PostgresDestination()

    async def connect(config: SourceConfig) -> _RecordingConnection:
        return connection

    destination._connect = connect  # type: ignore[method-assign]
    written = asyncio.run(
        destination.write_rows(
            SourceConfig(name="d", connector="postgres", connection_ref="env:QC_DSN"),
            "t",
            ["v"],
            rows,
            mode="create",
        )
    )

    assert written == 2
    assert 'CREATE TABLE "t" ("v" text)' in [sql for sql, _ in connection.log]
    inserts = [params for sql, params in connection.log if sql.startswith("INSERT")]
    assert inserts == [("true",), ("1",)]


def test_a_literal_null_sentinel_round_trips_as_text(tmp_path: Path) -> None:
    # `\N` is the documented null sentinel, so a real value with those two characters was written
    # as the same bytes as a null cell and read back as NULL. The writer adds one leading
    # backslash and the reader removes it, which keeps the family distinct at every depth.
    from qc.exports.csv_writer import write_csv_rows

    path = tmp_path / "out.csv"
    rows = [
        {
            "kind": None,
            "literal": "\\N",
            "nested": "\\\\N",
            "empty": "",
            "ok": "x",
        }
    ]
    write_csv_rows(path, rows)

    assert path.read_text(encoding="utf-8").splitlines()[1] == "\\N,\\\\N,\\\\\\N,,x"
    assert exports._read_rows(path) == [
        {"kind": None, "literal": "\\N", "nested": "\\\\N", "empty": "", "ok": "x"}
    ]


def test_a_utf8_bom_is_not_part_of_the_first_column_name(tmp_path: Path) -> None:
    # Excel's "CSV UTF-8" starts the file with a BOM. Read as data, the first column became
    # `\ufeffid` — unlisted in the policy, so it was nulled and blocked the export.
    path = tmp_path / "bom.csv"
    path.write_bytes("\ufeffid,name\n1,alice\n".encode("utf-8"))

    assert exports._read_rows(path) == [{"id": 1, "name": "alice"}]


def test_a_duplicate_csv_header_is_refused(tmp_path: Path) -> None:
    # `DictReader` keeps only the last column of a repeated name, so `a,a` silently dropped the
    # first column's values.
    import pytest

    from qc.domain.errors import WriteError

    path = tmp_path / "dup.csv"
    path.write_text("a,a\n1,2\n", encoding="utf-8")

    with pytest.raises(WriteError) as caught:
        exports._read_rows(path)
    assert "repeats column 'a'" in str(caught.value)


def test_a_short_csv_row_reads_its_missing_cells_as_null(tmp_path: Path) -> None:
    # `DictReader` hands `None` for a cell the row omits; coercing it raised a bare TypeError.
    path = tmp_path / "short.csv"
    path.write_text("a,b\n1\n", encoding="utf-8")

    assert exports._read_rows(path) == [{"a": 1, "b": None}]


def test_a_ragged_csv_row_is_refused_with_its_line(tmp_path: Path) -> None:
    # Fields past the header land under `None` in DictReader; keeping only the named ones
    # dropped data, and coercing the list crashed with TypeError. Refuse it instead.
    import pytest

    from qc.domain.errors import WriteError

    path = tmp_path / "long.csv"
    path.write_text("a,b\n1,2,3\n", encoding="utf-8")

    with pytest.raises(WriteError) as caught:
        exports._read_rows(path)
    assert "row 2 has more fields than the header (2 columns)" in str(caught.value)


def test_a_csv_cell_is_coerced_only_when_the_number_is_its_exact_spelling(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # CSV carries no types, so the export re-infers them. Converting anything that merely
    # *parses* rewrote values: `00123` lost its leading zeros, `1.50` its scale, `1e3` its
    # notation, and `NaN`/`inf` became non-finite floats a destination may reject.
    path = tmp_path / "rows.csv"
    path.write_text("code,amount,count,level,special\n00123,1.50,42,1e3,NaN\n", encoding="utf-8")
    writer = _Writer()
    monkeypatch.setattr(exports, "_destination_writer", lambda config: writer)

    asyncio.run(export_to_database(_Runtime(), output=path, destination="pg_dest", table="t"))

    assert writer.rows == [
        {"code": "00123", "amount": "1.50", "count": 42, "level": "1e3", "special": "NaN"}
    ]


def test_the_column_list_unions_every_row(tmp_path: Path, monkeypatch: Any) -> None:
    # JSONL from another tool may omit optional fields. Taking `rows[0].keys()` dropped every
    # column that only a later row carried, so the destination table was narrower than the file.
    path = tmp_path / "rows.jsonl"
    path.write_text(
        "\n".join([json.dumps({"a": 1}), json.dumps({"a": 2, "b": 3})]),
        encoding="utf-8",
    )
    writer = _Writer()
    monkeypatch.setattr(exports, "_destination_writer", lambda config: writer)

    result = asyncio.run(
        export_to_database(_Runtime(), output=path, destination="pg_dest", table="t")
    )

    assert writer.columns == ["a", "b"]
    # A row that omits a column is written with a NULL for it, not dropped or narrowed.
    assert writer.rows == [{"a": 1}, {"a": 2, "b": 3}]
    assert result["columns"] == 2
    assert result["rows"] == 2
    assert writer.closed
