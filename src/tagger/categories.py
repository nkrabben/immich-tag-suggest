"""Sort: recommend one tag per category for photos carrying a chosen tag.

A category is a parent tag; its options are its direct children that have no
children themselves (those are categories of their own). Unlike a run,
which asks "does this photo fit this tag?", this compares a category's options
against each other. Nothing here writes to Immich except save(), through Writer.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from .immich_db import ImmichDB, ImmichTag
from .scorer import MIN_POSITIVES, l2_normalize
from .state import ActionLog, PendingWrite, SortAnswer, get_setting, utcnow
from .writes import Writer

MAX_EXAMPLES = 300  # per tag; keeps loading and training quick
PRECISION = 0.85  # preselect only where held-out examples were right this often
ALPHAS = (0.01, 0.1, 1.0)
TYPICAL_PCT = 10  # a photo less typical than this share of a tag's own photos isn't preselected
TOP_N = 4


class SortError(RuntimeError):
    """A setup or request problem the user can fix; the message says how."""


# ---- choosing between a category's tags ---------------------------------------


@dataclass
class Chooser:
    """Ridge classifier: linear like the learned boundary, but with an exact
    leave-one-out score for free, so 3 examples and 500 both work."""

    tags: list[str]  # class order
    weights: np.ndarray  # [dim + 1, classes]
    centroids: np.ndarray  # [classes, dim]
    margin: float  # least lead over the runner-up to preselect; inf = never
    typical: np.ndarray  # per class: least similarity to its centroid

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
    return Chooser(tags, coef, l2_normalize(sums), _margin(loo, y), typical)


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


# ---- setup --------------------------------------------------------------------


@dataclass
class Category:
    id: str
    name: str
    options: dict[str, ImmichTag] = field(default_factory=dict)


def _below(tags: dict[str, ImmichTag], root: str) -> set[str]:
    """Ids of every tag under root, at any depth."""
    kids: dict[str | None, list[str]] = {}
    for t in tags.values():
        kids.setdefault(t.parent_id, []).append(t.id)
    out: set[str] = set()
    todo = [root]
    while todo:
        for k in kids.get(todo.pop(), []):
            if k not in out:
                out.add(k)
                todo.append(k)
    return out


def options(tags: dict[str, ImmichTag]) -> dict[str, list[ImmichTag]]:
    """parent id -> its direct children that aren't parents themselves."""
    parents = {t.parent_id for t in tags.values()}
    out: dict[str, list[ImmichTag]] = {}
    for t in tags.values():
        if t.parent_id in tags and t.id not in parents:
            out.setdefault(t.parent_id, []).append(t)
    return out


def check_setup(tags: dict[str, ImmichTag], tag_id: str, category_ids: list[str]) -> None:
    for i in (tag_id, *category_ids):
        if i not in tags:
            raise SortError("One of these tags no longer exists in Immich")
    source = _below(tags, tag_id) | {tag_id}
    opts = options(tags)
    for c in category_ids:
        name = tags[c].value
        if c in source:
            raise SortError(f"{name} can't be a category: it is the tag to sort, or inside it")
        if not any(o.id not in source for o in opts.get(c, [])):
            raise SortError(f"{name} has no tags directly under it to choose from")


def setup(s: Session, db: ImmichDB, owner: str) -> tuple[ImmichTag, list[Category]] | None:
    """The live setup, or None when not configured. Tags are read fresh, so
    renames, new and deleted tags show at once."""
    conf = get_setting(s, "sort") or {}
    if not conf.get("tag_id") or not conf.get("category_ids"):
        return None
    tags = {t.id: t for t in db.owner_tags(owner)}
    if conf["tag_id"] not in tags:
        raise SortError("The tag to sort no longer exists in Immich. Choose another in Settings → Sorting.")
    source = _below(tags, conf["tag_id"]) | {conf["tag_id"]}
    opts = options(tags)
    cats = []
    for c in conf["category_ids"]:
        found = {o.id: o for o in opts.get(c, []) if o.id not in source}
        if found:  # a category that lost all its tags has nothing to ask
            cats.append(Category(c, tags[c].value, found))
    if not cats:
        raise SortError("None of the categories has tags to choose from. Check Settings → Sorting.")
    return tags[conf["tag_id"]], cats


# ---- the photos ---------------------------------------------------------------


@dataclass
class Library:
    photos: list[tuple[str, str]]  # (asset id, created) still to sort, newest first
    total: int  # photos with the tag, sorted ones included
    tagged: dict[str, dict[str, set[str]]]  # category -> asset -> option ids it has
    none: dict[str, set[str]]  # category -> assets answered "none fits"

    def answered(self, cat: str, asset: str) -> bool:
        return bool(self.tagged[cat].get(asset)) or asset in self.none[cat]


