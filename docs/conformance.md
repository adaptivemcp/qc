# Conformance evidence

The 1.0 roadmap asks for protocol conformance evidence. Today the evidence is
*behavioural* — `tests/e2e/` drives the real server over stdio and `tests/contract/` pins
the tool contracts — and neither is protocol conformance. This page is the adoption plan
for the official harness, including the one thing that genuinely blocks it today.

Harness: [`@modelcontextprotocol/conformance`](https://github.com/modelcontextprotocol/conformance).

## Why it is not one command

QC's HTTP transport **requires authentication by design** (`SPEC 12.1`: remote mode must
require a token; the server refuses to start with `require_auth = false`). The harness's
server mode takes only `--url` — it has no header or token option:

```
$ npx @modelcontextprotocol/conformance server --help
  --url <url>                 URL of the server to test
  --scenario <scenario>       Scenario to test
  --suite <suite>             "active" (default), "all", "pending"
  --expected-failures <path>  Path to YAML file listing expected failures
  -o, --output-dir <path>     Save results to this directory
  --spec-version <version>    Filter scenarios by spec version
```

So the adoption path is: **a loopback token-injecting proxy** in front of QC, and the
harness talks to the proxy. That keeps the security stance honest — QC still refuses
unauthenticated HTTP — instead of adding a "conformance mode" that disables the guarantee
being reviewed. The proxy is `tools/conformance/bearer_proxy.py`.

Stdio is not an option for server mode: the harness connects over HTTP. QC's stdio
transport stays the recommended local mode and is covered by `tests/e2e/`.

## The baseline

`tools/conformance/conformance-baseline.yml` is the harness's expected-failures file:

```yaml
server:
  - tools-call-with-progress            # whole scenario may fail
  - server-stateless:sep-2575-server-implements-discover   # one check may fail
client: []
```

It is empty on purpose. The first run *is* how it gets content, and every entry after
that is a reviewed decision. The four rules the harness applies:

| Scenario result | In baseline | Outcome |
| --- | --- | --- |
| fails | yes | exit 0 — expected |
| fails | no | exit 1 — regression |
| passes | yes | exit 1 — stale entry, remove it |
| passes | no | exit 0 |

Entries naming a single check (`<scenario>:<check-id>`) are preferred over whole
scenarios: baselining a scenario to excuse one check stops enforcing its siblings.

## The token proxy

`tools/conformance/bearer_proxy.py` — ASGI, loopback-only, token from the environment:

- refuses any `--listen` host that is not loopback (it forwards a bearer token, so
  `0.0.0.0` would expose an unauthenticated surface);
- reads the token from `QC_MCP_HTTP_TOKEN` (a name you choose with `--token-env`) and never
  from argv, so it does not appear in the process list;
- replaces any caller-supplied `Authorization` header rather than forwarding it;
- strips hop-by-hop headers and streams response chunks, because Streamable HTTP may hold
  an SSE stream open and buffering would turn a working server into a timeout;
- logs no request paths (they can name datasets).

## Harness version — 2026-11-07

The pin moved from `0.1.11` to `0.1.16` after re-running the **same 21-entry baseline**
against the same server behind the proxy:

```
Total: 11 passed, 21 failed      (0 unexpected, 0 stale entries)
```

Identical to the 0.1.11 run, so the bump changes the harness, not the verdict: keep the
baseline and its reasons. A stale entry (a listed scenario that now passes) fails the run,
which is how a fix is forced to delete its line.

## First run — 2026-11-06

Through the proxy, `conformance@0.1.16 server --url http://127.0.0.1:3001/mcp`:

```
Running active suite (30 scenarios) against http://127.0.0.1:3001/mcp
Total: 11 passed, 21 failed
```

Passing: `server-initialize`, `ping`, `tools-list`, `tools-call-simple-text`,
`tools-call-error`, `resources-list`, `prompts-list`, and `dns-rebinding-protection`
(2 checks). The DNS-rebinding pass is worth noting: it is a security check the server
passes on its own, without configuration.

The 19 baseline entries fall into three honest groups — resources/prompts (declined by
SPEC 12.5), tool result shapes (text-only, which is legal MCP), and client-side
capabilities QC has no reason to use (sampling, elicitation, logging, progress).

