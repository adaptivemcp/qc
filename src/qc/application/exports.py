"""Database destination export (SPEC 10.3).

Separate source/destination configs; approved destinations only;
create-new-table by default; append/replace require explicit mode.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from qc.domain.enums import OperationKind
from qc.domain.errors import PolicyDeniedError, ValidationError, WriteError
from qc.exports.csv_writer import unescape_null_sentinel
from qc.security.policy import DecisionContext, Operation

if TYPE_CHECKING:
    from qc.application.runtime import Runtime


async def export_to_database(
    rt: Runtime,
    *,
    output: Path,
    destination: str,
    table: str,
    policy_name: str | None = None,
    mode: str = "create",
) -> dict[str, Any]:
    """Write a JSONL/CSV file to an explicitly approved destination."""
    # argument validation first (cheap, no I/O), then policy gates
    if mode not in ("create", "append", "replace"):
        raise ValidationError(f"invalid mode '{mode}'; use create|append|replace")
    if not table.isidentifier() and not all(p.isidentifier() for p in table.split(".")):
        raise ValidationError(f"invalid table name: {table}")

    engine = rt.engine(policy_name)
    policy = engine.policy
    ctx = DecisionContext(source=destination, dataset=table)
    engine.require(Operation.WRITE, ctx)
    engine.require(Operation.EXPORT, ctx)

    if not policy.write_allowed:
        raise PolicyDeniedError("policy does not allow writes (write_allowed=false)")

    dest_cfg = rt.source(destination)
    rows = _read_rows(output)
    if not rows:
        raise ValidationError("output file contains no rows")

    # destination role is a *separate* writer (SPEC 6, 10.3): source
    # connectors never gain write_rows by configuration
    writer = _destination_writer(dest_cfg)
    try:
        columns = _field_order(rows)
        written = await writer.write_rows(dest_cfg, table, columns, rows, mode=mode)
    finally:
        await writer.close()

    rt.audit.record(
        OperationKind.EXPORT_DATABASE,
        source_id=dest_cfg.id,
        dataset_id=table,
        policy_version=policy.version,
        decision="allow",
        rows_affected=written,
        result_status="ok",
        detail={"mode": mode},
    )
    return {
        "destination": destination,
        "table": table,
        "rows": written,
        "mode": mode,
        "columns": len(columns),
    }


def _destination_writer(config: Any) -> Any:
    """Return the writable destination role for a source config."""
    kind = config.connector
    if kind == "postgres":
        from qc.exports.db_writer import PostgresDestination

        return PostgresDestination()
    if kind == "mysql":
        from qc.exports.db_writer import MySQLDestination

        return MySQLDestination()
    raise WriteError(
        f"connector '{kind}' does not support database destination writes",
        detail={"destination": config.name},
    )


def _field_order(rows: list[dict[str, Any]]) -> list[str]:
    """Every key any row carries, in first-seen order.

    Rows are not guaranteed to have the same shape (JSONL written by another tool may omit
    optional fields). Taking the first row's keys silently dropped every column that only a
    later row had — the destination table was narrower than the file.
    """
    columns: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for key in row:
            if key not in seen:
                seen.add(key)
                columns.append(key)
    return columns


def _repeated_header(fieldnames: Sequence[str] | None) -> str | None:
    """The first name a CSV header repeats, or None.

    `csv.DictReader` keeps only the *last* column of a repeated name, so the earlier column's
    values are silently dropped. A header is the file's schema; a repeat is malformed.
    """
    seen: set[str] = set()
    for name in fieldnames or []:
        if name in seen:
            return name
        seen.add(name)
    return None


def _read_rows(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise WriteError(f"output file not found: {path.name}")
    rows: list[dict[str, Any]] = []
    if path.suffix == ".csv":
        import csv

        # `utf-8-sig` drops a leading BOM: Excel's "CSV UTF-8" writes one, and reading it
        # as data made the first column `\ufeffid` — unlisted in the policy, so it was nulled
        # and blocked the export. `utf-8-sig` is plain `utf-8` when no BOM is present.
        with path.open(encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            repeated = _repeated_header(reader.fieldnames)
            if repeated is not None:
                raise WriteError(
                    f"CSV header repeats column {repeated!r}; one column would be dropped"
                )
            for raw in reader:
                if None in raw:
                    # `DictReader` files fields past the header under `None`; writing only the
                    # named ones would silently drop data, and coercing the list crashed the
                    # export with a bare TypeError.
                    raise WriteError(
                        f"CSV row {reader.line_num} has more fields than the header "
                        f"({len(reader.fieldnames or [])} columns)"
                    )
                rows.append({k: _coerce(v) for k, v in raw.items()})
    else:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rows.append({key: _column_value(value) for key, value in obj.items()})
    return rows


def _column_value(value: Any) -> Any:
    """A JSONL value as a database column value: a nested object/array becomes JSON text.

    The CSV export writes a nested value with ``json.dumps`` (see ``csv_safe``), but a JSONL
    export keeps the object. Handing that object to the destination driver is not a value it can
    adapt: the column was typed ``text`` from the same value and the insert then failed with a
    driver error (``cannot adapt type 'dict'``). Scalars pass through unchanged.
    """
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return value


def _coerce(v: Any) -> Any:
    """A CSV cell as a value, coercing only when the text is the number's own spelling.

    CSV carries no types, so the export re-infers them. Converting anything that merely
    *parses* rewrote values: `00123` became `123` (a code lost its leading zeros) and `1.50`
    became `1.5` (a decimal lost its scale). A number is used only when `str(number)` is the
    text itself; otherwise the cell stays a string, which loses nothing. Non-finite parses
    (`NaN`, `inf`) stay text for the same reason — a destination may reject them or store a
    different value. `true`/`false` are the boolean spellings the writer produces, so they read
    back as booleans; CSV has no column type to say whether the source meant the word or the
    value.
    """
    if not isinstance(v, str):
        # `DictReader` hands `None` for a cell a short row omits; that is a NULL, not text.
        return v
    if v == "\\N":
        return None
    # One extra leading backslash marks a literal sentinel (`\\N` -> `\N`); the writer adds it so
    # the text and a null cell are not the same bytes. Every CSV reader of our own output uses the
    # same pair of helpers.
    v = unescape_null_sentinel(v)
    if v in ("true", "false"):
        return v == "true"
    try:
        integer = int(v)
    except ValueError:
        pass
    else:
        return integer if str(integer) == v else v
    try:
        number = float(v)
    except ValueError:
        return v
    if number != number or number in (float("inf"), float("-inf")):
        return v
    return number if str(number) == v else v
