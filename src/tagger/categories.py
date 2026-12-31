"""Sort: recommend a tag per category for photos carrying a chosen tag.

A category is a parent tag; its options are its direct children that have no
children themselves (those are categories of their own). Unlike a run,
which asks "does this photo fit this tag?", this compares a category's options
against each other. Nothing here writes to Immich except save(), through Writer.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from .immich_db import ImmichDB, ImmichTag
from .runner import Runner
from .scorer import MIN_POSITIVES, l2_normalize
from .state import UNSENT, ActionLog, PendingWrite, SortAnswer, TagKeep, WriteCheck, get_setting, utcnow
from .writes import Writer, new_tag, split_new_tag

MAX_EXAMPLES = 300  # per tag; keeps loading and training quick
PRECISION = 0.85  # preselect only where held-out examples were right this often
ALPHAS = (0.01, 0.1, 1.0)
TYPICAL_PCT = 10  # a photo less typical than this share of a tag's own photos isn't preselected
TOP_N = 4
# Shots taken within this many minutes of each other that look this alike are
# sorted as one. Cosine similarity: a burst is typically above 0.95, the same
# place from another angle around 0.85.
GROUP_MINUTES = 10
GROUP_SIMILARITY = 0.92
GROUP_MAX = 50
PICK_MAX = 200  # photos the user picks in the grid to tag at once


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


# ---- setup --------------------------------------------------------------------


@dataclass
class Category:
    id: str
    name: str
    options: dict[str, ImmichTag] = field(default_factory=dict)
    deeper: set[str] = field(default_factory=set)  # tags further inside that answer it too (coverage and gaps)
    multi: bool = False  # several of its tags may be chosen for one photo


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
            cats.append(Category(c, tags[c].value, found, multi=c in conf.get("multi_ids", [])))
    _add_queued_tags(s, cats)
    if not cats:
        raise SortError("None of the categories has tags to choose from. Check Settings → Sorting.")
    return tags[conf["tag_id"]], cats


def _add_queued_tags(s: Session, cats: list[Category]) -> None:
    """New tags still waiting in the dry-run queue can be chosen for more photos."""
    by_id = {c.id: c for c in cats}
    q = select(PendingWrite.immich_tag_id).where(PendingWrite.status == "queued", PendingWrite.kind == "tag_add").distinct()
    for tag in s.scalars(q):
        new = split_new_tag(tag)
        if new and new[0] in by_id:
            c = by_id[new[0]]
            c.options[tag] = ImmichTag(tag, f"{c.name}/{new[1]}", c.id, 0)


def new_option(tags: dict[str, ImmichTag], cat: Category, name: str) -> str:
    """Check a name typed for a new tag. Returns an existing option's id if it's
    the same name, else the placeholder id for the new tag."""
    name = " ".join(name.split())
    if not name or len(name) > 100 or "/" in name:
        raise SortError("A tag name needs 1 to 100 characters, without a slash")
    if name.lower() == "suggested":
        raise SortError("“suggested” is used by this app for its own tags")
    for o in cat.options.values():
        if o.value.removeprefix(cat.name + "/").lower() == name.lower():
            return o.id
    if any(t.parent_id == cat.id and t.value.removeprefix(cat.name + "/").lower() == name.lower() for t in tags.values()):
        raise SortError(f"{cat.name}/{name} already exists, but has tags of its own, so it can't be chosen here")
    return new_tag(cat.id, name)


# ---- the photos ---------------------------------------------------------------


@dataclass
class Library:
    photos: list[tuple[str, str]]  # (asset id, taken) still to sort, newest first
    total: int  # sorted ones included
    tagged: dict[str, dict[str, set[str]]]  # category -> asset -> option ids it has
    none: dict[str, set[str]]  # category -> assets answered "none fits"
    deeper: dict[str, set[str]]  # category -> assets with one of its deeper tags
    videos: set[str]  # everyone's. Never examples, and nothing is preselected for them

    def answered(self, cat: str, asset: str) -> bool:
        return bool(self.tagged[cat].get(asset)) or asset in self.none[cat] or asset in self.deeper[cat]


def links(s: Session, db: ImmichDB, owner: str, tags: Iterable[str]) -> set[tuple[str, str]]:
    """(tag, asset) as it will be once everything decided so far has been sent."""
    # Queued new tags have no Immich id to look up yet.
    want = set(tags)
    out = set(db.tag_links(owner, [t for t in want if not split_new_tag(t)]))
    # Sent, but not yet known to have lasted: if Immich just lost one, it is sent again (settle.py).
    for kind, tag, asset in s.execute(select(WriteCheck.kind, WriteCheck.immich_tag_id, WriteCheck.asset_id)):
        if tag in want:
            (out.add if kind == "tag_add" else out.discard)((tag, asset))
    # In queue order: a tag can be added, taken off and added again before anything is sent.
    for kind, tag, asset in s.execute(select(PendingWrite.kind, PendingWrite.immich_tag_id, PendingWrite.asset_id).where(
            PendingWrite.status.in_(UNSENT)).order_by(PendingWrite.id)):
        if tag in want:
            (out.add if kind == "tag_add" else out.discard)((tag, asset))
    return out


def library(s: Session, db: ImmichDB, owner: str, photos: dict[str, str], cats: list[Category]) -> Library:
    """photos: asset -> taken.

    Immich says which tags a photo has. The app's own answers add only what
    Immich can't know: "none fits". Tags still queued by dry run count as well.
    A tag you later remove in Immich, or a write that failed, is therefore asked again."""
    tagged: dict[str, dict[str, set[str]]] = {c.id: {} for c in cats}
    none: dict[str, set[str]] = {c.id: set() for c in cats}
    deeper: dict[str, set[str]] = {c.id: set() for c in cats}
    cat_of = {o: c.id for c in cats for o in c.options}
    above: dict[str, list[str]] = {}
    for c in cats:
        for t in c.deeper:
            above.setdefault(t, []).append(c.id)

    def has(tag: str, asset: str) -> None:
        if tag in cat_of:
            tagged[cat_of[tag]].setdefault(asset, set()).add(tag)
        for c in above.get(tag, ()):
            deeper[c].add(asset)

    for tag, asset in links(s, db, owner, cat_of.keys() | above.keys()):
        has(tag, asset)
    for cat, asset in s.execute(select(SortAnswer.category_id, SortAnswer.asset_id).where(
            SortAnswer.category_id.in_(list(tagged)), SortAnswer.immich_tag_id.is_(None))):
        none[cat].add(asset)

    lib = Library([], len(photos), tagged, none, deeper, db.videos())
    lib.photos = sorted(((a, t) for a, t in photos.items() if not all(lib.answered(c.id, a) for c in cats)),
                        key=lambda p: (p[1], p[0]), reverse=True)
    return lib


@dataclass
class Scope:
    """What Sort goes through: the configured tag, or one category's gaps."""

    title: str
    cats: list[Category]
    photos: dict[str, str]  # asset -> taken. Own only: tags can't be written to anyone else's.
    tags: dict[str, ImmichTag]
    untag: str | None = None  # the tag to remove from photos that are done


