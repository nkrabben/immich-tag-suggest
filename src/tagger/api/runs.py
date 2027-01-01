"""Status (dashboard) and runs (spec §7)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..runner import RunInProgress, counts_by_status
from ..state import DiscoveredTag, PendingWrite, Run, RunTagStat, Server, TrackedTag, get_setting
from .context import Ctx, get_ctx

router = APIRouter(prefix="/api")


def run_json(r: Run) -> dict:
    dur = (r.finished_at - r.started_at).total_seconds() if r.finished_at else None
    return {
        "id": r.id, "trigger": r.trigger, "full": r.full, "status": r.status, "tag_ids": r.tag_ids,
        "started_at": r.started_at.isoformat() + "Z", "finished_at": r.finished_at.isoformat() + "Z" if r.finished_at else None,
        "duration_s": dur, "assets_scanned": r.assets_scanned, "suggestions_created": r.suggestions_created,
        "error_text": r.error_text, "clip_dim": r.clip_dim, "model_fingerprint": r.model_fingerprint,
        "immich_version": r.immich_version,
    }


def _names(r: Run, names: dict[int, str]) -> list[str] | None:
    """Names of the tags a run covered; None = all enabled tags."""
    return None if r.tag_ids is None else [names.get(i, f"#{i}") for i in r.tag_ids]


def tag_counts(c: dict[str, int]) -> dict:
    acc, rej = c.get("accepted", 0), c.get("rejected", 0)
    return {"pending": c.get("pending", 0), "accepted": acc, "rejected": rej,
            "accept_rate": acc / (acc + rej) if acc + rej else None}


@router.get("/status")
def status(ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions() as s:
        last = s.scalar(select(Run).where(Run.status != "running").order_by(Run.id.desc()).limit(1))
        counts = counts_by_status(s)
        tags = list(s.scalars(select(TrackedTag).where(TrackedTag.status != "untracked").order_by(TrackedTag.name)))
        queued = s.scalar(select(func.count()).select_from(PendingWrite).where(PendingWrite.status == "queued")) or 0
        new_tags = s.scalar(select(func.count()).select_from(DiscoveredTag).where(DiscoveredTag.status == "new")) or 0
        dry = ctx.writer.dry_run(s)

        banners = []
        if err := get_setting(s, "schema_error"):
            banners.append({"kind": "error", "id": "schema", "message": err})
        if err := get_setting(s, "backup_error"):
            banners.append({"kind": "error", "id": "backup", "message": f"No snapshot of this app's database today: {err}"})
        if at := get_setting(s, "banner_model_changed_at"):
            banners.append({"kind": "warning", "id": "model_changed",
                            "message": f"Immich's CLIP model changed ({at[:16]}): suggestions were reset and a full rescan ran."})
        if get_setting(s, "embeddings_regenerating"):
            banners.append({"kind": "warning", "id": "regenerating",
                            "message": "Immich is regenerating embeddings: scoring is paused until it finishes."})
        for sv in s.scalars(select(Server).where(Server.enabled).order_by(Server.name)):
            if sv.last_check and not sv.last_check["ok"]:
                banners.append({"kind": "warning", "id": f"server:{sv.id}",
                                "message": f"Server “{sv.name}” isn't being searched. {sv.last_check['message']}"})
        if dry:
            banners.append({"kind": "info", "id": "dry_run",
                            "message": f"Dry run: {queued} change{'s' if queued != 1 else ''} not applied to Immich"})
        for t in tags:
            if t.status == "missing_in_immich":
                banners.append({"kind": "warning", "id": f"missing:{t.id}",
                                "message": f"Tracked tag “{t.name}” no longer exists in Immich."})

        per_tag = [{"id": t.id, "name": t.name, "enabled": t.enabled, "status": t.status, "scheduled": t.scheduled,
                    **tag_counts(counts.get(t.id, {}))} for t in tags]
        return {
            "last_run": run_json(last) if last else None,
            "running_run_id": ctx.runner.current_run_id,
            "next_run": nr.isoformat() if (nr := ctx.scheduler.next_run()) else None,
            "nightly_tags": sum(t.scheduled and t.enabled and t.status == "active" for t in tags),
            "pending_total": sum(t["pending"] for t in per_tag),
            "new_tags": new_tags,
            "similar": get_setting(s, "similar"),  # None = never checked
            "mistakes": sum(m.values()) if (m := get_setting(s, "mistakes")) is not None else None,  # None = never checked
            "tags": per_tag,
            "dry_run": {"on": dry, "forced": ctx.cfg.dry_run_forced, "queued": queued},
            "banners": banners,
        }


class StartRun(BaseModel):
    full: bool = False
    tag_ids: list[int] | None = Field(default=None, min_length=1)  # None = all enabled tags


@router.post("/runs", status_code=202)
def start_run(body: StartRun, ctx: Ctx = Depends(get_ctx)) -> dict:
    if body.tag_ids is not None:
        with ctx.sessions() as s:
            for tid in body.tag_ids:
                t = s.get(TrackedTag, tid)
                if t is None or t.status == "untracked":
                    raise HTTPException(404, f"no such tracked tag: {tid}")
                if not t.enabled or t.status != "active":
                    raise HTTPException(409, f"“{t.name}” is disabled or missing in Immich")
    try:
        rid = ctx.runner.start_background("manual", body.full, body.tag_ids)
    except RunInProgress:
        raise HTTPException(409, "a run is already in progress")
    return {"id": rid}


@router.get("/runs")
def list_runs(limit: int = 50, before: int | None = None, ctx: Ctx = Depends(get_ctx)) -> dict:
    limit = max(1, min(limit, 200))
    with ctx.sessions() as s:
        q = select(Run).order_by(Run.id.desc()).limit(limit + 1)
        if before:
            q = q.where(Run.id < before)
        rows = list(s.scalars(q))
        more = len(rows) > limit
        rows = rows[:limit]
        names = dict(s.execute(select(TrackedTag.id, TrackedTag.name)).all())
        return {"items": [{**run_json(r), "tag_names": _names(r, names)} for r in rows],
                "next": rows[-1].id if more else None}


@router.get("/runs/{run_id}")
def get_run(run_id: int, ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions() as s:
        r = s.get(Run, run_id)
        if r is None:
            raise HTTPException(404, "no such run")
        names = dict(s.execute(select(TrackedTag.id, TrackedTag.name)).all())
        stats = s.scalars(select(RunTagStat).where(RunTagStat.run_id == run_id).order_by(RunTagStat.id))
        return {**run_json(r), "tag_names": _names(r, names), "tags": [
            {"tracked_tag_id": st.tracked_tag_id, "name": names.get(st.tracked_tag_id), "method": st.method,
             "positives": st.positives, "negatives": st.negatives, "scored": st.scored, "suggested": st.suggested,
             "threshold_used": st.threshold_used, "cv_recall": st.cv_recall, "duration_ms": st.duration_ms,
             "full_pass": st.full_pass, "capped": st.capped, "error_text": st.error_text}
            for st in stats]}
