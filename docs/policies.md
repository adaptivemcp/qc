# Policies

A policy is a declarative set of allowed operations, field handling,
budgets, and disclosure rules (SPEC 5.7, 13). **Deny by default.** A
policy can never grant more access than the server's configured ceiling.

## File location and format

Policies live in `policies/<name>.yaml` inside the project (YAML or
JSON). `qc init` writes `policies/strict-local.yaml`.

```yaml
version: 1
name: strict-local
description: Deny-by-default local policy
defaults:
  source_access: deny        # unlisted sources denied
  raw_row_output: deny       # raw rows denied everywhere
  source_writes: deny
  external_egress: deny
  profile_disclosure: aggregate_only   # none | aggregate_only | full
  external_model_calls: false
budget:
  max_rows: 10000
  max_bytes: 16777216
  max_runtime_seconds: 120
  max_queries: 100
  allow_full_scan: false
export_allowed: false
write_allowed: false
allow_raw_samples: false
rare_category_min: 5
allowed_destinations: []      # required non-empty if export_allowed
sources:
  analytics-readonly:
    access: read
    datasets:
      - public.orders
      - public.customers
    columns:
      customer_email: {action: synthetic}
      customer_name: {action: synthetic}
      order_id:      {action: tokenize}
      created_at:    {action: generalize, generalize_format: month}
      total_amount:  {action: keep}
      notes:         {action: manual_review}
```

## Semantics and precedence

Effective access for an operation = **ceiling ∩ policy ∩ request**; the
narrowest wins.

1. **Server ceiling** (`qc.toml` `[budgets]`/`[security]`) — hard caps
   on rows/bytes/runtime/queries, inline MCP rows, raw MCP rows, writes,
   model calls. Policy can only narrow these.
2. **Policy defaults** — apply to anything not explicitly listed.
3. **Per-source entry** — `access: read|deny`, dataset allowlist
   (empty list = none; `*` is rejected), per-column actions.
4. **Request** — tool/command arguments can only narrow further
   (e.g. `--limit`, `--max-queries`).

Column lookup is exact-name. Columns **not listed** under
`sources.<name>.columns` get `manual_review` — they are redacted in
previews and block export until reviewed (fail closed).

## Actions

| Action | Effect | Notes |
|---|---|---|
| `keep` | pass through unchanged | only for approved non-sensitive fields |
| `mask` | mask characters (`mask_char`, `mask_keep_prefix/suffix`) | structure-preserving: one original character is replaced by one mask character, so `mask_char` must be exactly one character (a multi-character one is rejected when the policy is loaded). Windows that overlap or exceed the value keep at most one character on each side |
| `redact` | replace with `[REDACTED]` | value gone; a NULL stays NULL (there is no value to redact, and turning it into the marker would invent one) |
| `generalize` | reduce precision (`generalize_format`) | `year`, `month`, `day`, `age_band_10`, `first_digit`; an unknown format is rejected when the policy file is loaded. `month`/`day` keep an ISO-shaped prefix (ASCII digits only) and fall back to a coarser field, then to redaction, for anything that is not a date; `year` accepts four ASCII digits only, and `first_digit` keeps a leading ASCII digit or redacts (a padded, signed or alphabetic value has no first digit to keep). An impossible band width (`age_band_0`) is rejected at load and redacts in a hand-built policy, a non-finite age (`1e400`, `inf`) redacts instead of aborting the export, and a negative age redacts rather than being banded (or truncated into a plausible band) |
| `tokenize` | keyed-HMAC pseudonym `tok_…` | **linkable, not anonymization**; the value's type is part of the pseudonym, so `1` and `"1"` differ. Key from `QC_TOKENIZATION_KEY` or ephemeral. The variable is read as bytes when it is all hex digits (even length, at least 32) and as a passphrase otherwise (at least 16 characters); an empty or too-short value is refused rather than silently falling back |
| `synthetic` | generated replacement (preview emits a placeholder token; `generate run` produces real values) | format/distribution-aware |
| `drop` | exclude the column | a dataset whose every column is dropped has nothing to export; the export refuses rather than writing `{}` records or blank lines |
| `manual_review` | block export until a human decides | default for unlisted columns |

## Validation

```bash
qc policy validate policies/strict-local.yaml
```

Rejects: unknown keys, invalid actions/access, `*` dataset wildcards,
read access with an empty dataset list, `export_allowed` without
`allowed_destinations`, and malformed budgets. Validation runs after
`qc policy grant` mutations too.

## Granting access explicitly

Deny-by-default means an unlisted source cannot be read. Granting is an
explicit, auditable step:

```bash
qc policy grant strict-local analytics --dataset public.orders
qc policy apply strict-local analytics.public.orders   # preview the decision
```

## Budget semantics

- `max_rows` / `max_bytes` / `max_queries` / `max_runtime_seconds` —
  per-operation and narrowed by the server ceiling; `0` means "none allowed", not
  "unlimited". For the runtime budget that means the deadline is *now*: every probe after
  sampling is refused and recorded as `runtime_deadline`, rather than the `0` falling back to
  the policy ceiling.
- **`max_bytes` is checked against a probe's *estimated* cost**, before it runs. A connector
  that publishes no byte estimate (the fixture connector; catalog-wide reads) cannot be
  bounded in advance, so a byte budget — including `0` — refuses nothing there; those reads
  are bounded by `max_rows`/`max_queries` and the connector's own limits. Measured
  2026-12-10: `--max-bytes 0` produces the same profile as the default on the fixture
  source. `BudgetUsage.exhausted` still reports an actual overrun (`max_bytes`) for
  connectors that report returned bytes.
- `allow_full_scan: false` (default) blocks any probe needing a full
  table read; `qc profile run --allow-full-scan` must *also* pass policy.
- `allow_raw_samples` + `defaults.raw_row_output: allow` are both
  required before any raw row can leave the process.

## Disclosure levels

`profile_disclosure` controls profile artifacts and MCP `get_profile`:

- `none` — column names themselves redacted (`col_0`, …).
- `aggregate_only` *(default)* — counts, types, confidences; **no**
  category values, no examples.
- `full` — category values and sensitivity detail included, still
  subject to minimum-group suppression. It is **dataset-scoped**: with the
  default server ceiling (`[security] raw_mcp_rows = false`), the
  `PROFILE_DISCLOSE` check requires the profile's own dataset to be
  granted by the policy, and denies (naming that dataset) otherwise. The
  ceiling's `raw_mcp_rows` switch is about raw *rows*; setting it to `true`
  also permits `full` without the dataset grant, which is a wider opening
  than most deployments need.

## Migration and versioning

`schema_version` is embedded in every serialized artifact; unknown
future versions fail with an actionable error. Policy `version` (a free
string) is recorded in audit events and MCP provenance. Semantic changes
bump `schema_version` and ship an explicit migration (SPEC 14).
