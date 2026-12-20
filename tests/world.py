"""The shared synthetic library: two users plus a deleted one, tags with
hierarchy and a /suggested child, and every visibility state."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from tests.pg import Library
from tests.synth import make_embeddings

DOG, CAT, UNRELATED_A, UNRELATED_B = 0, 1, 7, 12  # topics; 0 and 1 are siblings


@dataclass
class World:
    lib: Library
    a: str  # tag owner
    b: str  # second user
    c: str  # deleted user
    tags: dict[str, str] = field(default_factory=dict)  # name -> id (A's) ; "B:Dog" for B's
    groups: dict[str, list[str]] = field(default_factory=dict)  # named asset groups


def build_world(dim: int = 512, n: int = 4800, seed: int = 1) -> World:
    lib = Library(dim, seed=seed)
    vecs, topics = make_embeddings(n, 24, dim=dim, seed=seed)
    rng = np.random.default_rng(seed)
    w = World(lib, lib.user("Alice"), lib.user("Bob"), lib.user("Carol", deleted=True))
    g: dict[str, list[str]] = {k: [] for k in (
        "a_dog_timeline", "a_dog_hidden", "a_dog_trashed", "a_dog_archive", "a_dog_locked",
        "b_dog_timeline", "b_dog_hidden", "b_dog_trashed", "c_dog",
        "a_unrel", "a_cat", "b_unrel", "no_embedding")}
    for i in range(n):
        owner = rng.choice([w.a, w.b, w.c], p=[0.6, 0.3, 0.1])
        t = topics[i]
        if t == DOG and owner == w.a:
            # Cycle the special states first so each gets a few examples.
            k = len(g["a_dog_hidden"]) + len(g["a_dog_trashed"]) + len(g["a_dog_archive"]) + len(g["a_dog_locked"])
            state_ = ["hidden", "trashed", "archive", "locked"][k % 4] if k < 16 else "timeline"
            aid = lib.asset(owner, vecs[i], visibility="timeline" if state_ == "trashed" else state_,
                            trashed=state_ == "trashed")
            g[f"a_dog_{state_}"].append(aid)
        elif t == DOG and owner == w.b:
            k = len(g["b_dog_hidden"]) + len(g["b_dog_trashed"])
            state_ = ["hidden", "trashed"][k % 2] if k < 4 else "timeline"
            aid = lib.asset(owner, vecs[i], visibility="timeline" if state_ == "trashed" else state_,
                            trashed=state_ == "trashed")
            g[f"b_dog_{state_}"].append(aid)
        elif t == DOG:
            g["c_dog"].append(lib.asset(owner, vecs[i]))
        else:
            # Background: some archive/locked/hidden/trashed noise everywhere.
            r = rng.random()
            vis = "archive" if r < 0.05 else "locked" if r < 0.08 else "hidden" if r < 0.12 else "timeline"
            aid = lib.asset(owner, vecs[i], visibility=vis, trashed=0.12 <= r < 0.16)
            if vis == "timeline" and not (0.12 <= r < 0.16):
                if owner == w.a and t == UNRELATED_A:
                    g["a_unrel"].append(aid)
                elif owner == w.a and t == CAT:
                    g["a_cat"].append(aid)
                elif owner == w.b and t == UNRELATED_B:
                    g["b_unrel"].append(aid)
    for _ in range(3):
        g["no_embedding"].append(lib.asset(w.a, None))

    # Alice's tags. 80% of her timeline dogs are tagged; 20% held out.
    dogs = g["a_dog_timeline"]
    cut = int(len(dogs) * 0.8)
    g["dog_tagged"], g["dog_heldout"] = dogs[:cut], dogs[cut:]
    w.tags["Dog"] = lib.tag(w.a, "Dog")
    lib.tag_with(w.tags["Dog"], g["dog_tagged"] + g["a_dog_hidden"] + g["a_dog_trashed"])
    # A /suggested child holding unrelated photos: must never be a positive.
    w.tags["Dog/suggested"] = lib.tag(w.a, "Dog/suggested", parent=w.tags["Dog"])
    lib.tag_with(w.tags["Dog/suggested"], g["a_unrel"][:15])
    w.tags["Animals"] = lib.tag(w.a, "Animals")
    w.tags["Animals/Cat"] = lib.tag(w.a, "Animals/Cat", parent=w.tags["Animals"])
    lib.tag_with(w.tags["Animals/Cat"], g["a_cat"][:15])
    # Bob's own "Dog" tag on unrelated photos: must never be read.
    w.tags["B:Dog"] = lib.tag(w.b, "Dog")
    lib.tag_with(w.tags["B:Dog"], g["b_unrel"][:30])
    w.tags["B:Birds"] = lib.tag(w.b, "Birds")
    lib.tag_with(w.tags["B:Birds"], g["b_unrel"][30:40])
    w.groups = g
    return w
