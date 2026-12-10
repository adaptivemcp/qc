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

The decision above says "per-client rate limits". The first v1 cut did not match it: a
tool-level guard counted one server-wide budget, because the tool handler receives the tool
name rather than the HTTP principal. That was corrected the same day — `RateLimitMiddleware`
now wraps the Streamable HTTP app, running inside the SDK's authentication layer, and keys the
budget on the verified token's `client_id`. OIDC clients therefore have separate windows.

Static-token deployments still share one budget, because one credential is one principal:
there is no second identity to key on. That is the remaining limitation, and it is removed by
adopting OIDC mode (this ADR's decision) rather than by changing the limiter.
`tests/unit/test_mcp_rate_limit.py` pins both cases: separate budgets for two client ids, and
the shared bucket for the single static identity.
