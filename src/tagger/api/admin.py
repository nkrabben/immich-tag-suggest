"""Dry-run queue and settings (spec §7)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from .. import scheduler as sched
from ..state import DiscoveredTag, PendingWrite, TrackedTag, all_settings, get_setting, set_setting
from ..writes import SafetyError
from .context import Ctx, get_ctx

router = APIRouter(prefix="/api")

# Settings the UI may see. Internal bookkeeping (fingerprints, owner id,
# cached user list) stays server-side.
PUBLIC_SETTINGS = ("schedule_cron", "timezone", "show_suggested_in_immich", "auto_track_min_photos", "dry_run", "exclude_tags",
                   "skip_locked", "backup_keep")


@router.get("/pending-writes")
def pending_writes(status: str = "queued", limit: int = 200, before: int | None = None,
                   ctx: Ctx = Depends(get_ctx)) -> dict:
    limit = max(1, min(limit, 1000))
    with ctx.sessions() as s:
        q = select(PendingWrite).where(PendingWrite.status == status).order_by(PendingWrite.id.desc()).limit(limit + 1)
        if before:
            q = q.where(PendingWrite.id < before)
        rows = list(s.scalars(q))
        more = len(rows) > limit
        rows = rows[:limit]
        total = s.scalar(select(func.count()).select_from(PendingWrite).where(PendingWrite.status == status))
        names = {**dict(s.execute(select(DiscoveredTag.immich_tag_id, DiscoveredTag.name)).all()),
                 **dict(s.execute(select(TrackedTag.immich_tag_id, TrackedTag.name)).all()),
                 **{k: f"{v}/suggested" for k, v in s.execute(
                     select(TrackedTag.suggested_tag_id, TrackedTag.name)).all() if k}}
        return {
            "total": total,
            "items": [{"id": r.id, "kind": r.kind, "immich_tag_id": r.immich_tag_id,
                       "tag_name": names.get(r.immich_tag_id) or _placeholder_name(s, r.immich_tag_id),
                       "asset_id": r.asset_id, "status": r.status, "created_at": r.created_at.isoformat() + "Z",
                       "error_text": r.error_text} for r in rows],
            "next": rows[-1].id if more else None,
        }


def _placeholder_name(s, tag_id: str) -> str | None:
    from ..writes import PLACEHOLDER_PREFIX, split_new_tag

    if new := split_new_tag(tag_id):
        parent = s.get(DiscoveredTag, new[0])
        return f"{parent.name + '/' if parent else ''}{new[1]} (new)"
    if tag_id.startswith(PLACEHOLDER_PREFIX):
        t = s.get(TrackedTag, int(tag_id.removeprefix(PLACEHOLDER_PREFIX)))
        return f"{t.name}/suggested (not created yet)" if t else None
    return None


@router.post("/pending-writes/apply")
def apply(ctx: Ctx = Depends(get_ctx)) -> dict:
    try:
        with ctx.sessions.begin() as s:
            return ctx.writer.apply_queue(s)
    except SafetyError as e:
        raise HTTPException(409, str(e))


@router.post("/pending-writes/discard")
def discard(ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions.begin() as s:
        return {"discarded": ctx.writer.discard_queue(s)}


@router.get("/settings")
def get_settings(ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions() as s:
        st = all_settings(s)
        out = {k: st.get(k) for k in PUBLIC_SETTINGS}
        out["dry_run"] = ctx.writer.dry_run(s)
    c = ctx.cfg
    out["env"] = {"dry_run_forced": c.dry_run_forced, "immich_url": c.immich_url,
                  "immich_public_url": c.public_url, "api_key_set": bool(c.immich_api_key)}
    return out


class SettingsIn(BaseModel):
    schedule_cron: str | None = None
    timezone: str | None = None  # explicit null = the container's TZ
    show_suggested_in_immich: bool | None = None
    auto_track_min_photos: int | None = Field(default=None, ge=1)  # explicit null = off
    dry_run: bool | None = None
    # Immich tag ids (the tag owner's); photos with these tags are skipped everywhere.
    exclude_tag_ids: list[str] | None = Field(default=None, max_length=200)
    skip_locked: bool | None = None  # the same for photos in the locked folder
    backup_keep: int | None = Field(default=None, ge=0, le=365)  # daily snapshots; 0 = none
    # Required when turning dry run off with changes queued (spec §3).
    queued_writes: Literal["apply", "discard"] | None = None


@router.put("/settings")
def put_settings(body: SettingsIn, ctx: Ctx = Depends(get_ctx)) -> dict:
    sent = body.model_fields_set
    for f in ("schedule_cron", "show_suggested_in_immich", "dry_run", "exclude_tag_ids", "skip_locked", "backup_keep"):
        if f in sent and getattr(body, f) is None:
            raise HTTPException(422, f"{f} can't be null")
    if "schedule_cron" in sent:
        try:
            sched.trigger(body.schedule_cron)  # type: ignore[arg-type]
        except ValueError as e:
            raise HTTPException(422, str(e))
    if "timezone" in sent:
        try:
            sched.zone(body.timezone)
        except ValueError as e:
            raise HTTPException(422, str(e))

    result: dict = {}
    try:
        with ctx.sessions.begin() as s:
            if "schedule_cron" in sent:
                set_setting(s, "schedule_cron", body.schedule_cron.strip())  # type: ignore[union-attr]
            if "timezone" in sent:
                set_setting(s, "timezone", body.timezone or None)
            if "show_suggested_in_immich" in sent:
                set_setting(s, "show_suggested_in_immich", body.show_suggested_in_immich)
            if "auto_track_min_photos" in sent:
                set_setting(s, "auto_track_min_photos", body.auto_track_min_photos)
            if "backup_keep" in sent:
                set_setting(s, "backup_keep", body.backup_keep)
            if "skip_locked" in sent:
                if get_setting(s, "skip_locked") and not body.skip_locked:
                    s.execute(update(TrackedTag).values(last_scored_seen_at=None))  # re-check them next run
                set_setting(s, "skip_locked", body.skip_locked)
                s.flush()
                result["expired"] = _expire_skipped(ctx, s)
            if "exclude_tag_ids" in sent:
                result["expired"] = _set_excluded(ctx, s, body.exclude_tag_ids or [])
            if "dry_run" in sent:
                if body.dry_run is False and ctx.cfg.dry_run_forced:
                    raise HTTPException(409, "Dry run is forced on by DRY_RUN=true in .env")
                was = ctx.writer.dry_run(s)
                set_setting(s, "dry_run", body.dry_run)
                s.flush()  # writer.dry_run() and apply_queue() read it back
                if was and body.dry_run is False:
                    queued = len(ctx.writer.queued(s))
                    if queued and body.queued_writes is None:
                        raise HTTPException(409, f"{queued} queued changes: choose apply or discard")
                    if body.queued_writes == "apply":
                        result["applied"] = ctx.writer.apply_queue(s)
                    elif body.queued_writes == "discard":
                        result["discarded"] = ctx.writer.discard_queue(s)
    except SafetyError as e:
        raise HTTPException(409, str(e))
    if sent & {"schedule_cron", "timezone"}:
        with ctx.sessions() as s:
            ctx.scheduler.reschedule(get_setting(s, "schedule_cron"), get_setting(s, "timezone"))
    return {**get_settings(ctx), **result}


def _set_excluded(ctx: Ctx, s, ids: list[str]) -> int:
    """Save the exclude list; expire pending suggestions it now covers. Returns how many."""
    owner = ctx.tag_owner(s)
    with ctx.provider.db() as db:
        # Only the tag owner's own tags (never */suggested), which also checks the ids.
        live = {t.id: t.value for t in db.owner_tags(owner)}
        unknown = [i for i in ids if i not in live]
        if unknown:
            raise HTTPException(422, f"not one of your Immich tags: {unknown[0]}")
        before = {t["id"] for t in get_setting(s, "exclude_tags") or []}
        set_setting(s, "exclude_tags", [{"id": i, "name": live[i]} for i in dict.fromkeys(ids)])
        s.flush()
        if before - set(ids):
            # Photos that were held back may match now: re-check old photos next run.
            s.execute(update(TrackedTag).values(last_scored_seen_at=None))
    return _expire_skipped(ctx, s)


def _expire_skipped(ctx: Ctx, s) -> int:
    with ctx.provider.db() as db:
        return ctx.runner.expire_excluded(s, ctx.runner.excluded_assets(s, db, ctx.tag_owner(s)))


@router.get("/settings/cron-preview")
def cron_preview(expr: str, ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions() as s:
        tz = get_setting(s, "timezone")
    try:
        nxt = sched.next_times(expr, tz=sched.zone(tz))
    except ValueError as e:
        return {"valid": False, "error": str(e), "description": None, "next": []}
    return {"valid": True, "error": None, "description": sched.describe(expr), "next": [t.isoformat() for t in nxt]}
