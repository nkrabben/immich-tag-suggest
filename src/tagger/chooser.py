"""Choosing between a category's tags: which one does a photo look like most?

Unlike scorer.py, which asks "does this photo fit this tag?", this compares the
tags with each other."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .scorer import MIN_POSITIVES, l2_normalize

PRECISION = 0.85  # preselect only where held-out examples were right this often
ALPHAS = (0.01, 0.1, 1.0)
TYPICAL_PCT = 10  # a photo less typical than this share of a tag's own photos isn't preselected


@dataclass
class Chooser:
    """Ridge classifier: linear like the learned boundary, but with an exact
    leave-one-out score for free, so 3 examples and 500 both work."""

    tags: list[str]  # class order
    weights: np.ndarray  # [dim + 1, classes]
    centroids: np.ndarray  # [classes, dim]
    margin: float  # least lead over the runner-up to preselect; inf = never
    typical: np.ndarray  # per class: least similarity to its centroid
    held_out: np.ndarray  # [examples, classes]: scores of each by a model that never saw it

    def rank(self, x: np.ndarray) -> list[tuple[list[str], str | None]]:
        """Per row: (tags best first, the preselected tag or None)."""
        if not len(x):
            return []
        z = np.c_[x, np.ones(len(x))] @ self.weights
        sim = x @ self.centroids.T
        out = []
        for i, order in enumerate(np.argsort(-z, axis=1, kind="stable")):
            best = order[0]
            sure = (len(order) > 1 and z[i, best] - z[i, order[1]] >= self.margin
                    and sim[i, best] >= self.typical[best])
            out.append(([self.tags[k] for k in order], self.tags[best] if sure else None))
        return out


def train(examples: dict[str, np.ndarray]) -> Chooser | None:
    """examples: tag -> normalized embeddings. Tags with too few are left out."""
    tags = [t for t, v in examples.items() if len(v) >= MIN_POSITIVES]
    if not tags:
        return None
    x = np.vstack([examples[t] for t in tags]).astype(np.float64)
    y = np.repeat(np.arange(len(tags)), [len(examples[t]) for t in tags])
    n = np.bincount(y)
    sums = np.stack([x[y == k].sum(axis=0) for k in range(len(tags))])
    own = l2_normalize(sums[y] - x)  # centroid of the tag's *other* photos
    own_sim = np.einsum("ij,ij->i", x, own)
    typical = np.array([np.percentile(own_sim[y == k], TYPICAL_PCT) for k in range(len(tags))])

    xb = np.c_[x, np.ones(len(x))]
    onehot = np.eye(len(tags))[y]
    w = 1.0 / n[y]  # every tag counts the same, however many photos it has
    # One eigendecomposition serves every alpha.
    xw = xb * w[:, None]
    lam, vec = np.linalg.eigh(xw.T @ xb)
    z, target = xb @ vec, vec.T @ (xw.T @ onehot)
    z2 = z**2
    best = None
    for alpha in ALPHAS:
        shrink = 1 / (np.maximum(lam, 0) + alpha)
        rotated = shrink[:, None] * target
        coef = vec @ rotated
        h = (w * (z2 @ shrink))[:, None]
        loo = (z @ rotated - h * onehot) / np.maximum(1 - h, 1e-9)  # score without that photo
        acc = float(np.average(loo.argmax(axis=1) == y, weights=w))
        if best is None or acc > best[0]:
            best = (acc, coef, loo)
    assert best is not None
    _, coef, loo = best
    return Chooser(tags, coef, l2_normalize(sums), _margin(loo, y), typical, loo)


def _margin(loo: np.ndarray, y: np.ndarray) -> float:
    """The smallest lead at which held-out examples were right PRECISION of the time."""
    if loo.shape[1] < 2:
        return float("inf")  # one tag: nothing to compare it with
    top = np.sort(loo, axis=1)
    lead = top[:, -1] - top[:, -2]
    order = np.argsort(-lead, kind="stable")
    right = (loo.argmax(axis=1) == y)[order]
    ok = np.flatnonzero(np.cumsum(right) / np.arange(1, len(y) + 1) >= PRECISION)
    return float(lead[order][ok[-1]]) if len(ok) else float("inf")