def scope(s: Session, db: ImmichDB, owner: str, category: str | None = None, year: str | None = None) -> Scope | None:
    """None = sorting isn't set up. With category: own photos (of that year) and
    that category alone, whatever the setup says."""
    tags = {t.id: t for t in db.owner_tags(owner)}
    if category is None:
        found = setup(s, db, owner)
        if found is None:
            return None
        source, cats = found
        photos = db.taken_at(owner, db.tag_asset_ids(owner, source.id, include_descendants=True))
        for a in _skipped(s, db, owner, tags, source.id):
            photos.pop(a, None)
        return Scope(source.value, cats, photos, tags,
                     source.id if (get_setting(s, "sort") or {}).get("untag", True) else None)
    cats = every_category(s, tags, category)
    if not cats:
        raise SortError("This category no longer has tags to choose from")
    photos = own_photos(s, db, owner)
    if year:
        photos = {a: t for a, t in photos.items() if t[:4] == year}
    return Scope(f"No {cats[0].name}" + (f", {year}" if year else ""), cats, photos, tags)


def _skipped(s: Session, db: ImmichDB, owner: str, tags: dict[str, ImmichTag], source: str) -> set[str]:
    """Photos the user skips everywhere: by tag, or because they're locked. The tag being sorted doesn't
    count as one: skipping "Inbox" for suggestions mustn't leave nothing to sort."""
    skip: set[str] = set()
    for t in get_setting(s, "exclude_tags") or []:
        if t["id"] in tags:
            skip |= _below(tags, t["id"]) | {t["id"]}
    skip -= _below(tags, source) | {source}
    locked = db.locked_assets() if get_setting(s, "skip_locked") else set()
    return locked | {a for _, a in db.tag_links(owner, sorted(skip))}


