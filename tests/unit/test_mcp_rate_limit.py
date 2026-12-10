"""The HTTP transport's rate limit: one budget for the process, enforced and bounded.

SPEC 12.6 asks for per-client limits. What ships is a *server-wide* budget, because the
tool-handler seam is handed the tool name and the SDK's request context carries the JSON-RPC
request — not the HTTP principal — so there is no client id to key on; and with the default
static token every caller presents the same credential anyway. `docs/operations.md` says this
rather than promising per-client enforcement, and `qc#66` tracks the gap.

These tests pin the behaviour that exists, including the part that would be wrong under a
per-client reading (the budget is shared across tools), so switching to per-client limiting
has to change them deliberately.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import pytest

from qc.domain.errors import BudgetExceededError
from qc.mcp.server import _rate_limit_guard


def _guard(limit: float, window: float = 60.0) -> tuple[Any, list[float]]:
    """A guard with a fake clock, so the window is arithmetic rather than a sleep."""
    now = [0.0]
    return _rate_limit_guard(defaultdict(list), window, limit, clock=lambda: now[0]), now


def test_the_budget_allows_exactly_the_configured_calls() -> None:
    guard, _ = _guard(limit=3)

    for _ in range(3):
        guard("qc_profile")

    with pytest.raises(BudgetExceededError) as raised:
        guard("qc_profile")
    assert raised.value.dimension == "rate_limit"
    assert "server-wide" in raised.value.message


def test_the_window_slides_and_its_boundary_is_exclusive() -> None:
    guard, now = _guard(limit=1, window=60.0)
    guard("qc_profile")

    now[0] = 59.999
    with pytest.raises(BudgetExceededError):
        guard("qc_profile")

    # A hit exactly one window old is no longer counted (`now - t < window`).
    now[0] = 60.0
    guard("qc_profile")


def test_a_rejected_call_does_not_consume_the_next_window() -> None:
    guard, now = _guard(limit=1, window=60.0)
    guard("qc_profile")

    now[0] = 30.0
    with pytest.raises(BudgetExceededError):
        guard("qc_profile")

    # The refusal must not be recorded as a call, or one blocked client would extend its own
    # penalty into the following window.
    now[0] = 60.0
    guard("qc_profile")


def test_the_budget_is_shared_across_tools_because_there_is_no_client_identity() -> None:
    guard, _ = _guard(limit=1)
    guard("qc_profile")

    with pytest.raises(BudgetExceededError):
        guard("qc_sanitize")
