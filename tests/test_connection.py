"""Connection settings, login setup and timezone, edited in the app."""

from __future__ import annotations

import stat

import pytest
from fastapi.testclient import TestClient

from tagger import config
from tagger.api.context import build
from tagger.app import create_app
from tests.mock_immich import MockImmich


@pytest.fixture
def start(world, tmp_path):
    """Start the app on the same data dir, as a restart would."""
    def make(**env):
        cfg = config.load({"DATA_DIR": str(tmp_path / "data"), "IMMICH_MEDIA_PATH": str(tmp_path / "media"), **env})
        mock = MockImmich(owner_id=world.a)
        ctx = build(cfg, mock.client())
        ctx.api.backoff_base = 0
        c = TestClient(create_app(cfg, ctx, web_dir=None))
        c.ctx, c.mock = ctx, mock
        return c
    return make


def db_fields(pg):
    e = pg.env("world")
    return {"db_host": e["DB_HOST"], "db_port": int(e["DB_PORT"]), "db_name": "world", "db_user": e["DB_USER"]}


def test_everything_can_be_set_in_the_app(start, pg, world, tmp_path):
    with start(AUTH_DISABLED="true") as c:
        f = c.get("/api/connection").json()["fields"]
        assert f["db_host"] == {"value": "database", "set": True, "env": "DB_HOST", "source": "default"}
        body = {"immich_url": "http://immich/", "immich_api_key": "test-key", **db_fields(pg)}
        t = c.post("/api/connection/test", json=body).json()
        assert t["immich"]["ok"] and t["db"]["ok"], t
        assert c.get("/api/connection").json()["fields"]["immich_api_key"]["set"] is False  # test saves nothing
        r = c.put("/api/connection", json=body).json()
        assert r["check"]["db"]["ok"] and r["fields"]["immich_url"] == {
            "value": "http://immich", "set": True, "env": "IMMICH_URL", "source": "app"}
        # Live at once, no restart.
        assert c.post("/api/tags", json={"immich_tag_id": world.tags["Dog"]}).status_code == 201
        c.ctx.runner.run_now()
        assert c.get("/api/status").json()["last_run"]["status"] == "success"
        for p in ("/api/connection", "/api/settings", "/api/status"):
            assert "test-key" not in c.get(p).text
    assert stat.S_IMODE((tmp_path / "data/tagger.db").stat().st_mode) == 0o600
    with start(AUTH_DISABLED="true") as c:  # survives a restart
        assert c.get("/api/immich-tags").status_code == 200


def test_app_value_wins_over_env_until_reset(start):
    with start(AUTH_DISABLED="true", DB_NAME="fromenv") as c:
        assert c.get("/api/connection").json()["fields"]["db_name"]["source"] == "env"
        c.put("/api/connection", json={"db_name": "fromapp"})
        assert c.ctx.cfg.db_name == "fromapp"
        f = c.put("/api/connection", json={"db_name": None}).json()["fields"]["db_name"]
        assert f["value"] == "fromenv" and f["source"] == "env"


def test_secrets_are_not_sent_to_a_new_address(start):
    with start(AUTH_DISABLED="true", IMMICH_URL="http://immich", IMMICH_API_KEY="test-key", DB_PASSWORD="pw") as c:
        for path, call in (("/api/connection/test", c.post), ("/api/connection", c.put)):
            r = call(path, json={"immich_url": "http://evil"})
            assert r.status_code == 422 and "API key again" in r.json()["detail"]
            assert call(path, json={"db_host": "evil"}).status_code == 422
        assert not any(q.url.host == "evil" for q in c.mock.requests)
        assert c.put("/api/connection", json={"immich_url": "javascript:alert(1)"}).status_code == 422


def test_bad_settings_explain_themselves(start, pg):
    with start(AUTH_DISABLED="true", IMMICH_API_KEY="wrong") as c:
        t = c.post("/api/connection/test", json={**db_fields(pg), "db_name": "nope"}).json()
        assert not t["immich"]["ok"] and "401" in t["immich"]["message"]
        assert not t["db"]["ok"] and "nope" in t["db"]["message"]