def every_category(s: Session, tags: dict[str, ImmichTag], only: str | None = None, bare: bool = False) -> list[Category]:
    """bare: parents whose tags are all parents themselves too. They have nothing
    to choose from, but can be measured."""
    multi = (get_setting(s, "sort") or {}).get("multi_ids", [])
    opts = options(tags)
    parents = {t.parent_id for t in tags.values() if t.parent_id in tags} if bare else opts.keys()
    cats = []
    for c in parents:
        if only in (None, c):
            found = {o.id: o for o in opts.get(c, [])}
            cats.append(Category(c, tags[c].value, found, _below(tags, c) - found.keys(), c in multi))
    _add_queued_tags(s, cats)
    # A new tag waiting in the queue counts for every parent above it as well.
    for new in [(o, c.id) for c in cats for o in c.options if split_new_tag(o)]:
        for c in cats:
            if new[1] in c.deeper:
                c.deeper.add(new[0])
    return cats


def own_photos(s: Session, db: ImmichDB, owner: str) -> dict[str, str]:
    """The owner's photos, without those the user skips."""
    photos = db.taken_at(owner)
    for a in Runner.excluded_assets(s, db, owner):
        photos.pop(a, None)
    return photos


def coverage(s: Session, db: ImmichDB, owner: str) -> dict:
    """How many photos have an answer in each category: a tag anywhere inside it, or "None"."""
    tags = {t.id: t for t in db.owner_tags(owner)}
    cats = every_category(s, tags, bare=True)
    photos = own_photos(s, db, owner)
    lib = library(s, db, owner, {}, cats)
    return {"total": len(photos),
            "covered": {c.id: len((lib.tagged[c.id].keys() | lib.none[c.id] | lib.deeper[c.id]) & photos.keys()) for c in cats}}


def coverage_by_year(s: Session, db: ImmichDB, owner: str, category: str) -> dict:
    cats = every_category(s, {t.id: t for t in db.owner_tags(owner)}, category, bare=True)
    if not cats:
        raise SortError("This category no longer has tags in it")
    photos = own_photos(s, db, owner)
    lib = library(s, db, owner, photos, cats)
    years: dict[str, list[int]] = {}
    for t in photos.values():
        years.setdefault(t[:4], [0, 0])[0] += 1
    for _, t in lib.photos:
        years[t[:4]][1] += 1
    return {"total": lib.total, "missing": len(lib.photos),
            "years": [{"year": y, "total": n, "missing": m} for y, (n, m) in sorted(years.items(), reverse=True)]}


def _examples(cat: Category, tagged: dict[str, set[str]], videos: set[str]) -> dict[str, list[str]]:
    """option -> photos showing it. A photo with several of the category's tags
    says nothing about which one to choose, so it's left out. So are videos: their
    tag may be about something the preview image doesn't show."""
    out: dict[str, list[str]] = {o: [] for o in cat.options}
    for asset in sorted(tagged):
        if len(tagged[asset]) == 1 and asset not in videos:
            out[next(iter(tagged[asset]))].append(asset)
    rng = np.random.default_rng(0)
    return {o: v if len(v) <= MAX_EXAMPLES else [v[i] for i in rng.choice(len(v), MAX_EXAMPLES, replace=False)]
            for o, v in out.items()}


@dataclass
class Unit:
    """What is asked about at once: one photo, or a group of near-identical shots."""

    photos: list[str]
    answers: dict[str, dict]  # category -> {"pick", "top"} for the unit as a whole
    each: list[dict[str, dict]]  # the same per photo, for ones the user takes out
    analysed: bool


def group(photos: list[tuple[str, str]], cats: list[Category], lib: Library,
          vec: dict[str, np.ndarray]) -> list[list[str]]:
    """Split photos (in time order) into groups that can share one set of answers."""
    out: list[list[str]] = []
    prev: tuple[datetime, list] | None = None
    for asset, taken in photos:
        at = datetime.fromisoformat(taken)
        have = [(sorted(lib.tagged[c.id].get(asset, ())), asset in lib.none[c.id]) for c in cats]
        g = out[-1] if out else []
        # Compared with the group's first photo, so a slow pan can't chain into one huge group.
        if (prev and abs(prev[0] - at) <= timedelta(minutes=GROUP_MINUTES) and prev[1] == have and len(g) < GROUP_MAX
                and not {asset, g[0]} & lib.videos and asset in vec and g[0] in vec and float(vec[asset] @ vec[g[0]]) >= GROUP_SIMILARITY):
            g.append(asset)
        else:
            out.append([asset])
        prev = (at, have)
    return out


