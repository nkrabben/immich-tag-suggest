"""Tracked tags, discovered tags, the owner's Immich tags, matches export (spec §7)."""

from __future__ import annotations

import csv
import io
import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import quality
from ..runner import counts_by_status, track_tag, untrack_tag
from ..servers import split_key
from ..state import DiscoveredTag, PendingWrite, RunTagStat, Server, Suggestion, TrackedTag, get_setting
from ..writes import split_new_tag
from .context import Ctx, get_ctx
from .runs import tag_counts

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")

METHODS = ("auto", "centroid", "logreg")


def tag_json(t: TrackedTag, counts: dict, stat: RunTagStat | None) -> dict:
    return {
        "id": t.id, "immich_tag_id": t.immich_tag_id, "name": t.name, "enabled": t.enabled,
        "status": t.status, "method": t.method, "threshold": t.threshold,
        "max_suggestions_per_run": t.max_suggestions_per_run, "include_descendants": t.include_descendants,
        "scheduled": t.scheduled,
        "positive_count": t.positive_count, "negative_count": t.negative_count,
        "last_trained_at": t.last_trained_at.isoformat() + "Z" if t.last_trained_at else None,
        "last_run": {"method": stat.method, "threshold_used": stat.threshold_used, "cv_recall": stat.cv_recall,
                     "error_text": stat.error_text} if stat else None,
        **tag_counts(counts.get(t.id, {})),
    }


def _get_tag(s, tag_id: int) -> TrackedTag:
    t = s.get(TrackedTag, tag_id)
    if t is None or t.status == "untracked":
        raise HTTPException(404, "no such tracked tag")
    return t


def _last_stat(s, tag_id: int) -> RunTagStat | None:
    return s.scalars(select(RunTagStat).where(RunTagStat.tracked_tag_id == tag_id)
                     .order_by(RunTagStat.id.desc()).limit(1)).first()


@router.get("/tags")
def list_tags(ctx: Ctx = Depends(get_ctx)) -> list[dict]:
    with ctx.sessions() as s:
        counts = counts_by_status(s)
        tags = s.scalars(select(TrackedTag).where(TrackedTag.status != "untracked").order_by(TrackedTag.name))
        return [tag_json(t, counts, _last_stat(s, t.id)) for t in tags]


@router.get("/tags/tree")
def tree(ctx: Ctx = Depends(get_ctx)) -> list[dict]:
    """Every Immich tag of the owner's, with its tracking state."""
    with ctx.sessions.begin() as s:
        owner = ctx.tag_owner(s)
        counts = counts_by_status(s)
        tracked = {t.immich_tag_id: tag_json(t, counts, _last_stat(s, t.id))
                   for t in s.scalars(select(TrackedTag).where(TrackedTag.status == "active"))}
        found = dict(s.execute(select(DiscoveredTag.immich_tag_id, DiscoveredTag.status)).all())
        sort = get_setting(s, "sort") or {}
        # About to be put on a photo, or to get a new tag inside.
        queued = {new[0] if (new := split_new_tag(t)) else t for t in s.scalars(
            select(PendingWrite.immich_tag_id).where(PendingWrite.status == "queued", PendingWrite.kind == "tag_add"))}
    with ctx.provider.db() as db:
        tags = db.owner_tags(owner)
        unused = db.unused_tags(owner)
    live = {t.id: t for t in tags}
    for q in queued:
        while q in live:
            unused.discard(q)
            q = live[q].parent_id
    sorting = {sort.get("tag_id"), *sort.get("category_ids", [])}

    def short(t) -> str:
        return t.value.removeprefix(live[t.parent_id].value + "/") if t.parent_id in live else t.value

    return [{"id": t.id, "name": t.value, "short": short(t), "parent_id": t.parent_id if t.parent_id in live else None,
             "photo_count": t.photo_count, "tracked": tracked.get(t.id),
             "discovered": found.get(t.id), "unused": t.id in unused, "in_sorting": t.id in sorting,
             "immich_url": f"{ctx.cfg.public_url}/tags?path={quote(t.value, safe='')}"} for t in tags]


class Track(BaseModel):
    immich_tag_id: str


def _owner_tag(ctx: Ctx, s, immich_tag_id: str):
    """The tag owner's live tag (never */suggested, never another user's)."""
    owner = ctx.tag_owner(s)
    with ctx.provider.db() as db:
        found = next((t for t in db.owner_tags(owner) if t.id == immich_tag_id), None)
    if found is None:
        raise HTTPException(404, "not one of the tag owner's tags")
    return found


