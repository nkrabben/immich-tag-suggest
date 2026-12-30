"""Copy tags: put one photo's tags on others. Adds, and removes only what the user agreed to replace."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from .categories import SortError, _below, every_category, links, log_writes, own_photos
from .immich_db import ImmichDB, ImmichTag
from .state import ActionLog, PendingWrite, get_setting
from .writes import Writer, split_new_tag


@dataclass
class Tags:
    all: dict[str, ImmichTag]
    copyable: set[str]
    single: dict[str, str]  # tag -> its category, where Sorting allows one tag per photo


def tags(s: Session, db: ImmichDB, owner: str) -> Tags:
    """The owner's tags (never /suggested ones), and new ones waiting in the queue."""
    out = {t.id: t for t in db.owner_tags(owner)}
    conf = get_setting(s, "sort") or {}
    # These say something about handling the photo, not about what is in it.
    marks = [conf.get("tag_id"), *(t["id"] for t in get_setting(s, "exclude_tags") or [])]
    no = {x for m in marks if m in out for x in (m, *_below(out, m))}
    one = set(conf.get("category_ids", [])) - set(conf.get("multi_ids", []))
    single = {o: c.id for c in every_category(s, out) if c.id in one for o in c.options}
    for tag in s.scalars(select(PendingWrite.immich_tag_id).where(
            PendingWrite.status == "queued", PendingWrite.kind == "tag_add").distinct()):
        new = split_new_tag(tag)
        if new and new[0] in out:
            out[tag] = ImmichTag(tag, f"{out[new[0]].value}/{new[1]}", new[0], 0)
    return Tags(out, out.keys() - no, {t: c for t, c in single.items() if t not in no})


def listing(s: Session, db: ImmichDB, owner: str) -> dict:
    """Every own photo with its tags, newest first. Tags are positions in the tag
    list, which keeps this small for a big library."""
    t = tags(s, db, owner)
    order = sorted(t.all.values(), key=lambda x: x.value.lower())
    at = {x.id: i for i, x in enumerate(order)}
    on: dict[str, list[int]] = {}
    for tag, asset in links(s, db, owner, t.all):
        on.setdefault(asset, []).append(at[tag])
    photos = sorted(own_photos(s, db, owner).items(), key=lambda p: (p[1], p[0]), reverse=True)
    return {"tags": [{"id": x.id, "name": x.value, "copyable": x.id in t.copyable, "single": t.single.get(x.id)} for x in order],
            "photos": [(a, taken[:10], sorted(on.get(a, ()))) for a, taken in photos]}


def copy(s: Session, db: ImmichDB, writer: Writer, owner: str, assets: Iterable[str], chosen: Iterable[str],
         remove: dict[str, list[str]]) -> dict:
    """Add the chosen tags. Where a category takes one tag and the photo has
    another, it keeps its own, unless remove (asset -> tags the user saw would
    go) covers it."""
    assets, chosen = list(dict.fromkeys(assets)), list(dict.fromkeys(chosen))
    t = tags(s, db, owner)
    if any(c not in t.copyable for c in chosen):
        raise SortError("One of these tags is gone, or can't be copied. Reload the page.")
    mine = own_photos(s, db, owner)
    if any(a not in mine for a in assets):
        raise SortError("Some of these photos are gone, or skipped now. Reload the page.")
    has: dict[str, set[str]] = {a: set() for a in assets}
    for tag, asset in links(s, db, owner, t.all):
        if asset in has:
            has[asset].add(tag)

    add: dict[str, list[str]] = {c: [] for c in chosen}
    off: dict[str, list[str]] = {}
    for a in assets:
        for cat in dict.fromkeys(t.single.get(c) for c in chosen):  # None = no limit
            new = [c for c in chosen if t.single.get(c) == cat]
            others = {x for x in has[a] if cat and t.single.get(x) == cat} - set(new)
            if not others <= set(remove.get(a, ())):
                continue
            for c in new:
                if c not in has[a]:
                    add[c].append(a)
            for x in others:
                off.setdefault(x, []).append(a)

    action = ActionLog(suggestion_ids=[], decision="copy", writes_performed=[])
    s.add(action)
    s.flush()
    writes: list[PendingWrite] = []
    last: dict[str, int] = {}  # a removal waits for every tag added to the photo
    for tag, on in add.items():
        ws = writer.request(s, "tag_add", tag, on, decision_ref=dict(last))
        writes += ws
        last.update({w.asset_id: w.id for w in ws})
    for tag, on in sorted(off.items()):
        writes += writer.request(s, "tag_remove", tag, on, decision_ref=dict(last), allow_real_remove=True)
    log_writes(action, writes)
    for w in writes:
        if w.status != "failed":
            (has[w.asset_id].add if w.kind == "tag_add" else has[w.asset_id].discard)(w.immich_tag_id)
    failed = {w.asset_id: w.error_text for w in reversed(writes) if w.status == "failed"}  # the first reason counts
    return {"action_id": action.id, "changed": len({w.asset_id for w in writes} - failed.keys()),
            "failed": [{"asset_id": a, "error": e} for a, e in failed.items()],
            "tags": {a: sorted(x) for a, x in has.items()}}