def next_units(db: ImmichDB, cats: list[Category], lib: Library, photos: list[tuple[str, str]],
               limit: int, grouped: bool, as_one: bool = False) -> tuple[list[Unit], bool]:
    """The first units of photos, with recommendations, and whether more follow.
    as_one: all of these photos are one unit, as the user picked them."""
    window = photos if as_one else photos[:limit * 5 if grouped else limit]
    ex = {c.id: _examples(c, lib.tagged[c.id], lib.videos) for c in cats}
    ids, mat = db.embeddings({a for a, _ in window}.union(*(v for e in ex.values() for v in e.values())))
    row = {a: i for i, a in enumerate(ids)}
    vec = {a: mat[row[a]] for a, _ in window if a in row}
    if as_one:
        groups = [[a for a, _ in window]]
    else:
        groups = group(window, cats, lib, vec) if grouped else [[a] for a, _ in window]
    if len(window) < len(photos) and len(groups) > 1 and grouped:
        groups.pop()  # may continue past the window: leave it whole for the next batch
    more = len(groups) > limit or sum(map(len, groups[:limit])) < len(photos)
    units = [Unit(g, {}, [{} for _ in g], any(a in vec for a in g)) for g in groups[:limit]]

    none = {"pick": None, "top": []}
    for c in cats:
        model = train({o: mat[[row[a] for a in v if a in row]] for o, v in ex[c.id].items()})
        # One matrix: every photo, then every unit's average.
        flat = [(u, i) for u in units for i, a in enumerate(u.photos) if a in vec]
        whole = [u for u in units if u.analysed]
        if not model or not flat:
            ranked = []
        else:
            means = [l2_normalize(np.mean([vec[a] for a in u.photos if a in vec], axis=0)) for u in whole]
            ranked = [{"pick": pick, "top": top[:TOP_N]}
                      for top, pick in model.rank(np.stack([vec[u.photos[i]] for u, i in flat] + means))]
        for u in units:
            u.answers[c.id] = none
            for e in u.each:
                e[c.id] = none
        for (u, i), r in zip(flat, ranked):
            u.each[i][c.id] = r
        for u, r in zip(whole, ranked[len(flat):]):
            u.answers[c.id] = r
        for u in units:
            for a, e in zip(u.photos, u.each):
                if a in lib.videos:
                    e[c.id] = {**e[c.id], "pick": None}
            if lib.videos.intersection(u.photos):
                u.answers[c.id] = {**u.answers[c.id], "pick": None}
    return units, more


# ---- mistakes -----------------------------------------------------------------


@dataclass
class Mistake:
    asset: str
    tag: str  # the one it has
    top: list[str]  # what it looks like instead, best first
    lead: float


def mistakes(s: Session, db: ImmichDB, owner: str, cat: Category) -> list[Mistake]:
    """Own photos whose tag the category's other photos argue against: a model
    that never saw the photo would confidently have preselected another tag."""
    mine = own_photos(s, db, owner)
    lib = library(s, db, owner, {}, [cat])
    tagged = lib.tagged[cat.id]
    ex = _examples(cat, tagged, lib.videos)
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
                                             .where(PendingWrite.status.in_(UNSENT)))}
    out = [Mistake(assets[k], single[assets[k]], [model.tags[j] for j in order[k] if j != has[k]][:TOP_N],
                   float(z[k, best[k]] - z[k, has[k]]))
           for k in np.flatnonzero((best != has) & sure & typical)
           if assets[k] in mine and (assets[k], single[assets[k]]) not in settled]
    return sorted(out, key=lambda m: (-m.lead, m.asset))


