"""The inline byte ceiling is enforced, not just configured.

`docs/mcp.md` (and the module docstring) say inline responses are bounded by
`max_inline_mcp_rows` *and* `max_inline_mcp_bytes`. Only the row count was checked, so one
large sanitized row could leave QC at any size — the byte field was wired through config and
policy but read by nothing. These tests pin the bound, and the stdio e2e test drives it
through the real server.
"""

from __future__ import annotations

import json

import pytest

from qc.domain.errors import BudgetExceededError
from qc.mcp.service import _enforce_inline_bytes, _payload_bytes


def test_a_payload_at_or_under_the_cap_passes() -> None:
    rows = [{"name": "x" * 10}]
    size = _payload_bytes(rows)

    # The boundary is inclusive: "bounded by" means at the cap is allowed.
    _enforce_inline_bytes(rows, size)
    _enforce_inline_bytes(rows, size + 1)


def test_an_oversized_payload_is_refused_and_names_the_limit() -> None:
    rows = [{"name": "x" * 100}]
    size = _payload_bytes(rows)

    with pytest.raises(BudgetExceededError) as raised:
        _enforce_inline_bytes(rows, size - 1)

    assert raised.value.dimension == "inline_mcp_bytes"
    assert str(size) in raised.value.message
    assert "max_inline_mcp_bytes" in raised.value.message


def test_bytes_are_counted_not_characters() -> None:
    # ACCENT, not ASCII: ten characters, twenty UTF-8 bytes. Measuring `len(str)` would let
    # a non-ASCII payload through at twice the configured budget.
    rows = [{"name": "é" * 10}]
    assert _payload_bytes(rows) == len(json.dumps(rows, ensure_ascii=False).encode("utf-8"))
    assert _payload_bytes(rows) > len(json.dumps(rows, ensure_ascii=False))
