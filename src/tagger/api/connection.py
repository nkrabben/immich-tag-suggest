"""Connection to the main Immich server, editable in the app (Settings →
Connection). Values from .env are the defaults; what's saved here wins."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

import httpx
import psycopg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, update

from ..config import EDITABLE, SECRETS, Config
from ..immich_api import ImmichAPI, ImmichError
from ..immich_db import ImmichDB, SchemaError, connect, discover_schema
from ..servers import short
from ..state import UNDERWAY, PendingWrite, Suggestion, TrackedTag, WriteCheck, get_setting, set_setting
from ..writes import remember_owner
from .context import Ctx, get_ctx

router = APIRouter(prefix="/api")

URL = r"^(https?://[^\s/]\S*)?$"
# A stored secret only ever goes to the address it was entered for. Otherwise
# anyone logged in could point the app at their own host and read it there.
BOUND_TO = {"immich_api_key": ("immich_url",), "db_password": ("db_host", "db_port")}
LABELS = {"immich_api_key": "the API key", "db_password": "the database password"}


class ConnectionIn(BaseModel):
    """Only the fields sent change; null = back to the .env value."""

    immich_url: str | None = Field(default=None, pattern=URL, max_length=500)
    immich_public_url: str | None = Field(default=None, pattern=URL, max_length=500)
    immich_api_key: str | None = Field(default=None, max_length=500)
    media_prefix: str | None = Field(default=None, max_length=500)
    db_host: str | None = Field(default=None, max_length=255)
    db_port: int | None = Field(default=None, ge=1, le=65535)
    db_name: str | None = Field(default=None, max_length=63)
    db_user: str | None = Field(default=None, max_length=63)
    db_password: str | None = Field(default=None, max_length=500)
    confirm_owner_change: bool = False


@dataclass
class Result:
    ok: bool
    message: str


def _merge(ctx: Ctx, body: ConnectionIn) -> dict:
    """The overrides as they would be after saving `body`."""
    with ctx.sessions() as s:
        over = dict(get_setting(s, "connection") or {})
    sent = body.model_fields_set & EDITABLE.keys()
    for f in sent:
        v = getattr(body, f)
        if v is None:
            over.pop(f, None)
            continue
        if isinstance(v, str):
            v = v.strip()
            if f in ("immich_url", "immich_public_url", "media_prefix"):
                v = v.rstrip("/")
        if v == "" and f in ("immich_url", "db_host", "db_name", "db_user"):
            raise HTTPException(422, f"{f} can't be empty")
        over[f] = v
    new = ctx.env_cfg.with_overrides(over)
    for secret, addr in BOUND_TO.items():
        moved = any(getattr(new, a) != getattr(ctx.cfg, a) for a in addr)
        from_env = all(getattr(new, a) == getattr(ctx.env_cfg, a) for a in addr) and secret not in over
        if moved and secret not in sent and getattr(new, secret) and not from_env:
            raise HTTPException(422, f"Enter {LABELS[secret]} again: it was saved for a different address")
    return over


def _check(ctx: Ctx, cfg: Config) -> tuple[dict, str | None]:
    """Try the settings. Returns ({immich, db} results, the API key's user id)."""
    owner = None
    api = ImmichAPI(cfg.immich_url, cfg.immich_api_key, client=ctx.api.client, retries=1)
    if not cfg.immich_api_key:
        im = Result(False, "No API key set.")
    else:
        try:
            me = api.me()
            owner = me["id"]
            im = Result(True, f"Immich {api.server_version()}, tags of {me.get('name') or me.get('email')}.")
            if api.smart_search_running() is None:
                im.message += (" This key can't see Immich's job queues (that takes an admin's key with job.read), "
                               "so runs don't pause while smart search is being redone.")
        except (ImmichError, httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, AttributeError) as e:
            im = Result(False, f"Can't use the Immich API: {short(e)}")
    try:
        conn = connect(cfg.db_conninfo)
        try:
            db = ImmichDB(conn, discover_schema(conn))
            res = Result(True, f"{db.embedded_count():,} photos with smart search data.")
            if owner and owner not in {u.id for u in db.users()}:
                res = Result(False, "The API key's user isn't in this database. Do both settings point at the same Immich?")
        finally:
            conn.close()
    except (SchemaError, psycopg.Error) as e:
        res = Result(False, f"Can't use the database: {short(e)}")
    return {"immich": asdict(im), "db": asdict(res)}, owner


def media_mounts(ctx: Ctx) -> list[str]:
    """Folders thumbnails may be read from: IMMICH_MEDIA_PATH and siblings whose
    name starts the same (/immich-media-cabin). Nothing else is ever served."""
    base = ctx.cfg.media_path
    return [str(p) for p in sorted(base.parent.glob(base.name + "*")) if p.is_dir()]


@router.get("/connection")
def get_connection(ctx: Ctx = Depends(get_ctx)) -> dict:
    with ctx.sessions() as s:
        over = get_setting(s, "connection") or {}
    fields = {}
    for f in EDITABLE:
        v = getattr(ctx.cfg, f)
        fields[f] = {"value": None if f in SECRETS else v, "set": bool(v), "env": EDITABLE[f],
                     "source": "app" if f in over else "env" if f in ctx.env_cfg.env_set else "default"}
    c = ctx.cfg
    return {"fields": fields, "thumbs_mounted": (Path(c.media_path) / "thumbs").is_dir(),
            "password": "proxy" if c.auth_proxy_header else "env" if c.app_password
            else "app" if ctx.password_hash else "none"}


@router.post("/connection/test")
def test_connection(body: ConnectionIn, ctx: Ctx = Depends(get_ctx)) -> dict:
    return _check(ctx, ctx.env_cfg.with_overrides(_merge(ctx, body)))[0]


@router.put("/connection")
def put_connection(body: ConnectionIn, ctx: Ctx = Depends(get_ctx)) -> dict:
    over = _merge(ctx, body)
    results, owner = _check(ctx, ctx.env_cfg.with_overrides(over))
    if not ctx.runner.lock.acquire(blocking=False):
        raise HTTPException(409, "A run is in progress: save again when it's done")
    try:
        with ctx.sessions.begin() as s:
            before = get_setting(s, "tag_owner_id")
            if owner and before and owner != before:
                if not body.confirm_owner_change:
                    raise HTTPException(409, "owner_change")  # the UI asks, then sends confirm_owner_change
                _new_owner(s, owner)
            set_setting(s, "connection", over)
        ctx.configure(over)
        if results["db"]["ok"]:  # else it would sit in the pool's 30 s timeout
            try:
                ctx.provider.refresh_schema()
            except (SchemaError, psycopg.Error):
                pass  # the next run reports it
    finally:
        ctx.runner.lock.release()
    return {**get_connection(ctx), "check": results}


def _new_owner(s, owner: str) -> None:
    """Another Immich user or server: nothing queued or pending applies to it.
    Decisions and tracked tags are kept, but disabled as their tags aren't there."""
    s.execute(update(PendingWrite).where(PendingWrite.status.in_(UNDERWAY)).values(status="discarded"))
    s.execute(delete(WriteCheck))
    s.execute(update(Suggestion).where(Suggestion.status == "pending").values(status="expired", mirrored=False))
    s.execute(update(TrackedTag).where(TrackedTag.status == "active").values(status="missing_in_immich", enabled=False))
    remember_owner(s, owner)