**The first run also found a defect, now fixed (#46).** `initialize` advertised `prompts`,
`resources`, `completion` and `logging` that the server does not implement — FastMCP
registers those handlers unconditionally, and the SDK derives the capability block from
them. The server is now built with an explicit set:

```json
"capabilities": { "resources": { "subscribe": false, "listChanged": false },
                  "tools": { "listChanged": false } }
```

`resources` is advertised because `dev.adaptivemcp://tools-metadata` really is listable;
prompts, logging and completions are absent because they are not implemented (prompts are
declined by SPEC 12.5). A test compares the advertised set with what `resources/list` and
`tools/list` return, in both directions, so the block cannot drift again.

With the advertisement honest, `completion-complete` and `logging-set-level` are baselined
as *accepted omissions* — MCP logging and completions are optional, and QC's tools never
ask the client for anything. A full run now has **zero unexpected failures**.

## Adoption phases

**Phase 1 — advisory (done).** The run existed, wrote `conformance-results/`, and did not
block while the baseline was being populated.

**Phase 2 — blocking (current).** #46 is fixed, the baseline holds 21 reviewed entries and
a run has zero unexpected failures, so the gate blocks. From here: a new failure fails the
`conformance` job, and a stale baseline entry fails it too (the harness exits 1 when a
baselined scenario starts passing), so the baseline cannot silently shrink. A harness
upgrade that adds scenarios will fail the job — that is the signal to review the new
scenario, not to re-pin.

## The gate

There is no hosted CI: every gate runs on the machine that holds the checkout, through one
plan. The conformance job lives in `tools/ci/plan.yml` and is executed by
`tools/ci/run.py`:

```bash
uv run python tools/ci/run.py conformance   # or: bash tools/conformance/run.sh
```

`tools/conformance/run.sh` is the whole job, and everything in it is throwaway:

- `qc init` into a fresh `mktemp -d`, so no local project is touched;
- the HTTP transport enabled on an **OS-chosen port** (a fixed 8765 collides with a
  developer machine that already runs a server), with the token in
  `QC_MCP_HTTP_TOKEN` — generated per run, never written to disk or argv;
- `tools/conformance/bearer_proxy.py` on a second OS-chosen port, because the harness has
  no header option and QC requires a bearer token;
- a readiness poll before the harness starts, so a slow server fails as "never became
  ready" with its log, not as a harness timeout;
- `trap` cleanup of both processes and the temporary root, on success or failure.

The harness invocation is the documented one, pinned and with the baseline:

```bash
npx -y @modelcontextprotocol/conformance@0.1.16 server \
  --url "http://127.0.0.1:$PROXY_PORT/mcp" \
  --expected-failures tools/conformance/conformance-baseline.yml \
  --output-dir conformance-results
```

`tests/unit/test_conformance_plan.py` parses the plan and the script, so the doc, the plan
and the script cannot name different versions or different baseline paths.

## What this buys, and what it does not

- **Buys**: protocol evidence per scenario, a baseline that cannot go stale silently, and
  a blocking gate (`tools/ci/plan.yml` → `conformance`) that fails on regressions.
- **Does not buy**: an SDK tier claim. QC is a server, not an SDK, and
  [`sdk-tiers.md`](sdk-tiers.md) already says so. `tier-check` is for SDK repositories;
  the server suite is the part that applies here.
- **Does not** make the behavioural tests redundant: conformance covers the wire, the
  contract suite covers QC's own tool semantics.

## Status

| Step | State |
| --- | --- |
| Baseline file with the harness's schema | ✅ `tools/conformance/conformance-baseline.yml` |
| Plan, invocation and runnable gate | ✅ this page, `tools/conformance/run.sh`, `tools/ci/plan.yml` |
| Loopback bearer proxy + tests | ✅ `tools/conformance/bearer_proxy.py` |
| First real run through the proxy | ✅ 11 passed / 21 failed, 2026-11-06 |
| Fix advertised-but-unimplemented capabilities | ✅ [#46](https://github.com/adaptivemcp/qc/issues/46) fixed |
| Advisory phase | ✅ ran while the baseline was populated |
| Blocking gate | ✅ `tools/ci/run.py conformance`; 0 unexpected failures |

Entry points:

```bash
bash tools/conformance/run.sh            # server up, proxied, harness, cleanup
uv run python tools/ci/run.py --list     # every gate this repo runs
npx -y @modelcontextprotocol/conformance@0.1.16 list   # the harness's scenarios
```
