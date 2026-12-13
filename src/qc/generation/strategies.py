"""Generation strategy registry (SPEC 9.1).

Preferred order: explicit override → declared constraints → strongly
inferred format → semantic Faker → learned categorical/distribution →
generic type-aware → fail closed.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, timedelta
from decimal import Decimal
from typing import Any, Protocol

from qc.domain.enums import LogicalType
from qc.domain.errors import GenerationError
from qc.domain.models import ColumnProfile, GenerationPlan, ProfileArtifact
from qc.profiling.type_inference import CURRENCY_CODES, CURRENCY_SYMBOLS


@dataclass
class GenerationContext:
    """Shared state across strategies for one generation run."""

    plan: GenerationPlan
    profiles: dict[str, ProfileArtifact]  # dataset-qualified -> artifact
    faker: Any  # Faker instance
    rng: Any  # random.Random seeded from plan.seed
    row_index: int = 0
    # parent key pools for foreign-key fills: column -> [values]
    key_pools: dict[str, list[Any]] = field(default_factory=dict)
    # value frequencies learned from profiles for categorical sampling
    category_weights: dict[str, list[tuple[Any, float]]] = field(default_factory=dict)
    # without-replacement pools for unique integer columns (built once per column)
    unique_pools: dict[str, list[Any]] = field(default_factory=dict)


@dataclass
class StrategyPlan:
    """Resolved generation recipe for one column."""

    strategy: str
    column: str
    column_profile: ColumnProfile | None = None
    params: dict[str, Any] = field(default_factory=dict)
    fallback: bool = False

    @property
    def profile(self) -> ColumnProfile:
        if self.column_profile is None:
            raise GenerationError(f"column profile not attached for '{self.column}'")
        return self.column_profile


class GenerationStrategy(Protocol):
    name: str

    def can_generate(self, column: ColumnProfile) -> bool: ...

    def plan(self, column: ColumnProfile, context: GenerationContext) -> StrategyPlan: ...

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any: ...


# --------------------------------------------------------------------- helpers


class _BaseStrategy:
    name = "base"

    def can_generate(self, column: ColumnProfile) -> bool:
        return False

    def plan(self, column: ColumnProfile, context: GenerationContext) -> StrategyPlan:
        return StrategyPlan(strategy=self.name, column=column.name, column_profile=column)

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        raise GenerationError(f"strategy {self.name} cannot generate '{plan.column}'")


# ---------------------------------------------------------------- strategies


class CategoricalSampler(_BaseStrategy):
    """Learned categorical/distribution sampler (SPEC 9.1 step 5)."""

    name = "categorical_sampler"

    def can_generate(self, column: ColumnProfile) -> bool:
        # A unique column needs unbounded distinct values; a bounded
        # category pool can never satisfy that (SPEC 9.2/9.6).
        if column.unique is True:
            return False
        return bool(column.top_categories) and (
            column.distinct_count is not None and column.distinct_count <= 200
        )

    def plan(self, column: ColumnProfile, context: GenerationContext) -> StrategyPlan:
        # A falsy group (NULL, or a JSON false) has no displayable value and is skipped here:
        # nulls belong to the null-rate path, which reproduces the observed null rate for every
        # non-unique column. The sampler used to map the group to `None` as well, so a 20%-null
        # column got that 20% *plus* the remaining rows' category weight — ~35% nulls.
        weights: list[tuple[Any, float]] = []
        for c in column.top_categories:
            if c.display is None:
                continue
            weights.append((c.display, c.count))
        total = sum(w for _, w in weights) or 1
        normalized = [(v, w / total) for v, w in weights]
        return StrategyPlan(
            strategy=self.name,
            column=column.name,
            column_profile=column,
            params={"weights": normalized},
        )

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        weights = plan.params["weights"]
        if not weights:
            return None
        # rare categories already suppressed upstream (rare_category_min)
        choices = [w[0] for w in weights]
        probs = [w[1] for w in weights]
        return context.rng.choices(choices, weights=probs, k=1)[0]


class FormatEmail(_BaseStrategy):
    name = "format_email"

    def can_generate(self, column: ColumnProfile) -> bool:
        return column.logical_type == LogicalType.EMAIL

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        user = context.faker.user_name()
        # reserved synthetic domain, never real addresses (SPEC 9.3)
        return f"{user}@example.invalid"


class FormatUuid(_BaseStrategy):
    name = "format_uuid"

    def can_generate(self, column: ColumnProfile) -> bool:
        return column.logical_type == LogicalType.UUID

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        return str(uuid.UUID(int=context.rng.getrandbits(128), version=4))


class TemporalSampler(_BaseStrategy):
    name = "temporal_sampler"

    def can_generate(self, column: ColumnProfile) -> bool:
        return (
            column.logical_type
            in (LogicalType.DATE, LogicalType.TIMESTAMP, LogicalType.TIMESTAMP_TZ, LogicalType.TIME)
            and column.temporal is not None
            and column.temporal.minimum is not None
        )

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        col = plan.profile
        temporal = col.temporal
        if temporal is None or temporal.minimum is None:
            raise GenerationError(f"no temporal range for '{col.name}'")
        lo = temporal.minimum
        hi = temporal.maximum or lo
        span = (hi - lo).total_seconds()
        offset = context.rng.random() * max(span, 0)
        value = lo + timedelta(seconds=offset)
        if col.logical_type == LogicalType.DATE:
            return value.date().isoformat()
        if col.logical_type == LogicalType.TIME:
            return value.strftime("%H:%M:%S")
        if col.logical_type == LogicalType.TIMESTAMP_TZ:
            return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
        # preserve observed precision: seconds (no microseconds) if source had none
        if lo.microsecond == 0 and hi.microsecond == 0:
            return value.replace(microsecond=0).isoformat(sep=" ")
        return value.isoformat(sep=" ")


class NumericDistribution(_BaseStrategy):
    name = "numeric_distribution"

    def can_generate(self, column: ColumnProfile) -> bool:
        return (
            column.logical_type in (LogicalType.INTEGER, LogicalType.DECIMAL, LogicalType.FLOAT)
            and column.numeric is not None
            and column.numeric.minimum is not None
        )

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        col = plan.profile
        numeric = col.numeric
        if numeric is None or numeric.minimum is None:
            raise GenerationError(f"no numeric range for '{col.name}'")
        lo = Decimal(numeric.minimum)
        hi = Decimal(numeric.maximum or numeric.minimum)
        if col.logical_type == LogicalType.INTEGER:
            span = int(hi) - int(lo)
            return int(lo) + context.rng.randint(0, max(span, 0))
        raw = lo + (hi - lo) * Decimal(str(context.rng.random()))
        if col.logical_type == LogicalType.DECIMAL:
            scale = numeric.scale
            if scale is None:
                # infer from observed strings
                scale = max(
                    (
                        len(v.split(".")[1])
                        for v in (numeric.minimum or "", numeric.maximum or "")
                        if "." in v
                    ),
                    default=0,
                )
            # Keep the value a Decimal: converting through float rounds to ~15 significant
            # digits, which drops the observed scale and can even land outside the profiled
            # range (9007199254740993.11..13 generated 9007199254740994.0).
            return round(raw, scale)
        return float(raw)


class CurrencyAmount(_BaseStrategy):
    """Currency-like amounts (SPEC 7.6, 9.3).

    The marker is part of the value, so it is preserved: a column of ``$12.50``
    should not start emitting bare numbers. Placement and style come from the
    observed format pattern when there is one, otherwise the source's own style
    is unknown and a plain two-decimal amount is the honest guess.
    """

    name = "currency_amount"

    def can_generate(self, column: ColumnProfile) -> bool:
        return column.logical_type == LogicalType.CURRENCY

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        col = plan.profile
        style = _currency_style(col)
        amount = (
            _decimal_in_range(col, context.rng) if col.numeric else _decimal_default(context.rng)
        )
        rendered = f"{amount:,.2f}" if style["grouping"] else f"{amount:.2f}"
        return f"{style['prefix']}{rendered}{style['suffix']}"


def _currency_style(column: ColumnProfile) -> dict[str, Any]:
    """Marker and placement, read from the observed format pattern.

    Normalised patterns keep the marker and replace digit runs with ``9``s, so the
    pattern alone says whether the source wrote ``$12.50`` or ``12.50 USD``.
    """
    for pattern in column.format_patterns:
        text = pattern.regex
        marker = next((c for c in CURRENCY_SYMBOLS if c in text), None)
        if marker is None:
            found = re.search(r"\b([a-z]{3})\b", text)
            if found and found.group(1).upper() in CURRENCY_CODES:
                marker = found.group(1).upper()
        if marker:
            leading = not text.lstrip().startswith(("9", "+", "-"))
            return {
                "prefix": f"{marker} " if leading else "",
                "suffix": "" if leading else f" {marker}",
                "grouping": "," in text or " " in text.strip(),
            }
    return {"prefix": "", "suffix": "", "grouping": False}


def _decimal_in_range(column: ColumnProfile, rng: Any) -> Decimal:
    numeric = column.numeric
    try:
        lo = Decimal(str(numeric.minimum)) if numeric and numeric.minimum else Decimal("0.01")
        hi = Decimal(str(numeric.maximum)) if numeric and numeric.maximum else Decimal("9999.99")
    except (ArithmeticError, ValueError):
        lo, hi = Decimal("0.01"), Decimal("9999.99")
    if hi <= lo:
        return lo
    return (lo + (hi - lo) * Decimal(str(rng.random()))).quantize(Decimal("0.01"))


def _decimal_default(rng: Any) -> Decimal:
    return (Decimal("0.01") + Decimal("9999.98") * Decimal(str(rng.random()))).quantize(
        Decimal("0.01")
    )


class BooleanRate(_BaseStrategy):
    name = "boolean_rate"

    def can_generate(self, column: ColumnProfile) -> bool:
        return column.logical_type == LogicalType.BOOLEAN

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        col = plan.profile
        total = col.row_count_seen or 0
        false_rate = 0.5
        if col.falsy.false_count is not None and total:
            false_rate = col.falsy.false_count / total
        # false_rate here reflects observed False counts among seen rows
        return context.rng.random() >= false_rate


class FormatGenerator(_BaseStrategy):
    """Format-compatible synthetic identifiers (SPEC 9.3)."""

    name = "format_generator"

    def can_generate(self, column: ColumnProfile) -> bool:
        return column.logical_type in (
            LogicalType.IDENTIFIER,
            LogicalType.PHONE,
            LogicalType.URL,
            LogicalType.IP_ADDRESS,
            LogicalType.POSTAL_CODE,
            LogicalType.COUNTRY_CODE,
        )

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        col = plan.profile
        lt = col.logical_type
        if lt == LogicalType.PHONE:
            # fictional/test range shapes; values are synthetic, not guaranteed
            # unassigned (documented in report warnings)
            return f"+1-555-{context.rng.randint(000, 999):03d}-{context.rng.randint(0, 9999):04d}"
        if lt == LogicalType.URL:
            return f"https://{context.faker.domain_name()}/item/{context.rng.randint(1, 999999)}"
        if lt == LogicalType.IP_ADDRESS:
            return f"10.{context.rng.randint(0, 255)}.{context.rng.randint(0, 255)}.{context.rng.randint(1, 254)}"
        if lt == LogicalType.POSTAL_CODE:
            return f"{context.rng.randint(10000, 99999)}"
        if lt == LogicalType.COUNTRY_CODE:
            return context.faker.country_code()
        # identifier: preserve the *dominant* observed shape. Picking the longest gave every
        # row a rare outlier's length — a column observed 90% as `AB-1234` generated `AB-123456`
        # throughout. The profile carries each shape's coverage, so it decides; ties keep the
        # first (the list is ordered by frequency). The skeleton is lower-cased at profile time
        # (a pinned, documented choice), so the letters are reproduced in their normalized case.
        patterns = [p for p in col.format_patterns if p.regex]
        if patterns:
            shape = max(patterns, key=lambda p: p.coverage).regex
            return _fill_shape(shape, context)
        return f"ID{context.rng.randint(100000, 999999)}"


class StringSampler(_BaseStrategy):
    name = "string_sampler"

    def can_generate(self, column: ColumnProfile) -> bool:
        return column.logical_type in (
            LogicalType.STRING,
            LogicalType.CATEGORICAL_STRING,
        )

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        col = plan.profile
        length = 8
        if col.length is not None and col.length.minimum is not None:
            lo = col.length.minimum
            hi = col.length.maximum or lo
            length = context.rng.randint(lo, max(hi, lo))
        return context.faker.lexify("?" * length)


class RedactPlaceholder(_BaseStrategy):
    """Free text defaults to redaction (SPEC 9.3)."""

    name = "redact_placeholder"

    def can_generate(self, column: ColumnProfile) -> bool:
        return column.logical_type == LogicalType.FREE_TEXT

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        return "[synthetic free text]"


class JsonShape(_BaseStrategy):
    name = "json_shape"

    def can_generate(self, column: ColumnProfile) -> bool:
        return column.logical_type == LogicalType.JSON

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        # shape not learned in v1 without samples: emit an empty object
        return {}


class NameFaker(_BaseStrategy):
    name = "faker_name"

    def can_generate(self, column: ColumnProfile) -> bool:

        # semantic hint only from name heuristic (label == name)
        return any(f.label.value == "name" for f in column.sensitivity)

    def generate(self, plan: StrategyPlan, context: GenerationContext) -> Any:
        col = plan.profile
        name = col.name.lower()
        if "first" in name:
            return context.faker.first_name()
        if "last" in name or "surname" in name:
            return context.faker.last_name()
        return context.faker.name()


# ------------------------------------------------------------------- registry

#: ordered by SPEC 9.1 preference (lower index wins when multiple can_generate)
STRATEGY_ORDER: list[GenerationStrategy] = [
    NameFaker(),
    FormatEmail(),
    FormatUuid(),
    TemporalSampler(),
    BooleanRate(),
    NumericDistribution(),
    CurrencyAmount(),
    FormatGenerator(),
    CategoricalSampler(),
    StringSampler(),
    RedactPlaceholder(),
    JsonShape(),
]


def resolve_strategy(
    column: ColumnProfile,
    context: GenerationContext,
    overrides: dict[str, str] | None = None,
) -> StrategyPlan:
    """Pick a strategy; raise GenerationError when nothing supports the column.

    Explicit user overrides win (SPEC 9.1 step 1); everything else walks
    the ordered registry. Failure is loud — never silently wrong data.
    """
    if overrides and column.name in overrides:
        wanted = overrides[column.name]
        for strat in STRATEGY_ORDER:
            if strat.name == wanted:
                plan = strat.plan(column, context)
                plan.strategy = wanted
                return plan
        raise GenerationError(
            f"unknown strategy '{wanted}' for column '{column.name}'",
            detail={"column": column.name, "strategy": wanted},
        )

    fallback_allowed = context.plan.allow_fallbacks
    for strat in STRATEGY_ORDER:
        if strat.can_generate(column):
            plan = strat.plan(column, context)
            plan.strategy = strat.name
            return plan

    if fallback_allowed:
        # documented fallback: type-aware generic with explicit flag
        return StrategyPlan(
            strategy="fallback_constant",
            column=column.name,
            column_profile=column,
            params={"value": None},
            fallback=True,
        )
    raise GenerationError(
        f"no strategy can generate column '{column.name}' "
        f"(logical_type={column.logical_type.value}); "
        "define a strategy override or pass --allow-fallbacks",
        detail={"column": column.name, "logical_type": column.logical_type.value},
    )


def execute(plan: StrategyPlan, context: GenerationContext) -> Any:
    """Run a resolved strategy plan."""
    if plan.strategy == "fallback_constant":
        return plan.params.get("value")
    for strat in STRATEGY_ORDER:
        if strat.name == plan.strategy:
            return strat.generate(plan, context)
    raise GenerationError(f"unknown strategy '{plan.strategy}'")


def _fill_shape(shape: str, context: GenerationContext) -> str:
    """Replace digit runs in a normalized pattern with random digits."""
    return re.sub(
        r"9+",
        lambda m: "".join(str(context.rng.randint(0, 9)) for _ in range(len(m.group()))),
        shape,
    )
