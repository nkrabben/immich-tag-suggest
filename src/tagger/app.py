"""FastAPI app: JSON API under /api, the built SvelteKit UI everywhere else."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import psycopg
from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from itsdangerous import TimestampSigner

from . import config
from .api import admin, auth, connection, copying, history, lost, mistakes, review, runs, servers, sort, tagmove, tags
from .api.context import Ctx, build
from .immich_api import ImmichError
from .immich_db import SchemaError
from .servers import short

log = logging.getLogger(__name__)

WEB_BUILD = Path(__file__).resolve().parents[2] / "web" / "build"


def create_app(cfg: config.Config | None = None, ctx: Ctx | None = None,
               immich_client: httpx.Client | None = None, web_dir: Path | None = WEB_BUILD) -> FastAPI:
    cfg = cfg or config.load()
    ctx = ctx or build(cfg, immich_client)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            ctx.provider.refresh_schema()
        except SchemaError as e:
            log.error("%s", e)  # shown as a banner; the app still starts
        except Exception as e:  # DB down at startup: retry at the first run/request
            log.error("Immich DB not reachable at startup: %s", e)
        if auth.mode(ctx) == "unconfigured":
            log.warning("No login configured. Open the app and choose a password; setup code: %s", ctx.setup_code)
        ctx.scheduler.start()
        yield
        ctx.scheduler.shutdown()
        ctx.provider.close()
        ctx.servers.close()

    app = FastAPI(title="Immich Tag Suggester", lifespan=lifespan, docs_url=None, redoc_url=None,
                  dependencies=[Depends(auth.require_auth)])
    # Normal on a first start, before the connection is set up: say what to do.
    @app.exception_handler(psycopg.OperationalError)
    def db_down(_: Request, e: psycopg.OperationalError):
        return JSONResponse({"detail": f"Can't reach Immich's database (Settings → Connection): {short(e)}"}, 503)

    @app.exception_handler(ImmichError)
    def immich_down(_: Request, e: ImmichError):
        return JSONResponse({"detail": f"Can't use the Immich API (Settings → Connection): {short(e)}"}, 502)

    app.state.ctx = ctx
    app.state.signer = TimestampSigner(auth.load_secret(cfg.data_dir))
    for r in (auth.router, runs.router, tags.router, review.router, admin.router, connection.router, servers.router,
              sort.router, sort.coverage_router, mistakes.router, copying.router, tagmove.router, lost.router, history.router):
        app.include_router(r)

    if web_dir and (web_dir / "index.html").exists():
        app.mount("/_app", StaticFiles(directory=web_dir / "_app"), name="assets")

        # Single-page app: any non-API path serves index.html.
        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            f = (web_dir / path).resolve()
            if path and f.is_file() and f.is_relative_to(web_dir.resolve()):
                return FileResponse(f)
            return FileResponse(web_dir / "index.html")

    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(create_app(), host="0.0.0.0", port=8080)