@router.post("/tags", status_code=201)
def track(body: Track, ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions.begin() as s:
        found = _owner_tag(ctx, s, body.immich_tag_id)
        t = track_tag(s, found.id, found.value)
        return tag_json(t, {}, None)


class Patch(BaseModel):
    enabled: bool | None = None
    method: str | None = None
    threshold: float | None = Field(default=None, ge=-1, le=1)  # explicit null = auto
    max_suggestions_per_run: int | None = Field(default=None, ge=1, le=5000)
    include_descendants: bool | None = None
    scheduled: bool | None = None


@router.patch("/tags/{tag_id}")
def patch_tag(tag_id: int, body: Patch, ctx: Ctx = Depends(get_ctx)) -> dict:
    sent = body.model_fields_set
    with ctx.sessions.begin() as s:
        t = _get_tag(s, tag_id)
        if "method" in sent:
            if body.method not in METHODS:
                raise HTTPException(422, f"method must be one of {', '.join(METHODS)}")
            t.method = body.method
        if "threshold" in sent:
            t.threshold = body.threshold
        for f in ("enabled", "max_suggestions_per_run", "include_descendants", "scheduled"):
            if f in sent:
                if getattr(body, f) is None:
                    raise HTTPException(422, f"{f} can't be null")
                setattr(t, f, getattr(body, f))
        if sent & {"method", "threshold", "include_descendants"}:
            # The model changed, so earlier "below threshold" verdicts are stale:
            # give this tag a full pass next run.
            t.last_scored_seen_at = None
        if t.enabled and t.status == "missing_in_immich":
            raise HTTPException(409, "tag no longer exists in Immich")
        return tag_json(t, counts_by_status(s), _last_stat(s, t.id))


@router.delete("/tags/{tag_id}", status_code=204)
def untrack(tag_id: int, ctx: Ctx = Depends(get_ctx)) -> None:
    with ctx.sessions.begin() as s:
        untrack_tag(ctx.runner, s, _get_tag(s, tag_id))


# ---- discovered tags --------------------------------------------------------------

@router.get("/discovered-tags")
def discovered(status: str = "new", ctx: Ctx = Depends(get_ctx)) -> list[dict]:
    if status not in ("new", "ignored"):
        raise HTTPException(422, "status must be new or ignored")
    with ctx.sessions() as s:
        rows = s.scalars(select(DiscoveredTag).where(DiscoveredTag.status == status).order_by(DiscoveredTag.name))
        return [{"immich_tag_id": d.immich_tag_id, "name": d.name, "photo_count": d.photo_count,
                 "first_seen_at": d.first_seen_at.isoformat() + "Z", "status": d.status} for d in rows]


@router.post("/discovered-tags/{immich_tag_id}/track", status_code=201)
def track_discovered(immich_tag_id: str, ctx: Ctx = Depends(get_ctx)) -> dict:
    return track(Track(immich_tag_id=immich_tag_id), ctx)


@router.post("/discovered-tags/{immich_tag_id}/ignore")
def ignore_discovered(immich_tag_id: str, ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions.begin() as s:
        d = s.get(DiscoveredTag, immich_tag_id)
        if d is None or d.status == "tracked":
            raise HTTPException(404, "no such discovered tag")
        d.status = "ignored"
        return {"ok": True}


@router.get("/immich-tags")
def immich_tags(q: str = "", ctx: Ctx = Depends(get_ctx)) -> list[dict]:
    """The tag owner's Immich tags, for the "Add tag" search."""
    with ctx.sessions.begin() as s:
        owner = ctx.tag_owner(s)
        tracked = set(s.scalars(select(TrackedTag.immich_tag_id).where(TrackedTag.status != "untracked")))
    with ctx.provider.db() as db:
        tags = db.owner_tags(owner)
    ql = q.lower()
    return [{"immich_tag_id": t.id, "name": t.value, "photo_count": t.photo_count, "tracked": t.id in tracked}
            for t in tags if ql in t.value.lower()][:200]


# ---- how good the suggestions are -------------------------------------------------

@router.get("/tags/{tag_id}/quality")
def tag_quality(tag_id: int, ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions() as s:
        t = _get_tag(s, tag_id)
        return {"months": quality.by_month(s, t), "advice": quality.advice(s, t)}


# ---- export -----------------------------------------------------------------------

def original_paths(ctx: Ctx, servers: dict[int, Server], keys: list[str]) -> dict[str, str]:
    by_server: dict[int | None, dict[str, str]] = {}
    for k in keys:
        sid, aid = split_key(k)
        by_server.setdefault(sid, {})[aid] = k
    out: dict[str, str] = {}
    for sid, ids in by_server.items():
        if sid is not None and sid not in servers:
            continue
        try:
            with (ctx.provider if sid is None else ctx.servers.provider(servers[sid])).db() as db:
                out.update({ids[a]: p for a, p in db.original_paths(list(ids)).items()})
        except Exception as e:
            if sid is None:
                raise
            log.warning("export: no paths from server %s: %s", servers[sid].name, e)  # rows still export
    return out


@router.get("/tags/{tag_id}/matches.csv")
def matches_csv(tag_id: int, ctx: Ctx = Depends(get_ctx)) -> Response:
    with ctx.sessions() as s:
        t = s.get(TrackedTag, tag_id)
        if t is None:
            raise HTTPException(404, "no such tag")
        rows = list(s.scalars(select(Suggestion).where(Suggestion.tracked_tag_id == tag_id,
                                                         Suggestion.status == "accepted")
                              .order_by(Suggestion.decided_at)))
        users = ctx.users(s)
        name = t.name
        servers = {sv.id: sv for sv in s.scalars(select(Server))}
    paths = original_paths(ctx, servers, [r.asset_id for r in rows])
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["asset_id", "owner_id", "owner_name", "original_path", "score", "decided_at", "server"])
    for r in rows:
        sid, aid = split_key(r.asset_id)
        server = "" if sid is None else servers[sid].name if sid in servers else "(removed)"
        w.writerow([aid, split_key(r.owner_id)[1], users.get(r.owner_id, ""), paths.get(r.asset_id, ""),
                    f"{r.score:.4f}", r.decided_at.isoformat() + "Z" if r.decided_at else "", server])
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{safe}-matches.csv"'})
