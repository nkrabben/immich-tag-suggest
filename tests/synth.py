"""Synthetic CLIP-like embeddings with realistic confusability.

Real CLIP vectors share a large common direction (unrelated photos sit at
cosine ~0.4-0.5) and topics come in families (dog vs. cat vs. horse are
closer to each other than to receipts). A purely random generator makes
tag suggestion trivially easy, so this one has both.
"""

import numpy as np


def make_embeddings(
    n: int,
    n_topics: int,
    dim: int = 512,
    seed: int = 0,
    common: float = 1.0,
    family: float = 0.8,
    topic: float = 0.65,
    noise: float = 0.75,
    family_size: int = 4,
) -> tuple[np.ndarray, np.ndarray]:
    """Return (embeddings [n, dim] float32 normalized, topic label per row).

    Topics t and t+1 are siblings when they share t // family_size.
    """
    rng = np.random.default_rng(seed)

    def unit(*shape):
        v = rng.normal(size=(*shape, dim))
        return v / np.linalg.norm(v, axis=-1, keepdims=True)

    c = unit()
    fam = unit((n_topics + family_size - 1) // family_size)
    top = unit(n_topics)
    topics = rng.integers(0, n_topics, size=n)
    x = (
        common * c
        + family * fam[topics // family_size]
        + topic * top[topics]
        + noise * unit(n)
    )
    x /= np.linalg.norm(x, axis=1, keepdims=True)
    return x.astype(np.float32), topics
