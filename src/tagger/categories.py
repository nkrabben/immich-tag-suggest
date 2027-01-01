"""Categories, and which photos have an answer in them.

A category is a parent tag; its options are its direct children that have no
children themselves (those are categories of their own). This module only reads;
sorting.py and mistakes.py build on it, and copying.py and settle.py use parts.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from .immich_db import ImmichDB, ImmichTag
from .runner import Runner
from .state import UNDERWAY, PendingWrite, SortAnswer, WriteCheck, get_setting
from .writes import new_tag, split_new_tag

MAX_EXAMPLES = 300  # per tag; keeps loading and training quick
PICK_MAX = 200  # photos the user picks in the grid to change at once


class SortError(RuntimeError):
    """A setup or request problem the user can fix; the message says how."""


# ---- setup --------------------------------------------------------------------


@dataclass
class Category:
    id: str
    name: str
    options: dict[str, ImmichTag] = field(default_factory=dict)
    deeper: set[str] = field(default_factory=set)  # tags further inside that answer it too (coverage and gaps)
    multi: bool = False  # several of its tags may be chosen for one photo


def below(tags: dict[str, ImmichTag], root: str) -> set[str]:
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
    source = below(tags, tag_id) | {tag_id}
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
    source = below(tags, conf["tag_id"]) | {conf["tag_id"]}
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
            PendingWrite.status.in_(UNDERWAY)).order_by(PendingWrite.id)):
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
            skip |= below(tags, t["id"]) | {t["id"]}
    skip -= below(tags, source) | {source}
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
            cats.append(Category(c, tags[c].value, found, below(tags, c) - found.keys(), c in multi))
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


def examples(cat: Category, tagged: dict[str, set[str]], videos: set[str]) -> dict[str, list[str]]:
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
