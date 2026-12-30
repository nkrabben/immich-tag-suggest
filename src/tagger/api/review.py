"""Suggestions, decide/undo and thumbnails (spec §7)."""

from __future__ import annotations

import logging
import mimetypes
from pathlib import Path

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select

from .. import review
from ..immich_api import ImmichAPI, ImmichError
from ..immich_db import Provider, SchemaError, is_valid_uuid
from ..servers import split_key
from ..state import RemoteVideo, Server, Suggestion, TrackedTag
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

        servers = {sv.id: sv for sv in s.scalars(select(Server))}
        keys = [r.asset_id for r in rows]
        videos = set(s.scalars(select(RemoteVideo.asset_id).where(RemoteVideo.asset_id.in_(keys))))
        with ctx.provider.db() as db:
            videos |= db.videos([k for k in keys if split_key(k)[0] is None])

        def server_name(key: str) -> str | None:
            sid = split_key(key)[0]
            return None if sid is None else servers[sid].name if sid in servers else "removed server"

        def immich_url(r: Suggestion) -> str | None:
            sid, aid = split_key(r.asset_id)
            if sid is None:
                # Other users' photos won't open for the tag owner (spec §3).
                return f"{ctx.cfg.public_url}/photos/{aid}" if r.writable else None
            url = servers[sid].public_url if sid in servers else ""
            return f"{url}/photos/{aid}" if url else None

        def owner_name(o: str) -> str:
            name, server = users.get(o, "Unknown user"), server_name(o)
            return f"{name} · {server}" if server else name

        return {
            "tag": {"id": tag.id, "name": tag.name},
            "items": [{
                "id": r.id, "asset_id": r.asset_id, "owner_id": r.owner_id,
                "owner_name": owner_name(r.owner_id), "server": server_name(r.asset_id), "writable": r.writable,
                "score": r.score, "status": r.status,
                "thumb": f"/api/thumb/{r.asset_id}",
                "immich_url": immich_url(r), "video": r.asset_id in videos,
            } for r in rows],
            "next": f"{rows[-1].score!r}:{rows[-1].id}" if more else None,
            "counts": {k: counts.get(k, 0) for k in STATUSES},
            "owners": [{"id": o, "name": owner_name(o), "mine": o == me}
                       for o in sorted(owners, key=lambda o: (o != me, server_name(o) or "", owner_name(o)))],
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


class Clear(BaseModel):
    tag_id: int | None = None  # None = every tag


@router.post("/suggestions/clear")
def clear(body: Clear, ctx: Ctx = Depends(get_ctx)) -> dict:
    # A run would go on adding to the list, and move the tags' marks itself.
    if not ctx.runner.lock.acquire(blocking=False):
        raise HTTPException(409, "A run is in progress. Clear the list when it has finished.")
    try:
        with ctx.sessions.begin() as s:
            return review.clear(s, ctx.writer, body.tag_id)
    except SafetyError as e:
        raise HTTPException(409, str(e))
    except ImmichError as e:
        raise HTTPException(502, f"Immich: {e}")
    finally:
        ctx.runner.lock.release()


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

def map_media(prefix: str, media_path: Path, db_path: str) -> Path | None:
    """Map a DB path to a file under a read-only media mount, or None if it
    would land outside it (prefix mismatch, '..', symlinks out). Without a
    prefix, everything before /thumbs/ is taken as Immich's own root."""
    if prefix and db_path.startswith(prefix + "/"):
        rel = db_path[len(prefix) + 1:]
    else:
        head, sep, tail = db_path.partition("/thumbs/")
        if prefix or not sep:
            # Usual cause: the prefix doesn't match this Immich's layout. Say what to set.
            hint = f"; set the media prefix to {head} or leave it empty" if sep else ""
            log.warning("thumbnail path outside media prefix %r: %s%s", prefix, db_path, hint)
            return None
        rel = "thumbs/" + tail
    root = media_path.resolve()
    p = (root / rel).resolve()
    return p if p.is_relative_to(root) else None


def media_file(ctx: Ctx, db_path: str) -> Path | None:
    return map_media(ctx.cfg.media_prefix, ctx.cfg.media_path, db_path)


CACHE = {"Cache-Control": "private, max-age=86400"}


@router.get("/thumb/{asset_key}")
def thumb(asset_key: str, size: str = "thumbnail", ctx: Ctx = Depends(get_ctx)) -> Response:
    sid, asset_id = split_key(asset_key)
    if not is_valid_uuid(asset_id) or size not in SIZES:
        raise HTTPException(404, "not found")
    if sid is not None:
        return _server_thumb(ctx, sid, asset_id, size)
    owner, db_path = _thumb_row(ctx.provider, asset_id, size)
    if db_path:
        f = media_file(ctx, db_path)
        if f is None:
            raise HTTPException(403, "file is outside the media mount")
        if f.is_file():
            return FileResponse(f, headers=CACHE)
    # File missing on disk: the API can stand in, but only for the owner's photos.
    with ctx.sessions() as s:
        me = ctx.tag_owner(s)
    if owner != me:
        raise HTTPException(404, "thumbnail file missing")
    return _api_thumb(ctx.api, asset_id, size)


def _thumb_row(provider: Provider, asset_id: str, size: str) -> tuple[str | None, str | None]:
    with provider.db() as db:
        eligible, owner = db.asset_is_eligible(asset_id)
        if not eligible:  # hidden, trashed, deleted user, or unknown
            raise HTTPException(404, "not found")
        return owner, db.asset_file_path(asset_id, size)


def _api_thumb(api: ImmichAPI, asset_id: str, size: str) -> Response:
    try:
        data, ctype = api.thumbnail(asset_id, size)
    except ImmichError:
        raise HTTPException(404, "thumbnail unavailable")
    return Response(data, media_type=ctype, headers=CACHE)


def _server_thumb(ctx: Ctx, sid: int, asset_id: str, size: str) -> Response:
    """Another server's photo: its mounted thumbs folder if there is one, else
    its API (which only shows photos the key's user can see)."""
    with ctx.sessions() as s:
        sv = s.get(Server, sid)
    if sv is None:
        raise HTTPException(404, "not found")
    try:
        _, db_path = _thumb_row(ctx.servers.provider(sv), asset_id, size)
    except (psycopg.Error, SchemaError) as e:
        log.warning("thumbnail from server %s: %s", sv.name, e)
        raise HTTPException(404, "server not reachable")
    if db_path and sv.media_path:
        f = map_media("", Path(sv.media_path), db_path)
        if f and f.is_file():
            return FileResponse(f, headers=CACHE)
    api = ctx.servers.api(sv)
    if api is None:
        raise HTTPException(404, "no thumbnail source for this server")
    return _api_thumb(api, asset_id, size)
