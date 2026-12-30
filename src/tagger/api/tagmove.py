"""Rename or move a tag."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import tagmove
from ..tagmove import MoveError
from ..writes import SafetyError
from .context import Ctx, get_ctx

router = APIRouter(prefix="/api/tag-move")


class Where(BaseModel):
    tag_id: str
    parent_id: str | None = None  # null = top level
    name: str


class Move(Where):
    delete_old: bool = False  # once empty; moving only, a rename leaves nothing behind
    combine: list[str] = Field(default=[], max_length=10_000)  # existing tags the page said it would combine with


@router.post("/plan")
def plan(body: Where, ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        try:
            p = tagmove.plan(s, db, ctx.tag_owner(s), body.tag_id, body.parent_id, body.name)
        except MoveError as e:
            raise HTTPException(409, str(e))
        return {**p.as_dict(), "dry_run": ctx.writer.dry_run(s)}


@router.post("", status_code=202)
def move(body: Move, ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions.begin() as s:
        owner = ctx.tag_owner(s)
    try:
        ctx.mover.start(owner, body.tag_id, body.parent_id, body.name, body.delete_old, body.combine)
    except (MoveError, SafetyError) as e:
        raise HTTPException(409, str(e))
    return ctx.mover.status


@router.get("")
def status(ctx: Ctx = Depends(get_ctx)) -> dict:
    return ctx.mover.status
