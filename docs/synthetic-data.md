# Synthetic data

QC generates records that preserve selected statistical and structural
properties **without copying source rows**, then validates the result
against the learned profile (SPEC section 9).

> **Synthetic ≠ anonymous.** Empirical-distribution synthesis can leak
> information (membership inference, rare-combination replay). QC does
> **not** claim differential privacy (ADR-005). Every report carries this
> warning. Use policies, rare-category suppression, and review — not the
> word "anonymous" — to decide what is safe to share.

## Workflow

```bash
qc generate plan <profile-id> --rows 1000 --seed 42 --locale en_US
qc generate run reports/plan_....plan.json --output output/synth.jsonl \
  --report reports/gen.report.json [--strict] [--allow-fallbacks]
qc generate validate output/synth.jsonl --profile <profile-id>
```

`generate run` fails with exit code 7 if any **hard** constraint cannot
be satisfied; `--strict` also fails on soft distribution misses.

## Strategy registry (preference order)

1. **Explicit user strategy** (`--strategy` overrides in the plan)
2. **Declared schema constraints** (uniqueness, keys)
3. **Strongly inferred format generators** — email (`@example.invalid`),
   UUID, shape-preserving identifiers. An identifier keeps the *dominant*
   observed shape (the one with the highest coverage), with its digit runs
   replaced by random digits of the same length; a rare longer shape does not
   win. Patterns are normalized to lower case at profile time, so the shape's
   letters are reproduced in that normalized case.
4. **Semantic Faker providers** — names, addresses (locale from plan;
   inferred only when confidence is sufficient)
5. **Learned categorical/distribution samplers** — observed frequencies,
   numeric ranges, temporal ranges, boolean rates
6. **Generic type-aware generators** — string lengths, JSON shapes
7. **Fail closed** — a `GenerationError` naming the column and its logical type unless
   `--allow-fallbacks` is passed; then the column is recorded as a strategy fallback and
   filled with the type-aware generic value

Every strategy implements `can_generate / plan / generate`. A unique
column never selects the bounded categorical pool (it cannot satisfy
uniqueness). Uniqueness itself is enforced two ways, because retrying is not
enough on a tight range — **hard constraints are never silently weakened**
(SPEC 9.6):

- an **integer** column whose observed range holds at most a million values
  draws from a shuffled pool built from that range, without replacement, so a
  100-row plan inside `[1, 100]` fills every slot and is reproducible from the
  seed;
- any other column (text, decimal, float, a wider range) retries the strategy
  up to 100 times and then fails with the column and strategy named;
- an integer range too small for the requested rows fails **before** the first
  row with "holds only N" rather than exhausting retries. A decimal range is
  continuous, so that arithmetic never applies to it, and its pool is never
  used — a truncated integer pool would emit values the source never had.
- the pool's bounds come from the profile's stored strings, not through a
  float: `int(float("9007199254740993"))` is 2**53, which invented a value
  below the observed minimum and made a 3-value range look like it held 5.

## Reproducibility

Same profile + same seed + same versions ⇒ byte-identical output
(`--seed`/plan `seed`, `Faker.seed`, and `random.Random(seed)` are all
derived from the plan). The generation report records `seed`,
`strategy_version`, and `tool_version`. Source-dependent variation can
still occur if the _profile itself_ changes between runs.

## Fidelity validation (SPEC 9.5)

Metrics distinguish **hard constraints** from **soft tolerances**:

| Metric                                                                                  | Kind                                                            | Default tolerance            |
| --------------------------------------------------------------------------------------- | --------------------------------------------------------------- | ---------------------------- |
| `type_validity`                                                                         | hard                                                            | ≥0.95 of values type-correct |
| `uniqueness`                                                                            | hard, key-like columns only, when the profile says exact-unique | ≥0.99                        |
| `null_rate` drift                                                                       | soft                                                            | ±0.05                        |
| numeric `range` out-of-bounds rate                                                      | soft                                                            | ≤0.10                        |
| `categorical_tvd` (total variation over the union of observed and generated categories) | soft                                                            | ≤0.15                        |

There is no referential-integrity or length-distance metric: generation is per dataset, and a
single dataset's rows cannot establish a relationship. The `type_validity` tolerance is the
`format_validity` entry of `DEFAULT_TOLERANCES`.

Report fields: `constraint_violations` (hard), `approximated_properties`
(soft), `preserved_properties`, `strategy_fallbacks`, `warnings`,
`runtime_seconds`, `seed`. Reports never contain raw source values.

## Null and falsy behavior

Observed null rates are reproduced with the seeded RNG (SPEC 9.2) and
validated within tolerance. Empty-string, whitespace-only, zero, and
false rates are tracked separately in the profile (`FalsyStats`). The
categorical comparison treats every falsy group as one `__falsy__` bucket:
the profile keeps them as keyed digests with no display, and the generator
does **not** sample them as categories — nulls come from the null-rate path,
so a 20%-null column stays at 20% instead of adding the bucket's weight on
top (which generated ~35%). A _string_ that merely looks nullish (`"null"`)
is a real category and stays distinct.

## Privacy controls

- Rare categories below `rare_category_min` are suppressed at profile
  time and never reach the generator: generated values come only from the
  surviving categories. The fidelity metric compares the union of observed and
  generated categories, so a category that appears only on one side counts as a
  mismatch — the tail is _measured_, not emitted.
- Whole source rows are never used as generation shortcuts.
- Free text defaults to redaction (`[synthetic free text]`); values are
  never sent to an LLM.
- Emails use the reserved `example.invalid` domain; phone-like values
  use fictional `555` ranges and are reported as _not guaranteed
  unassigned_.
- Identifiers are format-compatible but **not** the original values;
  tokenization (if used) is keyed HMAC, never a plain hash.
- Optional privacy review: flag near-duplicates and rare combinations
  (bounded by profile evidence).

## Relational consistency

- Primary-key uniqueness enforced; foreign keys reference generated
  parent keys when the relationship is declared/verified.
- Temporal ordering (e.g. `created_at <= updated_at`) and numeric
  constraints (`quantity >= 0`) supported via typed constraint specs —
  no arbitrary code execution in profiles or policies (SPEC 9.4).
- v1 generates single-dataset records; multi-dataset dependency ordering
  is declarative (recorded as a report warning) until the relational
  scheduler lands.
