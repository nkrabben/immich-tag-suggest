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


class Setup(BaseModel):
    tag_id: str | None = None  # null with no categories = not set up
    category_ids: list[str] = Field(default=[], max_length=20)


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
        "category_ids": [c for c in conf.get("category_ids", []) if c in live],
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
        set_setting(s, "sort", {"tag_id": body.tag_id, "category_ids": ids})
    return get_setup(ctx)


@router.get("")
def photos(cursor: str | None = None, limit: int = 40, ctx: Ctx = Depends(get_ctx)) -> dict:
    """The next photos to sort, newest first, with recommendations learned from
    the library as it is now."""
    limit = max(1, min(limit, 100))
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        owner = ctx.tag_owner(s)
        try:
            found = categories.setup(s, db, owner)
        except SortError as e:
            raise HTTPException(409, str(e))
        if found is None:
            return {"configured": False}
        source, cats = found
        lib = categories.library(s, db, owner, source, cats)
        rest = lib.photos
        if cursor:
            created, _, asset = cursor.partition("|")
            rest = [p for p in rest if (p[1], p[0]) < (created, asset)]
        page = rest[:limit]
        rec = categories.recommend(db, cats, lib, [a for a, _ in page])
        url = ctx.cfg.public_url

        def answer(c: categories.Category, a: str) -> dict:
            r = rec[c.id].get(a, {"pick": None, "top": []})
            return {"tagged": sorted(lib.tagged[c.id].get(a, ())), "none": a in lib.none[c.id], **r}

        return {
            "configured": True, "tag": source.value, "total": lib.total, "left": len(lib.photos),
            "categories": [{"id": c.id, "name": c.name, "options": [
                # "Place/Beach" reads as "Beach" under the heading "Place".
                {"id": o.id, "name": o.value.removeprefix(c.name + "/"), "photo_count": o.photo_count}
                for o in c.options.values()]} for c in cats],
            "items": [{"asset_id": a, "thumb": f"/api/thumb/{a}", "immich_url": f"{url}/photos/{a}",
                       "analysed": any(a in rec[c.id] for c in cats),
                       "answers": {c.id: answer(c, a) for c in cats}} for a, _ in page],
            "next": f"{page[-1][1]}|{page[-1][0]}" if len(rest) > limit else None,
        }


@router.get("/left")
def left(ctx: Ctx = Depends(get_ctx)) -> dict:
    """How much there is to sort, for Home. A broken setup is reported, not raised."""
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        owner = ctx.tag_owner(s)
        try:
            found = categories.setup(s, db, owner)
        except SortError as e:
            return {"configured": True, "tag": None, "left": 0, "problem": str(e)}
        if found is None:
            return {"configured": False}
        return {"configured": True, "tag": found[0].value, "problem": None,
                "left": len(categories.library(s, db, owner, *found).photos)}


class Save(BaseModel):
    asset_id: str
    choices: dict[str, str | None]  # category -> tag, null = none fits


@router.post("/save")
def save(body: Save, ctx: Ctx = Depends(get_ctx)) -> dict:
    try:
        with ctx.sessions.begin() as s:
            with ctx.provider.db() as db:
                owner = ctx.tag_owner(s)
                found = categories.setup(s, db, owner)
                if found is None:
                    raise SortError("Sorting isn't set up")
                lib = categories.library(s, db, owner, *found)
            return categories.save(s, ctx.writer, found[1], lib, body.asset_id, body.choices)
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
