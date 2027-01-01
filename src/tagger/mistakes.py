"""Mistakes: photos whose tag the rest of its category argues against."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from .categories import Category, SortError, examples, library, own_photos
from .chooser import train
from .immich_db import ImmichDB
from .sorting import TOP_N
from .state import UNDERWAY, PendingWrite, TagKeep
from .writes import Writer, log_writes, new_action


@dataclass
class Mistake:
    asset: str
    tag: str  # the one it has
    top: list[str]  # what it looks like instead, best first
    lead: float


def find(s: Session, db: ImmichDB, owner: str, cat: Category) -> list[Mistake]:
    """Own photos whose tag the category's other photos argue against: a model
    that never saw the photo would confidently have preselected another tag."""
    mine = own_photos(s, db, owner)
    lib = library(s, db, owner, {}, [cat])
    tagged = lib.tagged[cat.id]
    ex = examples(cat, tagged, lib.videos)
    single = {a: next(iter(t)) for a, t in tagged.items() if len(t) == 1 and a not in lib.videos}
    ids, mat = db.embeddings(single)
    row = {a: i for i, a in enumerate(ids)}
    names = {o: [a for a in v if a in row] for o, v in ex.items()}
    model = train({o: mat[[row[a] for a in v]] for o, v in names.items()})
    if model is None or len(model.tags) < 2:
        return []
    assets = [a for t in model.tags for a in names[t]]
    scores = [model.held_out]
    # Photos beyond the examples were never seen by the model anyway.
    seen = set(assets)
    rest = [a for a, t in single.items() if a in row and a not in seen and t in model.tags]
    if rest:
        scores.append(np.c_[mat[[row[a] for a in rest]], np.ones(len(rest))] @ model.weights)
    assets += rest
    z = np.vstack(scores)
    has = np.array([model.tags.index(single[a]) for a in assets])
    order = np.argsort(-z, axis=1, kind="stable")
    i = np.arange(len(assets))
    best = order[:, 0]
    sure = z[i, best] - z[i, order[:, 1]] >= model.margin
    typical = np.einsum("ij,ij->i", mat[[row[a] for a in assets]], model.centroids[best]) >= model.typical[best]

    settled = {(a, t) for a, t in s.execute(select(TagKeep.asset_id, TagKeep.immich_tag_id))}
    settled |= {(a, t) for a, t in s.execute(select(PendingWrite.asset_id, PendingWrite.immich_tag_id)
                                             .where(PendingWrite.status.in_(UNDERWAY)))}
    out = [Mistake(assets[k], single[assets[k]], [model.tags[j] for j in order[k] if j != has[k]][:TOP_N],
                   float(z[k, best[k]] - z[k, has[k]]))
           for k in np.flatnonzero((best != has) & sure & typical)
           if assets[k] in mine and (assets[k], single[assets[k]]) not in settled]
    return sorted(out, key=lambda m: (-m.lead, m.asset))


def settle(s: Session, writer: Writer, cat: Category, asset: str, tag: str, remove: bool, add: list[str]) -> dict:
    """Take the tag off, add others, both or neither. A tag that stays is right:
    remember that."""
    if any(t == tag or t not in cat.options for t in add):
        raise SortError(f"That tag can't be chosen in {cat.name}")
    action = new_action(s, "change" if remove or add else "keep")
    writes = writer.swap(s, {t: [asset] for t in add}, {tag: [asset]} if remove else {})
    log_writes(action, writes)
    writer.send(s, writes)
    bad = next((w for w in writes if w.status == "failed"), None)
    if not remove and not bad and not s.scalar(select(TagKeep.id).where(TagKeep.asset_id == asset, TagKeep.immich_tag_id == tag)):
        s.add(TagKeep(asset_id=asset, immich_tag_id=tag, action_id=action.id))
    return {"action_id": action.id, "queued": sum(w.status == "queued" for w in writes),
            "applied": sum(w.status in ("applied", "waiting") for w in writes), "error": bad.error_text if bad else None}
