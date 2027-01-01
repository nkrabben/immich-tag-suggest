"""Settings → Lost tags: tags the app added that are no longer on the photo."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import settle
from ..categories import PICK_MAX
from ..state import LostOk
from ..writes import SafetyError, log_writes, new_action
from .context import Ctx, get_ctx

router = APIRouter(prefix="/api/lost")


@router.get("")
def listing(ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions.begin() as s, ctx.provider.db() as db:
        owner = ctx.tag_owner(s)
        found = settle.lost(s, db, owner)
        names = {t.id: t.value for t in db.owner_tags(owner)}
        videos = db.videos([a for on in found.values() for a, _ in on])
    return {"tags": sorted(({"id": t, "name": names[t], "photos": [(a, day[:10]) for a, day in on],
                             "videos": [a for a, _ in on if a in videos]} for t, on in found.items()),
                           key=lambda t: t["name"].lower())}


class Pick(BaseModel):
    tag_id: str
    asset_ids: list[str] = Field(min_length=1, max_length=PICK_MAX)


def _known(ctx: Ctx, s, body: Pick) -> None:
    """Only what the list shows: this must not be a way to tag any photo."""
    with ctx.provider.db() as db:
        there = {a for a, _ in settle.lost(s, db, ctx.tag_owner(s)).get(body.tag_id, [])}
    if not set(body.asset_ids) <= there:
        raise HTTPException(409, "Some of these photos have changed. Reload the page.")


@router.post("/restore")
def restore(body: Pick, ctx: Ctx = Depends(get_ctx)) -> dict:
    try:
        with ctx.sessions.begin() as s:
            _known(ctx, s, body)
            ws = ctx.writer.request(s, "tag_add", body.tag_id, body.asset_ids, hold=True)
            log_writes(new_action(s, "restore"), ws)
            ctx.writer.send(s, ws)
            bad = [w for w in ws if w.status == "failed"]
            return {"restored": len(ws) - len(bad), "queued": sum(w.status == "queued" for w in ws),
                    "failed": [{"asset_id": w.asset_id, "error": w.error_text} for w in bad]}
    except SafetyError as e:
        raise HTTPException(409, str(e))


@router.post("/dismiss")
def dismiss(body: Pick, ctx: Ctx = Depends(get_ctx)) -> dict:
    """The user took these off: don't list them again."""
    with ctx.sessions.begin() as s:
        _known(ctx, s, body)
        s.add_all(LostOk(immich_tag_id=body.tag_id, asset_id=a) for a in dict.fromkeys(body.asset_ids))
    return {"dismissed": len(body.asset_ids)}
