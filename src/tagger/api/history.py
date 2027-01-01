"""Change history, its export, and snapshots of the app's database."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select

from .. import backup, history
from ..immich_db import SchemaError
from ..review import UndoUnavailable
from ..state import Server, get_setting
from ..writes import SafetyError
from .context import Ctx, get_ctx
from .tags import original_paths

router = APIRouter(prefix="/api")


def _names(ctx: Ctx, s) -> dict[str, str]:
    """The history can be read while Immich is down; renamed tags then show an older name."""
    try:
        with ctx.provider.db() as db:
            return history.tag_names(s, db)
    except (psycopg.Error, SchemaError):
        return history.tag_names(s, None)


@router.get("/history")
def listing(tag: str | None = None, asset: str | None = None, before: int | None = None, limit: int = 30,
            ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions() as s:
        return history.listing(s, _names(ctx, s), tag, asset, before, max(1, min(limit, 100)))


@router.post("/history/{action_id}/revert")
def revert(action_id: int, ctx: Ctx = Depends(get_ctx)) -> dict:
    # A run or a move works with the tags this would change.
    if not ctx.runner.lock.acquire(blocking=False):
        raise HTTPException(409, "A run is in progress. Try again when it has finished.")
    try:
        with ctx.sessions.begin() as s:
            return history.revert(s, ctx.provider, ctx.writer, action_id)
    except (UndoUnavailable, SafetyError) as e:
        raise HTTPException(409, str(e))
    finally:
        ctx.runner.lock.release()


def _with_paths(ctx: Ctx, s, rows: Iterable[dict], key: str) -> list[dict]:
    rows = list(rows)
    servers = {sv.id: sv for sv in s.scalars(select(Server))}
    paths = original_paths(ctx, servers, list({r[key] for r in rows}))
    return [{**r, "original_path": paths.get(r[key])} for r in rows]


def _csv(rows: list[dict], columns: tuple[str, ...], name: str) -> Response:
    buf = io.StringIO()
    w = csv.DictWriter(buf, columns)
    w.writeheader()
    w.writerows(rows)
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})


@router.get("/export/changes.csv")
def changes_csv(ctx: Ctx = Depends(get_ctx)) -> Response:
    with ctx.sessions() as s:
        return _csv(_with_paths(ctx, s, history.changes(s, _names(ctx, s)), "photo_id"), history.CHANGES, "tag-changes")


@router.get("/export/decisions.csv")
def decisions_csv(ctx: Ctx = Depends(get_ctx)) -> Response:
    with ctx.sessions() as s:
        return _csv(_with_paths(ctx, s, history.decisions(s, _names(ctx, s)), "photo_key"), history.DECISIONS, "tag-decisions")


@router.get("/export/all.json")
def all_json(ctx: Ctx = Depends(get_ctx)) -> Response:
    with ctx.sessions() as s:
        names = _names(ctx, s)
        return JSONResponse({"made_at": history.made_at(), "immich_url": ctx.cfg.public_url, "tag_owner_id": get_setting(s, "tag_owner_id"),
                             "changes": _with_paths(ctx, s, history.changes(s, names), "photo_id"),
                             "decisions": _with_paths(ctx, s, history.decisions(s, names), "photo_key")},
                            headers={"Content-Disposition": 'attachment; filename="tagger-export.json"'})


# ---- snapshots ------------------------------------------------------------------
# Not downloadable: they hold the API key and passwords, which never go to a browser.


@router.get("/backups")
def backups(ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions() as s:
        keep, error = get_setting(s, "backup_keep"), get_setting(s, "backup_error")
    return {"folder": str(ctx.backup_dir), "keep": keep, "error": error,
            "items": [{"name": p.name, "bytes": p.stat().st_size} for p in backup.listing(ctx.backup_dir)]}


@router.post("/backups")
def backup_now(ctx: Ctx = Depends(get_ctx)) -> dict:
    if error := ctx.snapshot(again=True):
        raise HTTPException(500, error)
    return backups(ctx)
