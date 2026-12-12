# Contributing

Thanks for taking the time to report something or send a change. This page is short on
purpose: it states what you can expect from a report, and what a change needs to pass.

## What we commit to

Issue triage is a commitment about *time*, not about the answer. These windows are measured
from the events on the issue itself (`createdAt`, the label event, the first maintainer
comment, `closedAt`), so they can be checked rather than asserted.

| Signal | Window | Measured from |
| --- | --- | --- |
| First triage label on a new issue | **2 business days** | issue `createdAt` → first `labeled` event |
| `P0` acknowledged by a maintainer | **1 business day** | `P0` label event → first maintainer comment |
| `P0` fixed **or mitigated** | **7 calendar days** | `P0` label event → `closed` event |
| `P1` resolved | **30 calendar days** | `P1` label event → `closed` event |
| Security report acknowledged | **5 business days** | stated in [`SECURITY.md`](SECURITY.md); unchanged |

Three rules keep the numbers honest:

- **“Fixed or mitigated” is explicit.** A documented workaround, linked from the issue,
  closes the `P0` window. The commitment is to resolving the impact, not to shipping a
  patch in seven days; a rushed patch is worse than an honest mitigation.
- **A missed window is reported, not hidden.** The measurement is part of the
  commitment: `tools/triage/report.py` prints breaches, and a miss is stated in the
  issue rather than quietly re-labelled. It needs `gh` and network access, so it is a
  quarterly manual check, deliberately **not** part of the offline `tools/ci` gate.
- **No bot promises.** The windows are measured from labels a person applied. Automating
  “we will respond in 2 days” without the capacity to keep it makes the metric worse.

## Sending a change

- `uv run python tools/ci/run.py` must pass — checks, package, e2e, integration-db and
  conformance. It is the same plan CI runs.
- One logical change per pull request. A formatting sweep is its own pull request
  (`pnpm format` is diff-scoped; see the note in the plan).
- A user-facing change needs a line in the release notes the tag carries; the version
  lives in `pyproject.toml`, and releases are cut from a tag, never by hand.
- Never weaken a security control to make a test pass. If a check is in the way, say why
  in the pull request instead of disabling it.
