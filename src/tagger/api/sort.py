"""Sort: one tag per category for photos carrying a chosen tag."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import categories, review
from ..categories import SortError
from ..state import get_setting, set_setting
from ..writes import SafetyError
from .context import Ctx, get_ctx

router = APIRouter(prefix="/api/sort")
coverage_router = APIRouter(prefix="/api/coverage")


class Setup(BaseModel):
    tag_id: str | None = None  # null with no categories = not set up
    category_ids: list[str] = Field(default=[], max_length=20)
    multi_ids: list[str] = Field(default=[], max_length=20)  # categories that take several tags
    untag: bool = True  # take tag_id off a photo once every category is answered
    group: bool = True  # sort near-identical shots together


@router.get("/setup")
def get_setup(ctx: Ctx = Depends(get_ctx)) -> dict:
    """The setup plus every tag; those with options can be categories."""
    with ctx.sessions.begin() as s:
        owner = ctx.tag_owner(s)
        conf = get_setting(s, "sort") or {}
    with ctx.provider.db() as db:
        tags = db.owner_tags(owner)
    live = {t.id: t for t in tags}
    opts = categories.options(live)
    return {
        # Tags deleted in Immich drop out here, so saving again repairs the setup.
        "tag_id": conf.get("tag_id") if conf.get("tag_id") in live else None,
        "group": conf.get("group", True),
        "untag": conf.get("untag", True),
        "category_ids": [c for c in conf.get("category_ids", []) if c in live],
        "multi_ids": [c for c in conf.get("multi_ids", []) if c in live],
        "tags": [{"id": t.id, "name": t.value, "photo_count": t.photo_count,
                  "options": [{"id": o.id, "name": o.value.removeprefix(t.value + "/")} for o in opts.get(t.id, [])]}
                 for t in tags],
    }


@router.put("/setup")
def put_setup(body: Setup, ctx: Ctx = Depends(get_ctx)) -> dict:
    ids = list(dict.fromkeys(body.category_ids))
    with ctx.sessions.begin() as s:
        with ctx.provider.db() as db:
            tags = {t.id: t for t in db.owner_tags(ctx.tag_owner(s))}
        if ids and not body.tag_id:
            raise HTTPException(422, "Choose the tag to sort")
        if body.tag_id:
            try:
                categories.check_setup(tags, body.tag_id, ids)
            except SortError as e:
                raise HTTPException(422, str(e))
        set_setting(s, "sort", {"tag_id": body.tag_id, "category_ids": ids, "group": body.group, "untag": body.untag,
                               "multi_ids": [c for c in ids if c in body.multi_ids]})
    return get_setup(ctx)


@router.get("")
def photos(cursor: str | None = None, limit: int = 40, category: str | None = None, year: str | None = None,
           ctx: Ctx = Depends(get_ctx)) -> dict:
    """The next photos to sort, newest first, with recommendations learned from
    the library as it is now. Near-identical shots come as one item.
    category (and year): go through that category's gaps, not the setup's tag."""
    limit = max(1, min(limit, 100))
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        owner = ctx.tag_owner(s)
        try:
            sc = categories.scope(s, db, owner, category, year)
        except SortError as e:
            raise HTTPException(409, str(e))
        if sc is None:
            return {"configured": False}
        cats = sc.cats
        lib = categories.library(s, db, owner, sc.photos, cats)
        rest = lib.photos
        if cursor:
            taken, _, asset = cursor.partition("|")
            rest = [p for p in rest if (p[1], p[0]) < (taken, asset)]
        units, more = categories.next_units(db, cats, lib, rest, limit, (get_setting(s, "sort") or {}).get("group", True))
        last = next((p for p in rest if units and p[0] == units[-1].photos[-1]), None)
        return _batch(ctx, sc, lib, units, len(categories.still_tagged(s, db, owner, sc, lib)), f"{last[1]}|{last[0]}" if more and last else None)


def _batch(ctx: Ctx, sc: categories.Scope, lib: categories.Library, units: list[categories.Unit], still_tagged: int,
           next_: str | None) -> dict:
    url = ctx.cfg.public_url
    cats = sc.cats

    def answers(assets: list[str], rec: dict[str, dict]) -> dict:
        out = {}
        for c in cats:
            # Photos picked by hand can differ: ask while any of them has no answer.
            done = all(lib.answered(c.id, a) for a in assets)
            tagged = set().union(*(lib.tagged[c.id].get(a, ()) for a in assets)) if done else set()
            out[c.id] = {"tagged": sorted(tagged), "none": done and not tagged, **rec[c.id]}
        return out

    return {
        "configured": True, "tag": sc.title, "total": lib.total, "left": len(lib.photos), "still_tagged": still_tagged,
        "categories": [{"id": c.id, "name": c.name, "multi": c.multi, "options": [
            # "Place/Beach" reads as "Beach" under the heading "Place".
            {"id": o.id, "name": o.value.removeprefix(c.name + "/"), "photo_count": o.photo_count}
            for o in c.options.values()]} for c in cats],
        "items": [{
            "analysed": u.analysed, "answers": answers(u.photos, u.answers),
            "photos": [{"asset_id": a, "thumb": f"/api/thumb/{a}", "immich_url": f"{url}/photos/{a}", "video": a in lib.videos,
                        "answers": answers([a], rec)} for a, rec in zip(u.photos, u.each)],
        } for u in units],
        "next": next_,
    }


@router.get("/all")
def all_photos(category: str | None = None, year: str | None = None, ctx: Ctx = Depends(get_ctx)) -> dict:
    """Every photo still to sort, newest first, for the grid: [asset id, day taken]."""
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        owner = ctx.tag_owner(s)
        try:
            sc = categories.scope(s, db, owner, category, year)
        except SortError as e:
            raise HTTPException(409, str(e))
        if sc is None:
            return {"configured": False}
        lib = categories.library(s, db, owner, sc.photos, sc.cats)
        return {"configured": True, "tag": sc.title, "total": lib.total, "left": len(lib.photos),
                "still_tagged": len(categories.still_tagged(s, db, owner, sc, lib)),
                "photos": [(a, t[:10]) for a, t in lib.photos],
                "videos": [a for a, _ in lib.photos if a in lib.videos]}


class Picked(BaseModel):
    asset_ids: list[str] = Field(min_length=1, max_length=categories.PICK_MAX)
    category: str | None = None


@router.post("/picked")
def picked(body: Picked, ctx: Ctx = Depends(get_ctx)) -> dict:
    """The photos picked in the grid, as one item with shared recommendations."""
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        owner = ctx.tag_owner(s)
        try:
            sc = categories.scope(s, db, owner, body.category)
        except SortError as e:
            raise HTTPException(409, str(e))
        if sc is None:
            return {"configured": False}
        lib = categories.library(s, db, owner, sc.photos, sc.cats)
        want = set(body.asset_ids)
        photos = [p for p in lib.photos if p[0] in want]
        if len(photos) < len(want):
            raise HTTPException(409, "Some of these photos are already sorted. Reload the page.")
        units, _ = categories.next_units(db, sc.cats, lib, photos, 1, False, as_one=True)
        return _batch(ctx, sc, lib, units, 0, None)


@router.get("/left")
def left(ctx: Ctx = Depends(get_ctx)) -> dict:
    """How much there is to sort, for Home. A broken setup is reported, not raised."""
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        owner = ctx.tag_owner(s)
        try:
            sc = categories.scope(s, db, owner)
        except SortError as e:
            return {"configured": True, "tag": None, "left": 0, "problem": str(e)}
        if sc is None:
            return {"configured": False}
        return {"configured": True, "tag": sc.title, "problem": None,
                "left": len(categories.library(s, db, owner, sc.photos, sc.cats).photos)}


class Save(BaseModel):
    asset_ids: list[str] = Field(min_length=1, max_length=categories.PICK_MAX)
    choices: dict[str, list[str] | str | None] = {}  # category -> tag(s); null or [] = none fits
    new_tags: dict[str, list[str] | str] = {}  # category -> name(s) of tags to create there
    edit: dict[str, list[str]] = {}  # answered categories to change -> the tags shown there
    category: str | None = None  # set when going through one category's gaps


def _list(v: list[str] | str | None) -> list[str]:
    return [] if v is None else [v] if isinstance(v, str) else v


@router.post("/save")
def save(body: Save, ctx: Ctx = Depends(get_ctx)) -> dict:
    try:
        with ctx.sessions.begin() as s:
            with ctx.provider.db() as db:
                owner = ctx.tag_owner(s)
                sc = categories.scope(s, db, owner, body.category)
                if sc is None:
                    raise SortError("Sorting isn't set up")
                lib = categories.library(s, db, owner, sc.photos, sc.cats)
                # Photos listed because of a child tag don't have the tag itself.
                carrying = {a for _, a in db.tag_links(owner, [sc.untag])} if sc.untag else set()
            return categories.save(s, ctx.writer, sc.tags, sc.cats, lib, body.asset_ids,
                                   {c: _list(v) for c, v in body.choices.items()},
                                   {c: _list(v) for c, v in body.new_tags.items()}, sc.untag, carrying,
                                   body.edit, set(sc.photos))
    except (SortError, SafetyError) as e:
        raise HTTPException(409, str(e))


@router.post("/untag")
def untag(ctx: Ctx = Depends(get_ctx)) -> dict:
    """Take the sorted tag off every photo that is done but still has it."""
    try:
        with ctx.sessions.begin() as s:
            with ctx.provider.db() as db:
                owner = ctx.tag_owner(s)
                sc = categories.scope(s, db, owner)
                if sc is None or not sc.untag:
                    raise SortError("Removing the tag is off in Settings → Sorting")
                photos = categories.still_tagged(s, db, owner, sc, categories.library(s, db, owner, sc.photos, sc.cats))
            return categories.untag_leftovers(s, ctx.writer, sc, photos)
    except (SortError, SafetyError) as e:
        raise HTTPException(409, str(e))


class Undo(BaseModel):
    action_id: int


@router.post("/undo")
def undo(body: Undo, ctx: Ctx = Depends(get_ctx)) -> dict:
    try:
        with ctx.sessions.begin() as s:
            return review.undo(s, ctx.writer, body.action_id)
    except (review.UndoUnavailable, SafetyError) as e:
        raise HTTPException(409, str(e))


# ---- coverage -----------------------------------------------------------------


@coverage_router.get("")
def coverage(ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        return categories.coverage(s, db, ctx.tag_owner(s))


@coverage_router.get("/{category}")
def coverage_years(category: str, ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        try:
            return categories.coverage_by_year(s, db, ctx.tag_owner(s), category)
        except SortError as e:
            raise HTTPException(404, str(e))
