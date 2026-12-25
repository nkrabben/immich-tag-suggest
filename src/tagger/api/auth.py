"""Auth (spec §7): one shared password or a trusted reverse-proxy header.

- AUTH_PROXY_HEADER set: every /api request must carry that header (the
  proxy must strip it from client requests; README says so).
- APP_PASSWORD set: POST /api/login sets a signed, HttpOnly cookie.
- Otherwise a password chosen in the app (stored hashed) works the same way.
- None of these: the API refuses everything unless AUTH_DISABLED=true. The
  first password can be set in the browser with the setup code from the log,
  so finding the port open isn't enough to claim the app.

The environment wins over the app here (unlike connection settings), which
makes APP_PASSWORD the way back in after a forgotten password.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from itsdangerous import BadSignature, SignatureExpired, TimestampSigner
from pydantic import BaseModel, Field

from ..state import set_setting
from .context import Ctx, get_ctx

COOKIE = "tagger_session"
MAX_AGE = 30 * 24 * 3600
OPEN_PATHS = {"/api/login", "/api/session", "/api/setup"}


def load_secret(data_dir: Path) -> bytes:
    """Per-install signing key, kept in DATA_DIR (never in the repo)."""
    p = data_dir / "session_secret"
    if not p.exists():
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    return p.read_text().strip().encode()


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    return f"{salt.hex()}${hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()}"


def check_password(ctx: Ctx, password: str) -> bool:
    if ctx.cfg.app_password:
        return hmac.compare_digest(password.encode(), ctx.cfg.app_password.encode())
    if not ctx.password_hash:
        return False
    salt = bytes.fromhex(ctx.password_hash.split("$")[0])
    return hmac.compare_digest(hash_password(password, salt), ctx.password_hash)


def _token(ctx: Ctx) -> bytes:
    """What the session cookie signs. Tied to a password set in the app, so
    changing it logs other browsers out."""
    if ctx.cfg.app_password or not ctx.password_hash:
        return b"ok"
    return hashlib.sha256(ctx.password_hash.encode()).hexdigest()[:16].encode()


def mode(ctx: Ctx) -> str:
    c = ctx.cfg
    if c.auth_proxy_header:
        return "proxy"
    if c.app_password or ctx.password_hash:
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
            return hmac.compare_digest(request.app.state.signer.unsign(token, max_age=MAX_AGE), _token(ctx))
        except (BadSignature, SignatureExpired):
            return False
    return False


def require_auth(request: Request) -> None:
    path = request.url.path
    if not path.startswith("/api/") or path in OPEN_PATHS:
        return  # the UI shell itself is public; it shows a login form
    ctx: Ctx = request.app.state.ctx
    if mode(ctx) == "unconfigured":
        raise HTTPException(503, "No login configured yet: open the app in a browser to choose a password")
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
    if not check_password(ctx, body.password):
        raise HTTPException(401, "wrong password")
    _log_in(request, response, ctx)
    return {"ok": True}


def _log_in(request: Request, response: Response, ctx: Ctx) -> None:
    signer: TimestampSigner = request.app.state.signer
    response.set_cookie(COOKIE, signer.sign(_token(ctx)).decode(), max_age=MAX_AGE, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https")


def _store_password(ctx: Ctx, password: str) -> None:
    h = hash_password(password)
    with ctx.sessions.begin() as s:
        set_setting(s, "password_hash", h)
    ctx.password_hash = h


class Setup(BaseModel):
    code: str
    password: str = Field(min_length=8, max_length=200)


@router.post("/api/setup")
def setup(body: Setup, request: Request, response: Response, ctx: Ctx = Depends(get_ctx)) -> dict:
    """First start: choose the login password, proving access to the log."""
    if mode(ctx) != "unconfigured":
        raise HTTPException(409, "a login is already configured")
    if not hmac.compare_digest(body.code.strip().lower().encode(), ctx.setup_code.encode()):
        raise HTTPException(401, "wrong setup code")
    _store_password(ctx, body.password)
    _log_in(request, response, ctx)
    return {"ok": True}


class NewPassword(BaseModel):
    current: str = ""
    new: str = Field(min_length=8, max_length=200)


@router.put("/api/password")
def change_password(body: NewPassword, request: Request, response: Response, ctx: Ctx = Depends(get_ctx)) -> dict:
    if ctx.cfg.auth_proxy_header:
        raise HTTPException(409, "Login is handled by your reverse proxy (AUTH_PROXY_HEADER)")
    if ctx.cfg.app_password:
        raise HTTPException(409, "The password is set by APP_PASSWORD in .env")
    if ctx.password_hash and not check_password(ctx, body.current):
        raise HTTPException(403, "current password is wrong")
    _store_password(ctx, body.new)
    _log_in(request, response, ctx)
    return {"ok": True}


@router.post("/api/logout")
def logout(response: Response) -> dict:
    response.delete_cookie(COOKIE)
    return {"ok": True}
