"""When two photos count as the same shot. Sort and Copy tags both group by this,
each in its own way: Sort only joins neighbours that need the same answers
(sorting.group), Copy tags looks past photos in between (copying.similar)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta

import numpy as np

# Cosine similarity: a burst is typically above 0.95, the same place from another
# angle around 0.85.
SIMILARITY = 0.92
GAP = timedelta(minutes=10)
MAX = 50


def similarity(vec: Mapping[str, np.ndarray], asset: str, group: Sequence[str]) -> float | None:
    """How much a photo looks like a group, or None if it doesn't belong there.
    Compared with the group's first photo, so a slow pan can't chain into one huge group."""
    if len(group) >= MAX or asset not in vec or group[0] not in vec:
        return None
    sim = float(vec[asset] @ vec[group[0]])
    return sim if sim >= SIMILARITY else None
