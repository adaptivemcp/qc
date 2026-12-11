"""One percentile definition for the connectors that compute it themselves.

`length_stats` reports p50/p90 as **nearest-rank** percentiles: the value at rank
`ceil(n * p)` of the sorted sample (1-based), i.e. index `ceil(n * p) - 1`.

The definition existed only in SQLite's connector, which documents it because SQLite has no
`percentile_cont`. The fixture and sheet connectors computed `len // 2` and
`int(0.9 * n) - 1` instead, which return the *upper* middle for even counts and, for a
two-row sample, index 0 — the minimum reported as the 90th percentile. MySQL's
`ORDER BY … LIMIT 1 OFFSET` path had the same two off-by-one offsets.

PostgreSQL keeps `percentile_cont` and interpolates; that is the documented exception, not an
inconsistency to fix here.
"""

from __future__ import annotations

import math
from collections.abc import Sequence


def nearest_rank_index(count: int, p: float) -> int:
    """0-based index of the nearest-rank percentile of `count` sorted values."""
    if count <= 0:
        raise ValueError("a percentile needs at least one value")
    if not 0 < p <= 1:
        raise ValueError(f"a percentile must be in (0, 1], got {p}")
    return min(max(math.ceil(p * count) - 1, 0), count - 1)


def nearest_rank(values: Sequence[int], p: float) -> int:
    """Nearest-rank percentile of an already-sorted sequence."""
    return values[nearest_rank_index(len(values), p)]
