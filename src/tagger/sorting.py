"""Sort: recommend a tag per category for photos carrying a chosen tag, and save
the answers. Nothing here writes to Immich except through Writer."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from .categories import Category, Library, Scope, SortError, examples, new_option
from .chooser import train
from .immich_db import ImmichDB, ImmichTag
from .scorer import l2_normalize
from .similar import GAP, similarity
from .state import UNDERWAY, PendingWrite, SortAnswer, WriteCheck, utcnow
from .writes import Writer, log_writes, new_action, split_new_tag

TOP_N = 4  # tags offered first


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
        if (prev and abs(prev[0] - at) <= GAP and prev[1] == have and not {asset, g[0]} & lib.videos
                and similarity(vec, asset, g) is not None):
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
    ex = {c.id: examples(c, lib.tagged[c.id], lib.videos) for c in cats}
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

    action = new_action(s, "sort")
    writes: list[PendingWrite] = []
    nones: list[dict] = []  # "none fits" answers replaced here, for undo
    for c in asked:
        want = chosen[c.id]
        have = {a: lib.tagged[c.id].get(a, set()) for a in assets if c in todo[a]}
        off = {a: (h & set(edit.get(c.id, ()))) - set(want) for a, h in have.items()}
        # Leave alone what is already as chosen.
        mine = [a for a, h in have.items() if off[a] or set(want) - h or (not h and a not in lib.none[c.id])]
        first: dict[str, PendingWrite] = {}
        ws = writer.swap(s, {t: [a for a in mine if t not in have[a]] for t in want},
                         {t: [a for a in mine if t in off[a]] for t in set().union(*off.values())})
        writes += ws
        for w in ws:
            if w.kind == "tag_add":
                first.setdefault(w.asset_id, w)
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
    log_writes(action, writes, nones)
    with writer.exclusive(s):  # no undo between the two parts
        writer.send(s, writes)
        failed = [w for w in writes if w.status == "failed"]
        # Every category is answered now, except where Immich refused a tag.
        done = carrying - {w.asset_id for w in failed}
        freed = untag_done(s, writer, untag, [a for a in assets if a in done], cats) if untag else []
        writes += freed
        log_writes(action, writes, nones)
        writer.send(s, freed)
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
        PendingWrite.status.in_(UNDERWAY), PendingWrite.kind == "tag_remove", PendingWrite.immich_tag_id == sc.untag)))
    left = {a for a, _ in lib.photos}
    return sorted(a for _, a in db.tag_links(owner, [sc.untag]) if a in sc.photos and a not in left and a not in going)


def untag_done(s: Session, writer: Writer, tag: str, assets: list[str], cats: list[Category]) -> list[PendingWrite]:
    """Remove the sorted tag. For tags still queued on a photo, or added a moment
    ago, the removal waits until every one of them is there to stay. Not sent yet."""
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
    return writer.request(s, "tag_remove", tag, assets, decision_ref=last, allow_real_remove=True, hold=True)


def untag_leftovers(s: Session, writer: Writer, sc: Scope, assets: list[str]) -> dict:
    assert sc.untag
    action = new_action(s, "untag")
    writes = untag_done(s, writer, sc.untag, assets, sc.cats)
    log_writes(action, writes)
    writer.send(s, writes)
    bad = [w for w in writes if w.status == "failed"]
    return {"action_id": action.id, "removed": len(writes) - len(bad), "failed": len(bad),
            "error": bad[0].error_text if bad else None}
