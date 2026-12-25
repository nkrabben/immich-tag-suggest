"""Other Immich servers to search (Settings → Other servers)."""

from __future__ import annotations

from contextlib import contextmanager

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..immich_db import SchemaError
from ..servers import Check, short, withdraw
from ..state import Server, Suggestion
from .connection import URL, media_mounts
from .context import Ctx, get_ctx

router = APIRouter(prefix="/api")


class ServerIn(BaseModel):
    """Only the fields sent change. Secrets left out keep their value."""

    name: str | None = Field(default=None, min_length=1, max_length=60)
    enabled: bool | None = None
    db_host: str | None = Field(default=None, min_length=1, max_length=255)
    db_port: int | None = Field(default=None, ge=1, le=65535)
    db_name: str | None = Field(default=None, min_length=1, max_length=63)
    db_user: str | None = Field(default=None, min_length=1, max_length=63)
    db_password: str | None = Field(default=None, max_length=500)
    public_url: str | None = Field(default=None, pattern=URL, max_length=500)
    immich_url: str | None = Field(default=None, pattern=URL, max_length=500)
    api_key: str | None = Field(default=None, max_length=500)
    media_path: str | None = Field(default=None, max_length=500)
    model_confirmed: bool | None = None


def _json(sv: Server, pending: int) -> dict:
    return {"id": sv.id, "name": sv.name, "enabled": sv.enabled, "db_host": sv.db_host, "db_port": sv.db_port,
            "db_name": sv.db_name, "db_user": sv.db_user, "db_password_set": bool(sv.db_password),
            "public_url": sv.public_url, "immich_url": sv.immich_url, "api_key_set": bool(sv.api_key),
            "media_path": sv.media_path, "model_confirmed": sv.model_confirmed, "last_check": sv.last_check,
            "pending": pending}


def _pending(s, sid: int) -> int:
    return s.scalar(select(func.count()).select_from(Suggestion).where(
        Suggestion.status == "pending", Suggestion.asset_id.like(f"{sid}:%"))) or 0


def _get(s, sid: int) -> Server:
    sv = s.get(Server, sid)
    if sv is None:
        raise HTTPException(404, "no such server")
    return sv


@contextmanager
def _no_run(ctx: Ctx):
    """Servers don't change under a run that is reading them."""
    if not ctx.runner.lock.acquire(blocking=False):
        raise HTTPException(409, "A run is in progress: try again when it's done")
    try:
        yield
    finally:
        ctx.runner.lock.release()


def _apply(ctx: Ctx, s, sv: Server, body: ServerIn) -> None:
    sent = body.model_dump(exclude_unset=True)
    if None in sent.values():
        raise HTTPException(422, "null isn't a value here: leave the field out instead")
    for f in ("public_url", "immich_url"):
        if f in sent:
            sent[f] = sent[f].rstrip("/")
    if sent.get("media_path") and sent["media_path"] not in media_mounts(ctx):
        raise HTTPException(422, "not one of the mounted media folders")
    if "name" in sent:
        sent["name"] = sent["name"].strip()
        clash = s.scalar(select(Server.id).where(Server.name == sent["name"]))
        if not sent["name"] or (clash is not None and clash != sv.id):
            raise HTTPException(422, "Choose a name no other server has")
    # As for the main connection: a stored secret never goes to a new address.
    if any(f in sent and sent[f] != getattr(sv, f) for f in ("db_host", "db_port")) \
            and sv.db_password and "db_password" not in sent:
        raise HTTPException(422, "Enter the database password again: it was saved for a different address")
    if sent.get("immich_url", sv.immich_url) != sv.immich_url and sv.api_key and "api_key" not in sent:
        raise HTTPException(422, "Enter the API key again: it was saved for a different address")
    for f, v in sent.items():
        setattr(sv, f, v)


def _check(ctx: Ctx, sv: Server) -> dict:
    try:
        with ctx.provider.db() as home:
            return ctx.servers.check(sv, home).as_dict()
    except (PoolTimeout, SchemaError, psycopg.Error) as e:
        return Check(False, f"Your main server's database isn't available to compare with: {short(e)}").as_dict()


def _checked(ctx: Ctx, sv: Server) -> dict:
    """Check a saved server and store the result. The network part runs outside
    any transaction, so it never blocks the app's other writes."""
    chk = _check(ctx, sv)
    with ctx.sessions.begin() as s:
        row = _get(s, sv.id)
        row.last_check = chk
        return _json(row, _pending(s, sv.id))


@router.get("/servers")
def list_servers(ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions() as s:
        return {"servers": [_json(sv, _pending(s, sv.id)) for sv in s.scalars(select(Server).order_by(Server.name))],
                "mounts": media_mounts(ctx)}


@router.post("/servers", status_code=201)
def add_server(body: ServerIn, ctx: Ctx = Depends(get_ctx)) -> dict:
    if not body.name or not body.db_host:
        raise HTTPException(422, "A server needs a name and a database host")
    with _no_run(ctx), ctx.sessions.begin() as s:
        # Defaults spelled out: _apply compares with them before the row is stored.
        sv = Server(name="", enabled=True, db_host="", db_port=5432, db_name="immich", db_user="tag_suggester",
                    db_password="", public_url="", immich_url="", api_key="", media_path="", model_confirmed=False)
        _apply(ctx, s, sv, body)
        s.add(sv)
    return _checked(ctx, sv)


@router.patch("/servers/{sid}")
def edit_server(sid: int, body: ServerIn, ctx: Ctx = Depends(get_ctx)) -> dict:
    with _no_run(ctx), ctx.sessions.begin() as s:
        sv = _get(s, sid)
        was = sv.enabled
        _apply(ctx, s, sv, body)
        if was and not sv.enabled:
            withdraw(s, sid)
            ctx.servers.forget(sid)
    return _checked(ctx, sv) if sv.enabled else _json(sv, 0)


@router.post("/servers/{sid}/test")
def test_server(sid: int, ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions() as s:
        sv = _get(s, sid)
    return _checked(ctx, sv)


@router.delete("/servers/{sid}", status_code=204)
def delete_server(sid: int, ctx: Ctx = Depends(get_ctx)) -> None:
    with _no_run(ctx), ctx.sessions.begin() as s:
        sv = _get(s, sid)
        withdraw(s, sid)
        s.delete(sv)
    ctx.servers.forget(sid)
