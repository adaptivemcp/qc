"""The triage-window arithmetic behind CONTRIBUTING.md (issue #44).

The measurement is part of the commitment, so the arithmetic is pinned: a window that
silently changed, or an event the code stopped looking at, would make a published promise
unverifiable. No network here — `tools/triage/report.py` fetches, this decides.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "triage"))

from report import P0_FIX, P1_FIX, assess

NOW = datetime(2026, 12, 13, tzinfo=UTC)


def at(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")


def label(name: str, days_ago: float) -> dict:
    return {"event": "labeled", "label": {"name": name}, "created_at": at(days_ago)}


def comment(author: str, days_ago: float) -> dict:
    return {"user": {"login": author}, "created_at": at(days_ago)}


def test_a_prompt_triage_is_not_a_breach() -> None:
    issue = {"number": 1, "created_at": at(10), "closed_at": at(2)}
    found = assess(issue, [label("bug", 9)], [], now=NOW, owner="kemalelmizan")
    assert found == []


def test_a_late_first_label_is_reported_with_its_elapsed_time() -> None:
    issue = {"number": 2, "created_at": at(10), "closed_at": None}
    found = assess(issue, [label("bug", 5)], [], now=NOW, owner="kemalelmizan")
    assert [(b.signal, b.window, round(b.elapsed.total_seconds() / 86400, 1)) for b in found] == [
        ("first label", timedelta(days=2), 5.0)
    ]


def test_a_p0_past_its_acknowledgement_and_fix_windows() -> None:
    issue = {"number": 3, "created_at": at(20), "closed_at": at(1)}
    events = [label("bug", 19), label("P0", 12)]
    comments = [comment("someone-else", 11), comment("kemalelmizan", 10)]
    found = assess(issue, events, comments, now=NOW, owner="kemalelmizan")
    signals = {(b.signal, round(b.elapsed.total_seconds() / 86400, 1)) for b in found}
    # labelled 12 days ago, acknowledged 10 days ago (2 days, window 1), closed 1 day ago (11
    # days, window 7).
    assert signals == {("P0 acknowledgement", 2.0), ("P0 resolution", 11.0)}
    assert timedelta(days=7) == P0_FIX


def test_a_mitigation_counts_as_resolving_p0() -> None:
    # The issue is closed one day after the label: the window is about the impact, and a
    # documented mitigation closes it even without a patch.
    issue = {"number": 4, "created_at": at(10), "closed_at": at(5)}
    # Triaged promptly (the `bug` label at day 9), then a P0 at day 6 acknowledged at day 5.5 and
    # closed a day later — the mitigation path, inside both P0 windows.
    events = [label("bug", 9), label("P0", 6)]
    comments = [comment("kemalelmizan", 5.5)]
    assert assess(issue, events, comments, now=NOW, owner="kemalelmizan") == []
    assert timedelta(days=30) == P1_FIX
