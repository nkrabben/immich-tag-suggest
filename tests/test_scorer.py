import numpy as np
import pytest

from tagger import scorer
from tests.synth import make_embeddings


def _split(x, topics, topic, n_tagged, seed=0):
    rng = np.random.default_rng(seed)
    members = np.flatnonzero(topics == topic)
    tagged = rng.choice(members, size=min(n_tagged, len(members)), replace=False)
    return tagged


@pytest.mark.parametrize("n_tagged", [8, 50])
def test_recall_at_200_holdout(n_tagged):
    """Spec Phase 1: hold out 20% of tagged photos, ≥70% land in the top 200."""
    x, topics = make_embeddings(20_000, n_topics=120, seed=1)
    tagged = _split(x, topics, topic=7, n_tagged=n_tagged)
    rng = np.random.default_rng(2)
    rng.shuffle(tagged)
    n_hold = max(2, len(tagged) // 5)
    held, train_ids = tagged[:n_hold], tagged[n_hold:]

    untagged = np.setdiff1d(np.arange(len(x)), train_ids)
    soft_idx = rng.choice(untagged, size=min(5 * len(train_ids), 5000), replace=False)
    res = scorer.train(x[train_ids], np.empty((0, x.shape[1]), np.float32), x[soft_idx])

    scores = res.model.score(x[untagged])
    top200 = untagged[np.argsort(-scores)[:200]]
    recall = np.isin(held, top200).mean()
    assert recall >= 0.7, f"recall@200={recall:.2f} method={res.method}"


def test_auto_method_switches_at_20():
    x, topics = make_embeddings(2000, 20, seed=3)
    soft = x[:300]
    pos = x[topics == 1]
    assert scorer.train(pos[:10], soft[:0], soft).method == "centroid"
    assert scorer.train(pos[:25], soft[:0], soft).method == "logreg"


def test_auto_threshold_recalls_about_80pct():
    x, topics = make_embeddings(3000, 20, seed=4)
    pos = x[topics == 2][:40]
    res = scorer.train(pos, x[:0], x[topics != 2][:200])
    assert 0.78 <= res.cv_recall <= 0.85


def test_user_threshold_is_used():
    x, topics = make_embeddings(1000, 10, seed=5)
    res = scorer.train(x[topics == 0][:10], x[:0], x[:50], threshold=0.42)
    assert res.threshold == pytest.approx(0.42)


def test_rocchio_hard_negatives_push_away():
    x, topics = make_embeddings(2000, 10, seed=6)
    pos = x[topics == 0][:10]
    neg = x[topics == 1][:10]
    plain = scorer.train(pos, x[:0], x[:0], method="centroid")
    rocchio = scorer.train(pos, neg, x[:0], method="centroid")
    probe = x[topics == 1][10:60]
    assert rocchio.model.score(probe).mean() < plain.model.score(probe).mean()


def test_needs_three_positives():
    x, _ = make_embeddings(10, 2)
    with pytest.raises(scorer.NotEnoughPositives):
        scorer.train(x[:2], x[:0], x[2:])
