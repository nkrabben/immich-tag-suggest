"""Configuration (spec §9).

Environment variables are read once at startup and act as defaults. The
connection fields in EDITABLE can be overridden in the app (Settings →
Connection); those overrides live in SQLite and win over the environment.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any


def _bool(v: str | None, default: bool) -> bool:
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


# Connection fields the app can override -> the environment variable behind each.
EDITABLE = {
    "immich_url": "IMMICH_URL",
    "immich_public_url": "IMMICH_PUBLIC_URL",
    "immich_api_key": "IMMICH_API_KEY",
    "media_prefix": "IMMICH_MEDIA_PREFIX",
    "db_host": "DB_HOST",
    "db_port": "DB_PORT",
    "db_name": "DB_NAME",
    "db_user": "DB_USER",
    "db_password": "DB_PASSWORD",
}
SECRETS = {"immich_api_key", "db_password"}  # never sent to the browser


def db_conninfo(host: str, port: int, name: str, user: str, password: str) -> str:
    from psycopg.conninfo import make_conninfo

    return make_conninfo(
        host=host, port=port, dbname=name, user=user, password=password,
        connect_timeout=10,
        # Belt and braces with the role setting: never write to Immich's DB.
        options="-c default_transaction_read_only=on",
        application_name="immich-tag-suggester",
    )


@dataclass(frozen=True)
class Config:
    immich_url: str
    immich_public_url: str  # "" = same as immich_url
    immich_api_key: str = field(repr=False)
    media_path: Path  # where Immich's media is mounted here (read-only)
    media_prefix: str  # path prefix Immich stores in the DB; "" = work it out from each path
    db_host: str
    db_port: int
    db_name: str
    db_user: str
    db_password: str = field(repr=False)
    app_password: str = field(repr=False)
    auth_proxy_header: str  # if set, trust this header instead of a password
    auth_disabled: bool  # explicit opt-out; otherwise no auth configured = API refuses
    data_dir: Path
    dry_run_forced: bool  # DRY_RUN=true in the environment: the UI cannot turn it off
    env_set: frozenset[str] = frozenset()  # EDITABLE fields the environment sets

    @property
    def db_conninfo(self) -> str:
        return db_conninfo(self.db_host, self.db_port, self.db_name, self.db_user, self.db_password)

    @property
    def public_url(self) -> str:
        return self.immich_public_url or self.immich_url

    def with_overrides(self, overrides: dict[str, Any]) -> Config:
        return replace(self, **{k: v for k, v in overrides.items() if k in EDITABLE})

    @property
    def sqlite_path(self) -> Path:
        return self.data_dir / "tagger.db"


def load(env: dict[str, str] | None = None) -> Config:
    e = os.environ if env is None else env
    return Config(
        immich_url=(e.get("IMMICH_URL") or "http://immich-server:2283").rstrip("/"),
        immich_public_url=e.get("IMMICH_PUBLIC_URL", "").rstrip("/"),
        immich_api_key=e.get("IMMICH_API_KEY", ""),
        media_path=Path(e.get("IMMICH_MEDIA_PATH", "/immich-media")),
        media_prefix=e.get("IMMICH_MEDIA_PREFIX", "").rstrip("/"),
        db_host=e.get("DB_HOST") or "database",
        db_port=int(e.get("DB_PORT") or "5432"),
        db_name=e.get("DB_NAME") or "immich",
        db_user=e.get("DB_USER") or "tag_suggester",
        db_password=e.get("DB_PASSWORD", ""),
        app_password=e.get("APP_PASSWORD", ""),
        auth_proxy_header=e.get("AUTH_PROXY_HEADER", ""),
        auth_disabled=_bool(e.get("AUTH_DISABLED"), False),
        data_dir=Path(e.get("DATA_DIR", "/data")),
        # Only an explicit DRY_RUN=true locks the switch. Unset still starts in
        # dry run (the app's own setting defaults to on), but Settings can end it.
        dry_run_forced=_bool(e.get("DRY_RUN"), False),
        env_set=frozenset(k for k, var in EDITABLE.items() if e.get(var)),
    )
