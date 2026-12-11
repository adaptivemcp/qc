"""Fidelity validation (SPEC 9.5, 9.6).

Hard constraints (types, uniqueness, referential integrity, formats)
are distinct from soft distribution tolerances. Reports never include
raw source values.
"""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from typing import Any

from qc.domain.enums import LogicalType, Measurement
from qc.domain.models import ColumnProfile, FidelityMetric, ProfileArtifact

#: The tolerances this module actually applies. `docs/synthetic-data.md` publishes the same
#: table; there is no length-distance or referential-integrity metric here, so neither has a
#: tolerance (the entries were dead).
DEFAULT_TOLERANCES: dict[str, float] = {
    "null_rate": 0.05,
    "numeric_quantile": 0.10,
    "categorical_tvd": 0.15,
    "format_validity": 0.95,
    "uniqueness_rate": 0.01,
}


def _null_rate(rows: list[dict[str, Any]], column: str) -> float | None:
    if not rows:
        return None
    return sum(1 for r in rows if r.get(column) is None) / len(rows)


def _total_variation(p: dict[str, float], q: dict[str, float]) -> float:
    keys = set(p) | set(q)
    return 0.5 * sum(abs(p.get(k, 0.0) - q.get(k, 0.0)) for k in keys)


def validate_generation(
    rows: list[dict[str, Any]],
    artifact: ProfileArtifact,
    *,
    tolerances: dict[str, float] | None = None,
) -> list[FidelityMetric]:
    """Compare generated rows against a profile; returns metrics.

    Every metric records observed vs generated, its distance, the
    tolerance, pass/fail, and whether it is a hard constraint.
    """
    tol = {**DEFAULT_TOLERANCES, **(tolerances or {})}
    metrics: list[FidelityMetric] = []
    declared_pk = set(artifact.dataset_schema.primary_key)

    if not rows:
        metrics.append(
            FidelityMetric(
                name="row_count",
                observed=float(artifact.row_count or 0),
                generated=0.0,
                distance=abs(float(artifact.row_count or 0)),
                tolerance=0.0,
                passed=False,
                hard=True,
            )
        )
        return metrics

    for col in artifact.columns:
        # ---- hard: type validity -------------------------------------------
        bad = sum(1 for r in rows if not _type_ok(r.get(col.name), col))
        # Compare what the metric reports: a raw float rate can sit a hair above the
        # documented boundary (0.15 vs 0.15000000000000002), so a metric would print
        # distance == tolerance and still fail.
        type_rate = round(1.0 - bad / len(rows), 4)
        metrics.append(
            FidelityMetric(
                name=f"{col.name}:type_validity",
                logical_type=col.logical_type,
                observed=1.0,
                generated=type_rate,
                distance=round(1.0 - type_rate, 4),
                tolerance=tol["format_validity"],
                passed=type_rate >= tol["format_validity"],
                hard=True,
            )
        )

        # ---- soft: null rate -----------------------------------------------
        obs_total = col.row_count_seen or 0
        obs_null_rate = (col.falsy.null_count or 0) / obs_total if obs_total else None
        gen_null_rate = _null_rate(rows, col.name)
        if obs_null_rate is not None and gen_null_rate is not None:
            drift = round(abs(obs_null_rate - gen_null_rate), 4)
            metrics.append(
                FidelityMetric(
                    name=f"{col.name}:null_rate",
                    logical_type=col.logical_type,
                    observed=round(obs_null_rate, 4),
                    generated=round(gen_null_rate, 4),
                    distance=drift,
                    tolerance=tol["null_rate"],
                    passed=drift <= tol["null_rate"],
                    hard=False,
                )
            )

        # ---- hard: uniqueness for keys (SPEC 9.2 "approved") ---------------
        # Only key-like columns (declared PK, identifier/uuid type, id-ish
        # name) make uniqueness a hard constraint. Sample-uniqueness on
        # measures (qty, dates, ...) is evidence, not a requirement.
        if col.unique is True and col.unique_measurement == Measurement.EXACT:
            lowered = col.name.lower()
            keyish = (
                col.name in declared_pk
                or col.logical_type in (LogicalType.IDENTIFIER, LogicalType.UUID)
                or lowered in ("id", "uuid", "guid")
                or lowered.endswith("_id")
                or lowered.endswith("_uuid")
            )
            if keyish:
                values = [r.get(col.name) for r in rows if r.get(col.name) is not None]
                distinct = len(set(map(_key, values)))
                rate = round(distinct / len(values), 4) if values else 1.0
                metrics.append(
                    FidelityMetric(
                        name=f"{col.name}:uniqueness",
                        observed=1.0,
                        generated=rate,
                        distance=round(1.0 - rate, 4),
                        tolerance=tol["uniqueness_rate"],
                        passed=rate >= 1.0 - tol["uniqueness_rate"],
                        hard=True,
                    )
                )

        # ---- soft: numeric range -------------------------------------------
        if col.numeric and col.numeric.minimum is not None:
            obs_lo = _f(col.numeric.minimum)
            obs_hi = _f(col.numeric.maximum)
            nums = [
                fval
                for r in rows
                if isinstance(r.get(col.name), (int, float, Decimal))
                and not isinstance(r.get(col.name), bool)
                for fval in [_f(r.get(col.name))]
                if fval is not None
            ]
            if nums and obs_lo is not None and obs_hi is not None:
                below = sum(1 for v in nums if v < obs_lo)
                above = sum(1 for v in nums if v > obs_hi)
                out_rate = (below + above) / len(nums)
                metrics.append(
                    FidelityMetric(
                        name=f"{col.name}:range",
                        logical_type=col.logical_type,
                        observed=0.0,
                        generated=round(out_rate, 4),
                        distance=round(out_rate, 4),
                        tolerance=tol["numeric_quantile"],
                        passed=out_rate <= tol["numeric_quantile"],
                        hard=False,
                    )
                )

        # ---- soft: categorical TVD (rare categories grouped) ---------------
        # Numeric/temporal columns are covered by range checks; applying a
        # categorical distance to them would just measure sampling noise.
        _categorical_types = {
            LogicalType.STRING,
            LogicalType.CATEGORICAL_STRING,
            LogicalType.BOOLEAN,
            LogicalType.COUNTRY_CODE,
            LogicalType.POSTAL_CODE,
        }
        if (
            col.top_categories
            and col.distinct_count is not None
            and col.logical_type in _categorical_types
        ):
            obs_counts: Counter[str] = Counter()
            for c in col.top_categories:
                # A falsy group has no display by design (the value must not be revealed), and
                # its `value_key` is a digest no generated row can ever match. Comparing the
                # digest against `__null__` scored a *faithful* 12/8 null split as TVD 0.4, so
                # both sides compare falsy groups as one bucket — which is also all the
                # generator can express: it emits `None` for every falsy group.
                key = "__falsy__" if c.is_falsy_variant else (c.display or c.value_key)
                obs_counts[key] += c.count
            obs_total_cat = sum(obs_counts.values()) or 1
            obs_dist = {k: v / obs_total_cat for k, v in obs_counts.items()}
            gen_counts = Counter(_category_label(r.get(col.name)) for r in rows)
            gen_total = sum(gen_counts.values()) or 1
            gen_dist = {k: v / gen_total for k, v in gen_counts.items()}
            # Compare over the union of keys, each side scoring 0 for a category it does not
            # have. Folding both unmatched tails into one `__other__` bucket made two
            # *disjoint* distributions identical (each side is 100% "other"), so a generator
            # that invented its own categories reported a perfect match.
            keys = set(obs_dist) | set(gen_dist)
            observed_side = {key: obs_dist.get(key, 0.0) for key in keys}
            generated_side = {key: gen_dist.get(key, 0.0) for key in keys}
            tvd = round(_total_variation(observed_side, generated_side), 4)
            metrics.append(
                FidelityMetric(
                    name=f"{col.name}:categorical_tvd",
                    logical_type=col.logical_type,
                    observed=0.0,
                    generated=round(tvd, 4),
                    distance=tvd,
                    tolerance=tol["categorical_tvd"],
                    passed=tvd <= tol["categorical_tvd"],
                    hard=False,
                )
            )

    return metrics


