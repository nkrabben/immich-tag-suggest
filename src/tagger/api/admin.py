"""Dry-run queue and settings (spec §7)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select

from ..state import PendingWrite, TrackedTag, all_settings
from ..writes import SafetyError
from .context import Ctx, get_ctx

router = APIRouter(prefix="/api")

# Settings the UI may see. Internal bookkeeping (fingerprints, owner id,
# cached user list) stays server-side.
PUBLIC_SETTINGS = ("schedule_cron", "show_suggested_in_immich", "auto_track_min_photos", "dry_run")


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
        names = {**dict(s.execute(select(TrackedTag.immich_tag_id, TrackedTag.name)).all()),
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
    from ..writes import PLACEHOLDER_PREFIX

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
                  "immich_public_url": c.immich_public_url, "api_key_set": bool(c.immich_api_key)}
    return out