def settle(s: Session, db: ImmichDB, writer: Writer, owner: str, cat: Category, asset: str, tag: str,
           remove: bool, add: list[str]) -> dict:
    """Take the tag off, add others, both or neither. A tag that stays is right:
    remember that."""
    if tag not in cat.options or (tag, asset) not in db.tag_links(owner, [tag]):
        raise SortError("The photo no longer has this tag. Reload the page.")
    if any(t == tag or t not in cat.options for t in add):
        raise SortError(f"That tag can't be chosen in {cat.name}")
    action = ActionLog(suggestion_ids=[], decision="change" if remove or add else "keep", writes_performed=[])
    s.add(action)
    s.flush()
    writes: list[PendingWrite] = []
    ref: int | None = None  # each added tag points to the one before, so the removal waits for all
    for t in dict.fromkeys(add):
        writes += writer.request(s, "tag_add", t, [asset], decision_ref=ref, hold=True)
        ref = writes[-1].id
    if remove:
        writes += writer.request(s, "tag_remove", tag, [asset], decision_ref=ref, allow_real_remove=True, hold=True)
    writer.send(s, writes)
    log_writes(action, writes)
    bad = next((w for w in writes if w.status == "failed"), None)
    if not remove and not bad and not s.scalar(select(TagKeep.id).where(TagKeep.asset_id == asset, TagKeep.immich_tag_id == tag)):
        s.add(TagKeep(asset_id=asset, immich_tag_id=tag, action_id=action.id))
    return {"action_id": action.id, "queued": sum(w.status == "queued" for w in writes),
            "applied": sum(w.status in ("applied", "waiting") for w in writes), "error": bad.error_text if bad else None}


# ---- answers ------------------------------------------------------------------


def save(s: Session, writer: Writer, tags: dict[str, ImmichTag], cats: list[Category], lib: Library,
         assets: list[str], choices: dict[str, list[str]], new: dict[str, list[str]],
         untag: str | None = None, carrying: set[str] = frozenset(),
         edit: dict[str, list[str]] | None = None, listed: set[str] = frozenset()) -> dict:
    """Record the answers for one photo or group, and add the chosen tags. Then
    take the tag `untag` off those of them carrying it. choices: category -> tags, empty = none fits; new: category ->
    names of tags to create there.

    A category that already has an answer keeps it, unless it is in edit:
    category -> the tags the user saw there. The choice then replaces those; a
    tag they never saw stays. listed: every photo Sort covers, done or not."""
    edit = edit or {}
    # After a change Immich refused, a photo can have every answer and still be tried again.
    allowed = {a for a, _ in lib.photos} | (listed if edit else set())
    if not assets or any(a not in allowed for a in assets):
        raise SortError("Already sorted, or no longer in this list. Reload the page.")
    todo = {a: [c for c in cats if c.id in edit or not lib.answered(c.id, a)] for a in assets}
    asked = [c for c in cats if any(c in cs for cs in todo.values())]
    chosen: dict[str, list[str]] = {}
    for c in asked:
        if c.id not in choices and c.id not in new:
            raise SortError(f"Choose a tag for {c.name}, or None")
        if any(t not in c.options for t in choices.get(c.id, [])):
            raise SortError(f"That tag is no longer under {c.name}")
        typed = {t.lower(): t for t in (new_option(tags, c, n) for n in new.get(c.id, []))}
        chosen[c.id] = list(dict.fromkeys([*choices.get(c.id, []), *typed.values()]))
        if len(chosen[c.id]) > 1 and not c.multi:
            raise SortError(f"{c.name} takes one tag per photo. Settings → Sorting can allow several.")
    # Only now that every answer is known to be good: live, this creates tags in Immich.
    created = []
    for c in asked:
        for i, tag in enumerate(chosen[c.id]):
            if tag not in c.options:
                _, name = split_new_tag(tag) or ("", "")
                chosen[c.id][i] = writer.child_tag_id(s, c.id, name)
                created.append({"category_id": c.id, "id": chosen[c.id][i], "name": name})

    action = ActionLog(suggestion_ids=[], decision="sort", writes_performed=[])
    s.add(action)
    s.flush()
    writes: list[PendingWrite] = []
    nones: list[dict] = []  # "none fits" answers replaced here, for undo
    for c in asked:
        want = chosen[c.id]
        have = {a: lib.tagged[c.id].get(a, set()) for a in assets if c in todo[a]}
        off = {a: (h & set(edit.get(c.id, ()))) - set(want) for a, h in have.items()}
        # Leave alone what is already as chosen.
        mine = [a for a, h in have.items() if off[a] or set(want) - h or (not h and a not in lib.none[c.id])]
        first: dict[str, PendingWrite] = {}
        last: dict[str, int] = {}  # each added tag points to the one before, so a removal waits for all
        for tag in want:
            ws = writer.request(s, "tag_add", tag, [a for a in mine if tag not in have[a]], decision_ref=dict(last), hold=True)
            writes += ws
            for w in ws:
                first.setdefault(w.asset_id, w)
                last[w.asset_id] = w.id
        for tag in sorted(set().union(*off.values())):
            writes += writer.request(s, "tag_remove", tag, [a for a in mine if tag in off[a]],
                                     decision_ref=dict(last), allow_real_remove=True, hold=True)
        old = {a.asset_id: a for a in s.scalars(
            select(SortAnswer).where(SortAnswer.asset_id.in_(mine), SortAnswer.category_id == c.id))}
        for asset in mine:
            a = old.get(asset)
            if a and a.immich_tag_id is None:
                nones.append({"none": c.id, "asset_id": asset, "action_id": a.action_id})
            a = a or SortAnswer(asset_id=asset, category_id=c.id)
            a.immich_tag_id = want[0] if want else None
            a.write_id = first[asset].id if asset in first else None
            a.action_id, a.created_at = action.id, utcnow()
            s.add(a)
    writer.send(s, writes)
    failed = [w for w in writes if w.status == "failed"]
    # Every category is answered now, except where Immich refused a tag.
    done = carrying - {w.asset_id for w in failed}
    freed = untag_done(s, writer, untag, [a for a in assets if a in done], cats) if untag else []
    writes += freed
    log_writes(action, writes, tuple(nones))
    return {"action_id": action.id, "created": created,
            "queued": sum(w.status == "queued" for w in writes), "applied": sum(w.status in ("applied", "waiting") for w in writes),
            "failed": [{"asset_id": w.asset_id, "tag_id": w.immich_tag_id, "error": w.error_text} for w in failed],
            "untag_error": next((w.error_text for w in freed if w.status == "failed"), None)}


