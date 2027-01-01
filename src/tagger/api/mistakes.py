"""Review → Mistakes: photos whose tag looks wrong next to the rest of its category."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import categories
from .. import mistakes as engine
from ..categories import SortError
from ..scorer import MIN_POSITIVES
from ..state import get_setting, set_setting
from ..writes import SafetyError
from .context import Ctx, get_ctx

router = APIRouter(prefix="/api/mistakes")
LIMIT = 100


def _category(s, db, owner: str, category: str) -> categories.Category:
    tags = {t.id: t for t in db.owner_tags(owner)}
    found = categories.every_category(s, tags, category)
    if not found:
        raise HTTPException(404, "no such category")
    return found[0]


@router.get("/categories")
def list_categories(ctx: Ctx = Depends(get_ctx)) -> list[dict]:
    """Categories with at least two tags that have enough photos to compare."""
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        tags = {t.id: t for t in db.owner_tags(ctx.tag_owner(s))}
        cats = [c for c in categories.every_category(s, tags)
                if sum(o.photo_count >= MIN_POSITIVES for o in c.options.values()) >= 2]
        # Forget counts of categories that are gone.
        old = get_setting(s, "mistakes")
        if old:
            set_setting(s, "mistakes", {c.id: old[c.id] for c in cats if c.id in old})
        return [{"id": c.id, "name": c.name} for c in cats]


@router.get("")
def find(category: str, ctx: Ctx = Depends(get_ctx)) -> dict:
    """One category at a time: each means training on it, which can take seconds."""
    with ctx.sessions() as s, ctx.provider.db() as db:
        owner = ctx.tag_owner(s)
        cat = _category(s, db, owner, category)
        found = engine.find(s, db, owner, cat)
    with ctx.sessions.begin() as s:
        set_setting(s, "mistakes", {**(get_setting(s, "mistakes") or {}), category: len(found)})
    url = ctx.cfg.public_url
    return {
        "category": {"id": cat.id, "name": cat.name, "options": [
            {"id": o.id, "name": o.value.removeprefix(cat.name + "/")} for o in cat.options.values()]},
        "total": len(found),
        "items": [{"asset_id": m.asset, "thumb": f"/api/thumb/{m.asset}", "immich_url": f"{url}/photos/{m.asset}",
                   "tag_id": m.tag, "top": m.top} for m in found[:LIMIT]],
    }


class Settle(BaseModel):
    category: str
    asset_id: str
    tag_id: str  # the tag in question
    # Both required: a page from before an update must not count as "keep".
    remove: bool
    add: list[str] = Field(max_length=50)


@router.post("/settle")
def settle(body: Settle, ctx: Ctx = Depends(get_ctx)) -> dict:
    try:
        with ctx.sessions.begin() as s:
            with ctx.provider.db() as db:  # given back before sending, which needs one too
                owner = ctx.tag_owner(s)
                cat = _category(s, db, owner, body.category)
                if body.tag_id not in cat.options or (body.tag_id, body.asset_id) not in db.tag_links(owner, [body.tag_id]):
                    raise SortError("The photo no longer has this tag. Reload the page.")
            r = engine.settle(s, ctx.writer, cat, body.asset_id, body.tag_id, body.remove, body.add)
            counts = get_setting(s, "mistakes") or {}
            if counts.get(cat.id) and not r["error"]:
                set_setting(s, "mistakes", {**counts, cat.id: counts[cat.id] - 1})
            return r
    except (SortError, SafetyError) as e:
        raise HTTPException(409, str(e))