def _type_ok(value: Any, col: ColumnProfile) -> bool:
    """Type-validity check honoring nulls and falsy variants."""
    if value is None:
        return (col.falsy.null_count or 0) > 0 or col.nullable_declared is not False
    lt = col.logical_type
    if lt == LogicalType.INTEGER:
        return isinstance(value, int) and not isinstance(value, bool)
    if lt == LogicalType.DECIMAL:
        # A decimal column is generated as `Decimal` (exact scale); JSON/CSV may also hand
        # back an int or float after a round trip.
        return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)
    if lt == LogicalType.FLOAT:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if lt == LogicalType.BOOLEAN:
        return isinstance(value, bool)
    if lt in (LogicalType.JSON,):
        return isinstance(value, (dict, list))
    return isinstance(value, str)


def _f(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _key(v: Any) -> str:
    return f"{type(v).__name__}:{v}"


def _category_label(v: Any) -> str:
    """The label a *generated* category is compared under.

    Falsy variants share one bucket, matching the observed side (see the TVD block) and what
    the generator produces: a falsy group samples as `None` regardless of whether the source
    held NULL, false, zero or the empty string. Anything else compares as its text, truncated
    the same way the profile truncates a display value.
    """
    if v is None or isinstance(v, bool) or v == 0 or v == "":
        return "__falsy__"
    return str(v)[:64]
