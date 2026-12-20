"""Everything a request handler needs, built once per app."""

from __future__ import annotations

from dataclasses import dataclass

import httpx
from fastapi import Request
from sqlalchemy.orm import Session, sessionmaker

from .. import state
from ..config import Config
from ..immich_api import ImmichAPI
from ..immich_db import Provider
from ..runner import Runner
from ..scheduler import Scheduler
from ..writes import Writer, remember_owner


@dataclass
class Ctx:
    cfg: Config
    sessions: sessionmaker[Session]
    provider: Provider
    api: ImmichAPI
    writer: Writer
    runner: Runner
    scheduler: Scheduler

    def owners(self, asset_ids):
        with self.provider.db() as db:
            return db.owners(asset_ids)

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
    sessions = state.session_factory(state.make_engine(sqlite_path or cfg.sqlite_path))
    provider = Provider(cfg.db_conninfo)
    api = ImmichAPI(cfg.immich_url, cfg.immich_api_key, client=immich_client)
    ctx = Ctx(cfg, sessions, provider, api, None, None, None)  # type: ignore[arg-type]
    ctx.writer = Writer(cfg, api, ctx.owners)
    ctx.runner = Runner(sessions, provider, api, ctx.writer)
    ctx.scheduler = Scheduler(ctx.runner, sessions)
    return ctx


def get_ctx(request: Request) -> Ctx:
    return request.app.state.ctx
