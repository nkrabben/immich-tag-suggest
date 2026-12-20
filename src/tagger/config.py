"""Environment configuration (spec §9). Read once at startup."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _bool(v: str | None, default: bool) -> bool:
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    immich_url: str
    immich_public_url: str
    immich_api_key: str
    media_path: Path  # where Immich's media is mounted here (read-only)
    media_prefix: str  # path prefix Immich stores in the DB
    db_host: str
    db_port: int
    db_name: str
    db_user: str
    db_password: str
    app_password: str
    auth_proxy_header: str  # if set, trust this header instead of a password
    auth_disabled: bool  # explicit opt-out; otherwise no auth configured = API refuses
    data_dir: Path
    dry_run_forced: bool  # DRY_RUN env var: when true, the UI cannot turn it off

    @property
    def db_conninfo(self) -> str:
        from psycopg.conninfo import make_conninfo

        return make_conninfo(
            host=self.db_host,
            port=self.db_port,
            dbname=self.db_name,
            user=self.db_user,
            password=self.db_password,
            # Belt and braces with the role setting: never write to Immich's DB.
            options="-c default_transaction_read_only=on",
            application_name="immich-tag-suggester",
        )

    @property
    def sqlite_path(self) -> Path:
        return self.data_dir / "tagger.db"


def load(env: dict[str, str] | None = None) -> Config:
    e = os.environ if env is None else env
    url = e.get("IMMICH_URL", "http://immich-server:2283").rstrip("/")
    return Config(
        immich_url=url,
        immich_public_url=e.get("IMMICH_PUBLIC_URL", url).rstrip("/"),
        immich_api_key=e.get("IMMICH_API_KEY", ""),
        media_path=Path(e.get("IMMICH_MEDIA_PATH", "/immich-media")),
        media_prefix=e.get("IMMICH_MEDIA_PREFIX", "/usr/src/app/upload").rstrip("/"),
        db_host=e.get("DB_HOST", "database"),
        db_port=int(e.get("DB_PORT", "5432")),
        db_name=e.get("DB_NAME", "immich"),
        db_user=e.get("DB_USER", "tag_suggester"),
        db_password=e.get("DB_PASSWORD", ""),
        app_password=e.get("APP_PASSWORD", ""),
        auth_proxy_header=e.get("AUTH_PROXY_HEADER", ""),
        auth_disabled=_bool(e.get("AUTH_DISABLED"), False),
        data_dir=Path(e.get("DATA_DIR", "/data")),
        # Default ON: writes to Immich only happen once the user opts in.
        dry_run_forced=_bool(e.get("DRY_RUN"), True),
    )