def still_tagged(s: Session, db: ImmichDB, owner: str, sc: Scope, lib: Library) -> list[str]:
    """Photos that are done but still carry the sorted tag: sorted before the app
    removed it, answered elsewhere, or a removal that failed."""
    if not sc.untag:
        return []
    going = set(s.scalars(select(PendingWrite.asset_id).where(
        PendingWrite.status.in_(UNSENT), PendingWrite.kind == "tag_remove", PendingWrite.immich_tag_id == sc.untag)))
    left = {a for a, _ in lib.photos}
    return sorted(a for _, a in db.tag_links(owner, [sc.untag]) if a in sc.photos and a not in left and a not in going)


def untag_done(s: Session, writer: Writer, tag: str, assets: list[str], cats: list[Category]) -> list[PendingWrite]:
    """Remove the sorted tag. For tags still queued on a photo, or added a moment
    ago, the removal waits until every one of them is there to stay."""
    ours = {c.id for c in cats}
    options_ = {o for c in cats for o in c.options}
    want = set(assets)
    last: dict[str, int] = {}
    for w in s.scalars(select(PendingWrite).where(
            PendingWrite.kind == "tag_add",
            (PendingWrite.status == "queued") | PendingWrite.id.in_(select(WriteCheck.write_id))).order_by(PendingWrite.id)):
        new = split_new_tag(w.immich_tag_id)
        if w.asset_id in want and (w.immich_tag_id in options_ or (new and new[0] in ours)):
            w.decision_ref = last.get(w.asset_id)
            last[w.asset_id] = w.id
    s.flush()
    return writer.request(s, "tag_remove", tag, assets, decision_ref=last, allow_real_remove=True)


def untag_leftovers(s: Session, writer: Writer, sc: Scope, assets: list[str]) -> dict:
    assert sc.untag
    action = ActionLog(suggestion_ids=[], decision="untag", writes_performed=[])
    s.add(action)
    s.flush()
    writes = untag_done(s, writer, sc.untag, assets, sc.cats)
    log_writes(action, writes)
    bad = [w for w in writes if w.status == "failed"]
    return {"action_id": action.id, "removed": len(writes) - len(bad), "failed": len(bad),
            "error": bad[0].error_text if bad else None}


def log_writes(action: ActionLog, writes: list[PendingWrite], nones: tuple[dict, ...] = ()) -> None:
    """What undo needs to take the action back. nones: "none fits" answers it replaced."""
    action.writes_performed = [{"pending_write_id": w.id, "kind": w.kind, "immich_tag_id": w.immich_tag_id,
                                "asset_id": w.asset_id} for w in writes] + list(nones)
