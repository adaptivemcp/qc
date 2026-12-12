# MCP SDK tiers: where we stand

[The MCP SDK tiering system](https://modelcontextprotocol.io/community/sdk-tiers)
grades SDKs on conformance, feature tracking, triage, releases, documentation,
dependency policy and roadmap, with three tiers and measurable thresholds.

**We are not an SDK.** QC is an MCP **server** (stdio and Streamable HTTP) plus a CLI;
it consumes the Python `mcp` SDK (`>=1.2,<2`) rather than publishing one. There is no
tier to apply for. The checklist still applies to the parts we do implement — the
server surface is protocol code, and the project-hygiene requirements are just good
practice — so this page grades us against it honestly.

| Requirement | Status | Where we stand |
| --- | --- | --- |
| **Conformance tests** | ✗ | We do not run [`@modelcontextprotocol/conformance`](https://github.com/modelcontextprotocol/conformance) (it targets the protocol, not a language). Our coverage is behavioural: `tests/e2e/test_mcp_stdio.py` drives the real server over stdio, and `tests/contract/` pins the tool contracts. Neither is protocol conformance. |
| **New protocol features** | ◐ | `mcp>=1.2,<2` is a wide range with a real ceiling, and `SPEC.md` fixes the behaviour we implement. There is no published timeline for adopting a protocol release, and no mapping from `mcp` SDK versions to spec versions we support. |
| **Issue triage** | ✓ | Type and status labels are the required set: `bug`, `enhancement`, `question`; `needs confirmation`, `needs repro`, `ready for work`, `good first issue`, `help wanted`. The windows are published in [`CONTRIBUTING.md`](../CONTRIBUTING.md) and measured by `tools/triage/report.py`: first label within **2 business days**. |
| **Critical bug resolution** | ✓ | `P0`–`P3` replace the old `priority:high|medium|low` labels (existing issues migrated: high→`P1`, medium→`P2`, low→`P3`). [`CONTRIBUTING.md`](../CONTRIBUTING.md) commits to **1 business day** to acknowledge a `P0` and **7 calendar days** to fix *or document a mitigation*, measured from the issue's own events. |
| **Stable release** | ◐ | `0.2.1`. The tiers define stable as `1.0.0`+ without pre-release identifiers, so this is pre-stable by that definition — appropriate for a project still implementing against `SPEC.md`. |
| **Documentation** | ✓ | `README.md`, `SPEC.md` (62 KB, the source of truth), `SECURITY.md`, and `docs/` (ADR, connectors, mcp, policies, operations, profiling, synthetic data, gaps). The gap document even states its own review cadence. |
| **Dependency policy** | ◐ | Dependencies use bounded ranges (`>=x,<y`), which is the right shape, and `pyproject.toml` is the single source. There is no published update cadence or advisory-response policy. |
| **Roadmap** | ✓ | [`roadmap.md`](roadmap.md) (2026-11-06) is the forward-looking companion to `gaps.md`: the 1.0 blockers with where each lands, the carried-over deferrals, and a rule that the page shrinks rather than accumulates. `gaps.md` stays the point-in-time review it says it is. |
| **Conformance score / advancement** | N/A | Only applies to SDKs applying for a tier. |

## What we would change first

1. ~~**Publish the triage and P0 commitments.**~~ **Done 2026-12-13 (#44):**
   [`CONTRIBUTING.md`](../CONTRIBUTING.md) publishes 2 business days to first label, 1 to
   acknowledge a `P0`, 7 to fix or mitigate it, 30 for a `P1`, and keeps `SECURITY.md`'s 5;
   `tools/triage/report.py` reports breaches.
2. ~~**Add a short roadmap.**~~ **Done 2026-11-06:** [`roadmap.md`](roadmap.md) is the
   forward-looking companion, covering the 1.0 blockers, the deferrals, and an ordering
   rule ("move what shipped, delete what no longer matters").
3. **Run the conformance suite against the server.** `tests/e2e/` already speaks MCP;
   pointing the official harness at the stdio server would turn behavioural confidence
   into protocol evidence, and the expected-failures baseline makes adopting it
   incremental.
