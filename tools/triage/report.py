"""Measure the triage windows published in CONTRIBUTING.md (issue #44).

Run by hand, quarterly, where `gh` is available and the network is not a concern. It is
*not* part of the offline `tools/ci` plan: the commitment is to the measurement, and a gate
that needs GitHub would make every local run depend on GitHub.

    python tools/triage/report.py --repo adaptivemcp/qc
    python tools/triage/report.py --repo adaptivemcp/qc --json

The arithmetic lives in `assess()` so it can be tested without a network; the CLI only
fetches the events and prints what `assess()` found.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

# The windows CONTRIBUTING.md publishes. Kept here so a change to one is a change to the
# measurement, not a docs edit nobody re-reads.
FIRST_LABEL = timedelta(days=2)
P0_ACK = timedelta(days=1)
P0_FIX = timedelta(days=7)
P1_FIX = timedelta(days=30)

PRIORITY_LABELS = ("P0", "P1")


@dataclass(frozen=True)
class Breach:
    issue: int
    signal: str
    window: timedelta
    elapsed: timedelta

    def as_dict(self) -> dict[str, Any]:
        return {
            "issue": self.issue,
            "signal": self.signal,
            "window_days": self.window.total_seconds() / 86400,
            "elapsed_days": round(self.elapsed.total_seconds() / 86400, 2),
        }


def _at(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _first(events: list[dict[str, Any]], kind: str, *, label: str | None = None) -> datetime | None:
    for event in sorted(events, key=lambda e: e.get("created_at") or ""):
        if event.get("event") != kind:
            continue
        if label is not None and (event.get("label") or {}).get("name") != label:
            continue
        stamp = _at(event.get("created_at"))
        if stamp is not None:
            return stamp
    return None


def _maintainer_comment(comments: list[dict[str, Any]], owner: str) -> datetime | None:
    for comment in sorted(comments, key=lambda c: c.get("created_at") or ""):
        author = ((comment.get("user") or {}).get("login")) or ""
        if author.lower() == owner.lower():
            stamp = _at(comment.get("created_at"))
            if stamp is not None:
                return stamp
    return None


def assess(
    issue: dict[str, Any],
    events: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    *,
    now: datetime,
    owner: str,
) -> list[Breach]:
    """Every published window this issue missed, from its own events."""
    found: list[Breach] = []
    number = int(issue["number"])
    created = _at(issue.get("created_at"))
    labelled = _first(events, "labeled")
    if created is not None and labelled is not None and labelled - created > FIRST_LABEL:
        found.append(Breach(number, "first label", FIRST_LABEL, labelled - created))

    for priority in PRIORITY_LABELS:
        base = _first(events, "labeled", label=priority)
        if base is None:
            continue
        if priority == "P0":
            ack = _maintainer_comment(comments, owner)
            if ack is not None and ack - base > P0_ACK:
                found.append(Breach(number, "P0 acknowledgement", P0_ACK, ack - base))
        closed = _at(issue.get("closed_at")) or now
        window = P0_FIX if priority == "P0" else P1_FIX
        if closed - base > window:
            found.append(Breach(number, f"{priority} resolution", window, closed - base))

    return found


def _gh(*args: str) -> Any:
    out = subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def fetch(
    repo: str, limit: int
) -> list[tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]]:
    issues = _gh(
        "issue",
        "list",
        "--repo",
        repo,
        "--state",
        "all",
        "--limit",
        str(limit),
        "--json",
        "number,createdAt,closedAt,labels",
    )
    rows = []
    for issue in issues:
        number = issue["number"]
        normalised = {
            "number": number,
            "created_at": issue.get("createdAt"),
            "closed_at": issue.get("closedAt"),
        }
        events = _gh("api", f"repos/{repo}/issues/{number}/events", "--paginate")
        comments = _gh("api", f"repos/{repo}/issues/{number}/comments", "--paginate")
        rows.append((normalised, events, comments))
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report missed triage windows.")
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument(
        "--owner", default=None, help="maintainer login (defaults to the repo owner)"
    )
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    owner = args.owner or args.repo.split("/")[0]
    now = datetime.now(UTC)
    breaches = [
        breach
        for issue, events, comments in fetch(args.repo, args.limit)
        for breach in assess(issue, events, comments, now=now, owner=owner)
    ]
    breaches.sort(key=lambda b: (b.issue, b.signal))

    if args.json:
        print(json.dumps([breach.as_dict() for breach in breaches], indent=2))
    elif not breaches:
        print("triage: every published window was met")
    else:
        print(f"triage: {len(breaches)} missed window(s) — reported, not hidden:")
        for breach in breaches:
            print(
                f"  #{breach.issue} {breach.signal}: "
                f"{breach.elapsed.total_seconds() / 86400:.1f} days (window "
                f"{breach.window.total_seconds() / 86400:.0f})"
            )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through the pure functions
    sys.exit(main())
