"""`docs/mcp.md`'s tool table is the tool inventory a client author reads first.

`TOOL_SPECS` is what the server actually serves; the table names every tool, its inputs and
what it returns. Nothing compared the two, so a renamed or removed tool left the docs
advertising a call that fails, and a new tool was missing from the only list most users read.
"""

from __future__ import annotations

import re
from pathlib import Path

from qc.mcp.schemas import TOOL_SPECS

DOC = Path(__file__).resolve().parents[2] / "docs" / "mcp.md"

TOOLS_HEADING = "## Tools (v1)"
EXCLUDED_HEADING = "### Explicitly excluded"


def tool_rows() -> list[tuple[str, str, str]]:
    """(name, input, returns) for every row of the Tools (v1) table."""
    text = DOC.read_text(encoding="utf-8")
    section = text[text.index(TOOLS_HEADING) : text.index(EXCLUDED_HEADING)]
    rows = []
    for line in section.splitlines():
        if not line.startswith("| `"):
            continue
        # `output_format` (`summary`\|`inline`) escapes a pipe, so split only on the real
        # separators; a naive split sees four cells and fails on a correct row.
        cells = [
            cell.strip().replace("\\|", "|")
            for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"))
        ]
        assert len(cells) == 3, f"a tool row must have name/input/returns: {line}"
        rows.append((cells[0].strip("`"), cells[1], cells[2]))
    return rows


def test_the_table_lists_exactly_the_registered_tools() -> None:
    served = {spec.name for spec in TOOL_SPECS}
    documented = [name for name, _, _ in tool_rows()]

    assert len(documented) == len(set(documented)), f"a tool is listed twice: {documented}"
    assert sorted(documented) == sorted(served), (
        "docs/mcp.md and TOOL_SPECS disagree: "
        f"documented-but-not-served={sorted(set(documented) - served)}, "
        f"served-but-not-documented={sorted(served - set(documented))}"
    )


def test_every_row_states_what_the_tool_returns() -> None:
    # A name with an empty Returns cell documents nothing a client can rely on.
    for name, inputs, returns in tool_rows():
        assert inputs, f"`{name}` has no Input cell"
        assert returns, f"`{name}` has no Returns cell"
