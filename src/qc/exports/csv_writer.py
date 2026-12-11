"""CSV writer with null encoding and formula-injection protection (SPEC 10.2)."""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path
from typing import Any

# Formula-injection prefixes for spreadsheet-facing CSV (SPEC 10.2)
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# The null sentinel, and the family of strings that would read back as it. A literal `\N` in the
# data is indistinguishable from a null cell once written, so the writer adds one leading
# backslash and the reader removes it: `\N` is null, `\\N` is the text `\N`, `\\\N` is `\\N`.
_NULL_SENTINEL = "\\N"
_SENTINEL_FAMILY = re.compile(r"\\+N")
_ESCAPED_SENTINEL = re.compile(r"\\{2,}N")


def escape_null_sentinel(text: str) -> str:
    """One extra backslash on a value that would otherwise read back as the null sentinel."""
    return "\\" + text if _SENTINEL_FAMILY.fullmatch(text) else text


def unescape_null_sentinel(text: str) -> str:
    """Undo one escape backslash; ordinary text (including the bare sentinel) is returned as is."""
    return text[1:] if _ESCAPED_SENTINEL.fullmatch(text) else text


def csv_safe(value: Any, *, protect_formulas: bool = True) -> str:
    """Render a cell: explicit null encoding + optional formula escaping."""
    if value is None:
        return _NULL_SENTINEL  # documented null sentinel (see manifest)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        import json

        text = json.dumps(value, ensure_ascii=False, default=str)
    else:
        text = escape_null_sentinel(str(value))
    # A *number* is not a formula. Prefixing its sign turned every exported numeric column
    # into text (`-1.5` became `'-1.5`, which a spreadsheet shows literally). A string that
    # starts with `+`/`-` keeps the conservative treatment: it may be `-cmd|…`, not a number.
    numeric = isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)
    if protect_formulas and text and text[0] in _FORMULA_PREFIXES and not numeric:
        return "'" + text
    return text


def write_csv_rows(
    path: Path,
    rows: Iterable[dict[str, Any]],
    *,
    delimiter: str = ",",
    header: bool = True,
    protect_formulas: bool = True,
) -> int:
    """Write rows as UTF-8 CSV; returns row count.

    Manifest must record null encoding (``\\N``) and that formula
    protection was applied.
    """
    row_list = list(rows)
    fieldnames: list[str] = []
    for row in row_list:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(key)
    count = 0
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(
            fh,
            delimiter=delimiter,
            quoting=csv.QUOTE_MINIMAL,
            lineterminator="\n",
        )
        if header and fieldnames:
            # Header cells reach the spreadsheet exactly like value cells, and a column name
            # comes from the source schema: without the same guard, a column named `=SUM(A1)`
            # was the one formula a "protected" export still executed.
            writer.writerow(
                [csv_safe(name, protect_formulas=protect_formulas) for name in fieldnames]
            )
        for row in row_list:
            writer.writerow(
                [csv_safe(row.get(k), protect_formulas=protect_formulas) for k in fieldnames]
            )
            count += 1
    return count