def library(s: Session, db: ImmichDB, owner: str, source: ImmichTag, cats: list[Category]) -> Library:
    """Immich says which tags a photo has. The app's own answers add only what
    Immich can't know: "none fits", and choices still queued by dry run. A tag
    you later remove in Immich, or a write that failed, is therefore asked again."""
    tagged: dict[str, dict[str, set[str]]] = {c.id: {} for c in cats}
    none: dict[str, set[str]] = {c.id: set() for c in cats}
    cat_of = {o: c.id for c in cats for o in c.options}
    for tag, asset in db.tag_links(owner, list(cat_of)):
        tagged[cat_of[tag]].setdefault(asset, set()).add(tag)
    rows = s.execute(select(SortAnswer, PendingWrite.status)
                     .outerjoin(PendingWrite, PendingWrite.id == SortAnswer.write_id)
                     .where(SortAnswer.category_id.in_(list(tagged)))).all()
    for a, status in rows:
        if a.immich_tag_id is None:
            none[a.category_id].add(a.asset_id)
        elif status == "queued" and cat_of.get(a.immich_tag_id) == a.category_id:
            tagged[a.category_id].setdefault(a.asset_id, set()).add(a.immich_tag_id)

    # Own photos only: tags can't be written to anyone else's.
    mine = db.created_at(owner, db.tag_asset_ids(owner, source.id, include_descendants=True))
    lib = Library([], len(mine), tagged, none)
    lib.photos = sorted(((a, t) for a, t in mine.items() if not all(lib.answered(c.id, a) for c in cats)),
                        key=lambda p: (p[1], p[0]), reverse=True)
    return lib


def _examples(cat: Category, tagged: dict[str, set[str]]) -> dict[str, list[str]]:
    """option -> photos showing it. A photo with several of the category's tags
    says nothing about which one to choose, so it's left out."""
    out: dict[str, list[str]] = {o: [] for o in cat.options}
    for asset in sorted(tagged):
        if len(tagged[asset]) == 1:
            out[next(iter(tagged[asset]))].append(asset)
    rng = np.random.default_rng(0)
    return {o: v if len(v) <= MAX_EXAMPLES else [v[i] for i in rng.choice(len(v), MAX_EXAMPLES, replace=False)]
            for o, v in out.items()}


def recommend(db: ImmichDB, cats: list[Category], lib: Library, assets: list[str]) -> dict[str, dict[str, dict]]:
    """category -> asset -> {"pick": tag or None, "top": tags best first}."""
    ex = {c.id: _examples(c, lib.tagged[c.id]) for c in cats}
    want = set(assets).union(*(v for e in ex.values() for v in e.values()))
    ids, mat = db.embeddings(want)
    row = {a: i for i, a in enumerate(ids)}
    known = [a for a in assets if a in row]  # the rest: smart search hasn't seen them yet
    out: dict[str, dict[str, dict]] = {}
    for c in cats:
        model = train({o: mat[[row[a] for a in v if a in row]] for o, v in ex[c.id].items()})
        ranked = model.rank(mat[[row[a] for a in known]]) if model and known else []
        out[c.id] = {a: {"pick": pick, "top": top[:TOP_N]} for a, (top, pick) in zip(known, ranked)}
    return out


# ---- answers ------------------------------------------------------------------


def save(s: Session, writer: Writer, cats: list[Category], lib: Library, asset: str,
         choices: dict[str, str | None]) -> dict:
    """Record one photo's answers and add the chosen tags. Never removes a tag."""
    if asset not in {a for a, _ in lib.photos}:
        raise SortError("This photo is already sorted, or no longer has the tag")
    todo = [c for c in cats if not lib.answered(c.id, asset)]
    for c in todo:
        if c.id not in choices:
            raise SortError(f"Choose a tag for {c.name}, or None")
        if choices[c.id] is not None and choices[c.id] not in c.options:
            raise SortError(f"That tag is no longer under {c.name}")
    action = ActionLog(suggestion_ids=[], decision="sort", writes_performed=[])
    s.add(action)
    s.flush()
    writes: list[PendingWrite] = []
    for c in todo:
        tag = choices[c.id]
        w = writer.request(s, "tag_add", tag, [asset])[0] if tag else None
        if w:
            writes.append(w)
        a = s.scalar(select(SortAnswer).where(SortAnswer.asset_id == asset, SortAnswer.category_id == c.id))
        if a is None:
            a = SortAnswer(asset_id=asset, category_id=c.id)
            s.add(a)
        a.immich_tag_id, a.write_id, a.action_id, a.created_at = tag, w.id if w else None, action.id, utcnow()
    action.writes_performed = [{"pending_write_id": w.id, "kind": w.kind, "immich_tag_id": w.immich_tag_id,
                                "asset_id": w.asset_id} for w in writes]
    return {"action_id": action.id, "queued": sum(w.status == "queued" for w in writes),
            "applied": sum(w.status == "applied" for w in writes),
            "failed": [{"tag_id": w.immich_tag_id, "error": w.error_text} for w in writes if w.status == "failed"]}
