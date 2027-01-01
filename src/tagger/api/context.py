"""Everything a request handler needs, built once per app."""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from fastapi import Request
from sqlalchemy.orm import Session, sessionmaker

from .. import backup, state
from ..config import Config
from ..immich_api import ImmichAPI
from ..immich_db import Provider
from ..runner import Runner
from ..scheduler import Scheduler
from ..servers import Servers, split_key
from ..settle import Follower
from ..state import get_setting, set_setting
from ..tagmove import Mover
from ..writes import Writer, remember_owner

log = logging.getLogger(__name__)


@dataclass
class Ctx:
    cfg: Config  # in effect: environment + overrides made in the app
    sessions: sessionmaker[Session]
    provider: Provider
    api: ImmichAPI
    writer: Writer
    runner: Runner
    scheduler: Scheduler
    mover: Mover
    follower: Follower
    env_cfg: Config  # environment only
    db_path: Path  # the app's own database
    servers: Servers
    password_hash: str | None = None  # login password set in the app
    # Needed to choose the first password; printed in the log, new on every start.
    setup_code: str = field(default_factory=lambda: secrets.token_hex(5), repr=False)

    def owners(self, asset_ids):
        """Main server only: photos on other servers have no owner here, so the
        writer refuses them."""
        with self.provider.db() as db:
            return db.owners([a for a in asset_ids if split_key(a)[0] is None])

    def configure(self, overrides: dict) -> None:
        """Switch live to new connection settings. The caller holds the run lock."""
        self.cfg = self.env_cfg.with_overrides(overrides)
        self.api.configure(self.cfg.immich_url, self.cfg.immich_api_key)
        if self.provider.conninfo != self.cfg.db_conninfo:
            self.provider.reconnect(self.cfg.db_conninfo)

    @property
    def backup_dir(self) -> Path:
        return self.cfg.data_dir / "backups"

    def snapshot(self, again: bool = False) -> str | None:
        """Today's snapshot of the app's database, if it isn't there yet. Returns
        what went wrong; that is shown in the app until one succeeds."""
        with self.sessions() as s:
            keep, before = get_setting(s, "backup_keep"), get_setting(s, "backup_error")
        error = None
        try:
            backup.daily(self.db_path, self.backup_dir, keep, again=again)
        except (backup.BackupError, OSError) as e:
            log.error("snapshot failed: %s", e)
            error = str(e)
        if error != before:
            with self.sessions.begin() as s:
                set_setting(s, "backup_error", error)
        return error

    def users(self, s: Session) -> dict[str, str]:
        """{user_id: name}, as of the last run."""
        return {u["id"]: u["name"] for u in state.get_setting(s, "users") or []}

    def tag_owner(self, s: Session) -> str:
        owner = state.get_setting(s, "tag_owner_id")
        if not owner:  # before the first run
            owner = self.api.me()["id"]
            remember_owner(s, owner)
        return owner


def build(cfg: Config, immich_client: httpx.Client | None = None, sqlite_path: str | None = None) -> Ctx:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    path = Path(sqlite_path or cfg.sqlite_path)
    sessions = state.session_factory(state.make_engine(path))
    with sessions.begin() as s:
        state.close_interrupted_runs(s)
        overrides, password_hash = state.get_setting(s, "connection"), state.get_setting(s, "password_hash")
    env_cfg, cfg = cfg, cfg.with_overrides(overrides or {})
    provider = Provider(cfg.db_conninfo)
    servers = Servers(client=immich_client)
    api = ImmichAPI(cfg.immich_url, cfg.immich_api_key, client=immich_client)
    ctx = Ctx(cfg, sessions, provider, api, None, None, None, None, None, env_cfg, path, servers, password_hash)  # type: ignore[arg-type]
    ctx.writer = Writer(cfg, api, ctx.owners, provider.db)
    ctx.follower = Follower(sessions, provider, ctx.writer)
    ctx.runner = Runner(sessions, provider, api, ctx.writer, servers)
    ctx.scheduler = Scheduler(ctx.runner, sessions, ctx.follower, ctx.snapshot)
    ctx.mover = Mover(sessions, provider, ctx.writer, ctx.runner, ctx.follower)
    return ctx


def get_ctx(request: Request) -> Ctx:
    return request.app.state.ctx
