"""Suggestions, decide/undo and thumbnails (spec §7)."""

from __future__ import annotations

import logging
import mimetypes
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select

from .. import review
from ..immich_api import ImmichError
from ..immich_db import is_valid_uuid
from ..state import Suggestion, TrackedTag
from ..writes import SafetyError
from .context import Ctx, get_ctx

log = logging.getLogger(__name__)

# Immich can write thumbnails as JPEG XL, WebP or AVIF. Slim images have no
# /etc/mime.types, and without it Python doesn't know these, so FileResponse
# would send text/plain.
for _ext, _type in ((".jxl", "image/jxl"), (".webp", "image/webp"), (".avif", "image/avif")):
    mimetypes.add_type(_type, _ext)
router = APIRouter(prefix="/api")

STATUSES = ("pending", "accepted", "rejected", "expired")
SIZES = ("thumbnail", "preview")


def _cursor(c: str) -> tuple[float, int]:
    try:
        score, sid = c.split(":")
        return float(score), int(sid)
    except ValueError:
        raise HTTPException(422, "bad cursor")


@router.get("/tags/{tag_id}/suggestions")
def suggestions(tag_id: int, status: str = "pending", owner: str = "all", cursor: str | None = None,
                limit: int = 100, ctx: Ctx = Depends(get_ctx)) -> dict:
    if status not in STATUSES:
        raise HTTPException(422, f"status must be one of {', '.join(STATUSES)}")
    limit = max(1, min(limit, 500))
    with ctx.sessions.begin() as s:
        tag = s.get(TrackedTag, tag_id)
        if tag is None:
            raise HTTPException(404, "no such tag")
        me = ctx.tag_owner(s)
        users = ctx.users(s)

        owner_f = []
        if owner == "mine":
            owner_f = [Suggestion.owner_id == me]
        elif owner != "all":
            owner_f = [Suggestion.owner_id == owner]

        q = (select(Suggestion)
             .where(Suggestion.tracked_tag_id == tag_id, Suggestion.status == status, *owner_f)
             .order_by(Suggestion.score.desc(), Suggestion.id).limit(limit + 1))
        if cursor:
            cs, cid = _cursor(cursor)
            q = q.where(or_(Suggestion.score < cs, and_(Suggestion.score == cs, Suggestion.id > cid)))
        rows = list(s.scalars(q))
        more = len(rows) > limit
        rows = rows[:limit]

        counts = dict(s.execute(
            select(Suggestion.status, func.count()).where(Suggestion.tracked_tag_id == tag_id, *owner_f)
            .group_by(Suggestion.status)).all())
        # Owners that have suggestions for this tag, for the owner filter.
        owners = [o for (o,) in s.execute(select(Suggestion.owner_id).where(
            Suggestion.tracked_tag_id == tag_id).distinct())]

        base = ctx.cfg.immich_public_url
        return {
            "tag": {"id": tag.id, "name": tag.name},
            "items": [{
                "id": r.id, "asset_id": r.asset_id, "owner_id": r.owner_id,
                "owner_name": users.get(r.owner_id, "Unknown user"), "writable": r.writable,
                "score": r.score, "status": r.status,
                "thumb": f"/api/thumb/{r.asset_id}",
                # Other users' photos won't open for the tag owner (spec §3).
                "immich_url": f"{base}/photos/{r.asset_id}" if r.writable else None,
            } for r in rows],
            "next": f"{rows[-1].score!r}:{rows[-1].id}" if more else None,
            "counts": {k: counts.get(k, 0) for k in STATUSES},
            "owners": [{"id": o, "name": users.get(o, "Unknown user"), "mine": o == me}
                       for o in sorted(owners, key=lambda o: (o != me, users.get(o, "")))],
        }


class Decide(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=2000)
    decision: str


@router.post("/suggestions/decide")
def decide(body: Decide, ctx: Ctx = Depends(get_ctx)) -> dict:
    if body.decision not in ("accept", "reject"):
        raise HTTPException(422, "decision must be accept or reject")
    try:
        with ctx.sessions.begin() as s:
            return review.decide(s, ctx.writer, body.ids, body.decision)
    except SafetyError as e:
        # Nothing was committed: the decision and its writes go together.
        raise HTTPException(409, str(e))
    except ImmichError as e:
        raise HTTPException(502, f"Immich: {e}")


@router.post("/suggestions/undo")
def undo(ctx: Ctx = Depends(get_ctx)) -> dict:
    try:
        with ctx.sessions.begin() as s:
            return review.undo(s, ctx.writer)
    except review.UndoUnavailable as e:
        raise HTTPException(409, str(e))
    except SafetyError as e:
        raise HTTPException(409, str(e))


# ---- thumbnails -------------------------------------------------------------------

def media_file(ctx: Ctx, db_path: str) -> Path | None:
    """Map a DB path to a file under the read-only media mount, or None if it
    would land outside it (prefix mismatch, '..', symlinks out)."""
    prefix = ctx.cfg.media_prefix + "/"
    if not db_path.startswith(prefix):
        # Usual cause: the prefix doesn't match this Immich's layout. Say what to set.
        head, sep, _ = db_path.partition("/thumbs/")
        hint = f"; set IMMICH_MEDIA_PREFIX={head}" if sep else ""
        log.warning("thumbnail path outside IMMICH_MEDIA_PREFIX=%s: %s%s",
                    ctx.cfg.media_prefix, db_path, hint)
        return None
    root = ctx.cfg.media_path.resolve()
    p = (root / db_path[len(prefix):]).resolve()
    return p if p.is_relative_to(root) else None


@router.get("/thumb/{asset_id}")
def thumb(asset_id: str, size: str = "thumbnail", ctx: Ctx = Depends(get_ctx)) -> Response:
    if not is_valid_uuid(asset_id) or size not in SIZES:
        raise HTTPException(404, "not found")
    with ctx.provider.db() as db:
        eligible, owner = db.asset_is_eligible(asset_id)
        if not eligible:  # hidden, trashed, deleted user, or unknown
            raise HTTPException(404, "not found")
        db_path = db.asset_file_path(asset_id, size)
    cache = {"Cache-Control": "private, max-age=86400"}
    if db_path:
        f = media_file(ctx, db_path)
        if f is None:
            raise HTTPException(403, "file is outside the media mount")
        if f.is_file():
            return FileResponse(f, headers=cache)
    # File missing on disk: the API can stand in, but only for the owner's photos.
    with ctx.sessions() as s:
        me = ctx.tag_owner(s)
    if owner != me:
        raise HTTPException(404, "thumbnail file missing")
    try:
        data, ctype = ctx.api.thumbnail(asset_id, size)
    except ImmichError:
        raise HTTPException(404, "thumbnail unavailable")
    return Response(data, media_type=ctype, headers=cache)
