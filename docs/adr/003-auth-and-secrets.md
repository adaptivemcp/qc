# ADR-003: Secret references and remote authentication

**Status:** accepted (default) · **Date:** 2026-10-12

## Context

SPEC §19.3 prefers an established identity layer for remote MCP;
§19.4 starts with environment references and OS credential stores.

## Decision

- **Secrets**: `connection_ref` scheme with resolvers
  `env:`, `file:` (chmod 600 enforced), `keyring:`, `cmd:`. Plaintext
  credentials are rejected by `SourceConfig` validation. Resolved values
  never reach artifacts, logs, or errors.
- **Remote MCP auth**: bearer token from a secret reference
  (`env:QC_MCP_HTTP_TOKEN`) enforced by the HTTP transport in v1, with
  per-client rate limits and explicit source allowlists. Deployment
  documentation recommends placing the service behind an OIDC-capable
  gateway; the native **resource-server** path (QC validating provider
  JWTs: signature, `iss`/`aud`, scopes) is designed in
  `docs/operations.md` "Remote MCP identity (OIDC)" and deferred to a
  later change.

## Consequences

- v1 ships without custom password auth; token auth is a stopgap that
  composes with any reverse proxy.
- The designed OIDC path is a **mode** (`mcp.http.mode = "static" | "oidc"`),
  so adopting it is additive: an unconfigured deployment keeps the static
  bearer exactly as shipped, and the verifier swap is isolated to
  `src/qc/mcp/server.py`.
- Keyring support is optional (extra dependency), env/file/cmd always
  available.

## Amendment (2026-12-10)

The decision above says "per-client rate limits"; what v1 shipped is **one server-wide
budget** (`rate_limit_per_minute`) shared by every tool and caller. The tool-handler seam
receives the tool name, not the HTTP principal, so there is no client id there, and the
static-token deployment has one credential to attribute anyway. `docs/operations.md` now
states the limit that exists, the trade (one caller can spend the budget for everyone), and
the two honest places for per-client limits: an ASGI middleware where the authenticated
`client_id` still exists, or the gateway in front of QC. Tracked as
[#66](https://github.com/adaptivemcp/qc/issues/66); `tests/unit/test_mcp_rate_limit.py` pins
the current behaviour so the wording cannot drift again without a failing test.