def test_changing_the_tag_owner_asks_first(start, pg, world):
    env = pg.env("world")
    with start(AUTH_DISABLED="true", IMMICH_API_KEY="test-key", IMMICH_URL="http://immich", **env) as c:
        tid = c.post("/api/tags", json={"immich_tag_id": world.tags["Dog"]}).json()["id"]
        c.ctx.runner.run_now()
        assert c.get("/api/status").json()["pending_total"] > 0
        c.mock.owner_id = world.b
        r = c.put("/api/connection", json={"immich_api_key": "test-key"})
        assert r.status_code == 409 and r.json()["detail"] == "owner_change"
        assert c.get("/api/status").json()["pending_total"] > 0
        r = c.put("/api/connection", json={"immich_api_key": "test-key", "confirm_owner_change": True})
        assert r.status_code == 200
        assert c.get("/api/status").json()["pending_total"] == 0
        t = next(t for t in c.get("/api/tags").json() if t["id"] == tid)
        assert t["status"] == "missing_in_immich" and not t["enabled"]


def test_first_password_needs_the_setup_code(start):
    with start() as c:
        assert c.get("/api/status").status_code == 503
        assert c.get("/api/connection").status_code == 503
        assert c.post("/api/setup", json={"code": "guess", "password": "longenough"}).status_code == 401
        assert c.post("/api/setup", json={"code": c.ctx.setup_code, "password": "short"}).status_code == 422
        assert c.post("/api/setup", json={"code": c.ctx.setup_code, "password": "longenough"}).status_code == 200
        assert c.get("/api/status").status_code == 200
        assert c.post("/api/setup", json={"code": c.ctx.setup_code, "password": "takeover1"}).status_code == 409
    with start() as c:
        assert c.get("/api/session").json() == {"mode": "password", "authenticated": False}
        assert c.post("/api/login", json={"password": "wrong"}).status_code == 401
        assert c.post("/api/login", json={"password": "longenough"}).status_code == 200
        old = c.cookies["tagger_session"]
        assert c.put("/api/password", json={"current": "nope", "new": "newpassword"}).status_code == 403
        assert c.put("/api/password", json={"current": "longenough", "new": "newpassword"}).status_code == 200
        assert c.get("/api/status").status_code == 200
        c.cookies.clear()
        c.cookies.set("tagger_session", old)
        assert c.get("/api/status").status_code == 401  # other browsers are logged out
    with start(APP_PASSWORD="from-env") as c:  # the way back in
        assert c.post("/api/login", json={"password": "from-env"}).status_code == 200
        assert c.put("/api/password", json={"current": "from-env", "new": "newpassword"}).status_code == 409


def test_dry_run_unset_starts_on_but_can_be_turned_off(start):
    with start(AUTH_DISABLED="true") as c:
        st = c.get("/api/settings").json()
        assert st["dry_run"] is True and st["env"]["dry_run_forced"] is False
        assert c.put("/api/settings", json={"dry_run": False}).json()["dry_run"] is False


def test_timezone(start):
    with start(AUTH_DISABLED="true") as c:
        assert c.put("/api/settings", json={"timezone": "Mars/Base"}).status_code == 422
        assert c.put("/api/settings", json={"timezone": "Asia/Tokyo"}).json()["timezone"] == "Asia/Tokyo"
        p = c.get("/api/settings/cron-preview", params={"expr": "0 3 * * *"}).json()
        assert p["next"][0].endswith("T03:00:00+09:00")


def test_key_of_a_non_admin_can_run(start, pg):
    with start(AUTH_DISABLED="true", IMMICH_URL="http://immich", IMMICH_API_KEY="test-key", **pg.env("world")) as c:
        assert "job queues" not in c.post("/api/connection/test", json={}).json()["immich"]["message"]
        c.mock.admin = False
        t = c.post("/api/connection/test", json={}).json()["immich"]
        assert t["ok"] and "job queues" in t["message"]
        c.ctx.runner.run_now()
        assert c.get("/api/status").json()["last_run"]["status"] == "success"
