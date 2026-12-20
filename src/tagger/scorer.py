"""Training and scoring for one tag (spec §5).

All inputs are float32 matrices whose rows are already L2-normalized CLIP
embeddings. Nothing here touches a database; the run orchestration in
runner.py feeds this module matrices and stores what it returns.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedKFold

CENTROID_MAX_POSITIVES = 20  # below this, "auto" uses centroid and CV is leave-one-out
MIN_POSITIVES = 3
TARGET_RECALL = 0.8
HARD_NEGATIVE_WEIGHT = 3.0
ROCCHIO_BETA = 0.5
LOGREG_ALPHA = 0.1  # = 1/C with C=10; unit-length CLIP vectors underfit at C=1


class NotEnoughPositives(ValueError):
    """Raised when a tag has fewer than MIN_POSITIVES examples."""


def l2_normalize(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float32)
    if x.ndim == 1:
        n = np.linalg.norm(x)
        return x / n if n > 0 else x
    norms = np.linalg.norm(x, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return x / norms


def choose_method(method: str, n_pos: int) -> str:
    if method in ("centroid", "logreg"):
        return method
    return "centroid" if n_pos < CENTROID_MAX_POSITIVES else "logreg"


@dataclass
class Model:
    method: str
    # centroid: query vector; logreg: coefficient vector
    weights: np.ndarray
    bias: float = 0.0

    def score(self, x: np.ndarray) -> np.ndarray:
        """Score rows of x. Centroid → cosine; logreg → probability."""
        if x.shape[0] == 0:
            return np.zeros(0, dtype=np.float32)
        z = x @ self.weights
        if self.method == "centroid":
            return z.astype(np.float32)
        return (1.0 / (1.0 + np.exp(-(z + self.bias)))).astype(np.float32)


@dataclass
class TrainResult:
    model: Model
    method: str
    threshold: float
    cv_recall: float
    positives: int
    negatives: int


def _fit_centroid(pos: np.ndarray, hard_neg: np.ndarray, beta: float) -> Model:
    p = l2_normalize(pos).mean(axis=0)
    n = l2_normalize(hard_neg).mean(axis=0) if len(hard_neg) else np.zeros_like(p)
    return Model("centroid", l2_normalize(p - beta * n))


def _fit_logreg(
    pos: np.ndarray, hard_neg: np.ndarray, soft_neg: np.ndarray, seed: int
) -> Model:
    neg = np.vstack([hard_neg, soft_neg]) if len(hard_neg) else soft_neg
    if len(neg) == 0:
        raise ValueError("logreg needs at least one negative example")
    x = np.vstack([pos, neg])
    y = np.r_[np.ones(len(pos)), np.zeros(len(neg))]
    w = np.r_[
        np.ones(len(pos)),
        np.full(len(hard_neg), HARD_NEGATIVE_WEIGHT),
        np.ones(len(soft_neg)),
    ]
    clf = LogisticRegression(
        class_weight="balanced", alpha=LOGREG_ALPHA, max_iter=2000, random_state=seed
    )
    clf.fit(x, y, sample_weight=w)
    return Model("logreg", clf.coef_[0].astype(np.float32), float(clf.intercept_[0]))


def fit(
    method: str,
    pos: np.ndarray,
    hard_neg: np.ndarray,
    soft_neg: np.ndarray,
    beta: float = ROCCHIO_BETA,
    seed: int = 0,
) -> Model:
    if method == "centroid":
        return _fit_centroid(pos, hard_neg, beta)
    return _fit_logreg(pos, hard_neg, soft_neg, seed)


def out_of_fold_positive_scores(
    method: str,
    pos: np.ndarray,
    hard_neg: np.ndarray,
    soft_neg: np.ndarray,
    beta: float = ROCCHIO_BETA,
    seed: int = 0,
) -> np.ndarray:
    """Score each positive with a model that never saw it.

    Leave-one-out below CENTROID_MAX_POSITIVES positives, 5-fold otherwise.
    Negatives are split across folds too so the held-out fold is fair.
    """
    k = len(pos)
    oof = np.empty(k, dtype=np.float32)
    if k < CENTROID_MAX_POSITIVES:
        for i in range(k):
            keep = np.arange(k) != i
            m = fit(method, pos[keep], hard_neg, soft_neg, beta, seed)
            oof[i] = m.score(pos[i : i + 1])[0]
        return oof

    # 5-fold over positives + negatives, tagged by group so weights survive.
    neg = [hard_neg, soft_neg]
    x = np.vstack([pos, *[n for n in neg if len(n)]])
    group = np.r_[
        np.zeros(k, dtype=int), np.ones(len(hard_neg), dtype=int), np.full(len(soft_neg), 2)
    ]
    y = (group == 0).astype(int)
    if (y == 0).sum() < 5:
        # Too few negatives to stratify; fall back to folding positives only.
        folds = np.array_split(np.random.default_rng(seed).permutation(k), 5)
        for f in folds:
            keep = np.setdiff1d(np.arange(k), f)
            m = fit(method, pos[keep], hard_neg, soft_neg, beta, seed)
            oof[f] = m.score(pos[f])
        return oof

    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=seed)
    for train_idx, test_idx in skf.split(x, y):
        g = group[train_idx]
        xt = x[train_idx]
        m = fit(method, xt[g == 0], xt[g == 1], xt[g == 2], beta, seed)
        test_pos = test_idx[group[test_idx] == 0]
        oof[test_pos] = m.score(x[test_pos])
    return oof


def threshold_for_recall(scores: np.ndarray, target: float = TARGET_RECALL) -> float:
    """Highest threshold that keeps at least `target` of the given scores."""
    s = np.sort(scores)[::-1]
    idx = max(0, int(np.ceil(target * len(s))) - 1)
    return float(s[idx])


def train(
    pos: np.ndarray,
    hard_neg: np.ndarray,
    soft_neg: np.ndarray,
    method: str = "auto",
    threshold: float | None = None,
    beta: float = ROCCHIO_BETA,
    seed: int = 0,
) -> TrainResult:
    """Pick method, estimate threshold from out-of-fold scores, fit on all data."""
    if len(pos) < MIN_POSITIVES:
        raise NotEnoughPositives(f"needs ≥{MIN_POSITIVES} positives, has {len(pos)}")
    used = choose_method(method, len(pos))
    oof = out_of_fold_positive_scores(used, pos, hard_neg, soft_neg, beta, seed)
    t = threshold if threshold is not None else threshold_for_recall(oof)
    # cv_recall is informative mainly for a user-set threshold; for auto it
    # lands near TARGET_RECALL by construction.
    cv_recall = float((oof >= t).mean())
    model = fit(used, pos, hard_neg, soft_neg, beta, seed)
    return TrainResult(model, used, float(t), cv_recall, len(pos), len(hard_neg) + len(soft_neg))
