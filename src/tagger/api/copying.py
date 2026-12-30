"""Copy tags from one photo to others."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import copying
from ..categories import PICK_MAX, SortError
from ..state import set_setting
from ..writes import SafetyError
from .context import Ctx, get_ctx

router = APIRouter(prefix="/api/copy")
GROUPS = 100  # sent at once; the page asks again as they are dealt with


@router.get("")
def listing(ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        return copying.listing(s, db, ctx.tag_owner(s))


class Copy(BaseModel):
    asset_ids: list[str] = Field(min_length=1, max_length=PICK_MAX)
    tag_ids: list[str] = Field(min_length=1, max_length=200)
    remove: dict[str, list[str]] = {}  # photo -> tags the page showed as being replaced


@router.post("")
def copy(body: Copy, ctx: Ctx = Depends(get_ctx)) -> dict:
    """Undo is the shared one, POST /api/sort/undo."""
    try:
        with ctx.sessions.begin() as s, ctx.provider.db() as db:
            return copying.copy(s, db, ctx.writer, ctx.tag_owner(s), body.asset_ids, body.tag_ids, body.remove)
    except (SortError, SafetyError) as e:
        raise HTTPException(409, str(e))


@router.get("/similar")
def similar(ctx: Ctx = Depends(get_ctx)) -> dict:
    """Near-identical shots with different tags. Can take seconds, so Home shows the last count."""
    with ctx.sessions() as s, ctx.provider.db() as db:
        found = copying.similar(s, db, ctx.tag_owner(s))
    with ctx.sessions.begin() as s:
        set_setting(s, "similar", len(found))
    return {"total": len(found), "groups": found[:GROUPS]}


class Similar(BaseModel):
    asset_ids: list[str] = Field(min_length=2, max_length=PICK_MAX)


@router.post("/similar/ok")
def similar_ok(body: Similar, ctx: Ctx = Depends(get_ctx)) -> dict:
    """These may differ. Undo is the shared one."""
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        return {"action_id": copying.accept(s, db, ctx.tag_owner(s), body.asset_ids)}
