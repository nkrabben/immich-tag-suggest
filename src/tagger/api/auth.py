"""v1 auth (spec §7): one shared password or a trusted reverse-proxy header.

- AUTH_PROXY_HEADER set: every /api request must carry that header (the
  proxy must strip it from client requests; README says so).
- APP_PASSWORD set: POST /api/login sets a signed, HttpOnly cookie.
- Neither: the API refuses everything unless AUTH_DISABLED=true, so a
  missing env var never silently exposes the app.
"""

from __future__ import annotations

import hmac
import os
import secrets
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from itsdangerous import BadSignature, SignatureExpired, TimestampSigner
from pydantic import BaseModel

from .context import Ctx, get_ctx

COOKIE = "tagger_session"
MAX_AGE = 30 * 24 * 3600
OPEN_PATHS = {"/api/login", "/api/session"}


def load_secret(data_dir: Path) -> bytes:
    """Per-install signing key, kept in DATA_DIR (never in the repo)."""
    p = data_dir / "session_secret"
    if not p.exists():
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    return p.read_text().strip().encode()


def mode(ctx: Ctx) -> str:
    c = ctx.cfg
    if c.auth_proxy_header:
        return "proxy"
    if c.app_password:
        return "password"
    return "disabled" if c.auth_disabled else "unconfigured"


def is_authed(request: Request) -> bool:
    ctx: Ctx = request.app.state.ctx
    m = mode(ctx)
    if m == "disabled":
        return True
    if m == "proxy":
        return bool(request.headers.get(ctx.cfg.auth_proxy_header))
    if m == "password":
        token = request.cookies.get(COOKIE)
        if not token:
            return False
        try:
            request.app.state.signer.unsign(token, max_age=MAX_AGE)
            return True
        except (BadSignature, SignatureExpired):
            return False
    return False


def require_auth(request: Request) -> None:
    path = request.url.path
    if not path.startswith("/api/") or path in OPEN_PATHS:
        return  # the UI shell itself is public; it shows a login form
    ctx: Ctx = request.app.state.ctx
    if mode(ctx) == "unconfigured":
        raise HTTPException(503, "No auth configured: set APP_PASSWORD or AUTH_PROXY_HEADER (or AUTH_DISABLED=true)")
    if not is_authed(request):
        raise HTTPException(401, "Not logged in")


router = APIRouter()


class Login(BaseModel):
    password: str


@router.get("/api/session")
def session(request: Request, ctx: Ctx = Depends(get_ctx)) -> dict:
    return {"mode": mode(ctx), "authenticated": is_authed(request)}


@router.post("/api/login")
def login(body: Login, request: Request, response: Response, ctx: Ctx = Depends(get_ctx)) -> dict:
    if mode(ctx) != "password":
        raise HTTPException(400, "password login is not enabled")
    if not hmac.compare_digest(body.password.encode(), ctx.cfg.app_password.encode()):
        raise HTTPException(401, "wrong password")
    signer: TimestampSigner = request.app.state.signer
    response.set_cookie(COOKIE, signer.sign(b"ok").decode(), max_age=MAX_AGE, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https")
    return {"ok": True}


@router.post("/api/logout")
def logout(response: Response) -> dict:
    response.delete_cookie(COOKIE)
    return {"ok": True}
