"""Copy tags from one photo to others."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import copying
from ..categories import PICK_MAX, SortError
from ..writes import SafetyError
from .context import Ctx, get_ctx

router = APIRouter(prefix="/api/copy")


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
