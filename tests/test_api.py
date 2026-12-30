"""Phase 2 backend acceptance (spec §10) through the HTTP API.

DRY_RUN is forced on; the mocked Immich must never see a write.
"""

from __future__ import annotations

import csv
import io
import os
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tagger import config
from tagger.api.context import build
from tagger.api.review import map_media, media_file
from tagger.app import create_app
from tagger.state import ActionLog, PendingWrite, Suggestion, TrackedTag
from tests.mock_immich import MockImmich

API_KEY = "test-key"  # MockImmich only accepts this one


def make_client(pg, world, tmp_path, **env) -> tuple[TestClient, object, MockImmich]:
    cfg = config.load({**pg.env("world"), "IMMICH_API_KEY": API_KEY, "DATA_DIR": str(tmp_path / "data"),
                       "DRY_RUN": "true", "IMMICH_URL": "http://immich",
                       "IMMICH_PUBLIC_URL": "https://photos.example", "IMMICH_MEDIA_PATH": str(tmp_path / "media"),
                       **env})
    mock = MockImmich(owner_id=world.a)
    ctx = build(cfg, mock.client())
    ctx.api.backoff_base = 0
    client = TestClient(create_app(cfg, ctx, web_dir=None))
    return client, ctx, mock


@pytest.fixture
def ac(pg, world, tmp_path):
    """Client with auth disabled, Dog tracked, one run done."""
    client, ctx, mock = make_client(pg, world, tmp_path, AUTH_DISABLED="true")
    with client:
        r = client.post("/api/tags", json={"immich_tag_id": world.tags["Dog"]})
        assert r.status_code == 201, r.text
        ctx.runner.run_now()
        client.ctx, client.mock = ctx, mock
        client.dog = r.json()["id"]
        yield client


def pending(c, owner="all") -> list[dict]:
    items, cur = [], None
    while True:
        r = c.get(f"/api/tags/{c.dog}/suggestions", params={"owner": owner, "limit": 50, **({"cursor": cur} if cur else {})})
        assert r.status_code == 200, r.text
        body = r.json()
        items += body["items"]
        cur = body["next"]
        if not cur:
            return items


# ---- auth -------------------------------------------------------------------------

def test_no_auth_configured_refuses(pg, world, tmp_path):
    c, _, _ = make_client(pg, world, tmp_path)
    with c:
        assert c.get("/api/status").status_code == 503
        assert c.get("/api/session").json()["mode"] == "unconfigured"


def test_password_login(pg, world, tmp_path):
    c, _, _ = make_client(pg, world, tmp_path, APP_PASSWORD="hunter22")
    with c:
        assert c.get("/api/status").status_code == 401
        assert c.post("/api/login", json={"password": "nope"}).status_code == 401
        r = c.post("/api/login", json={"password": "hunter22"})
        assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
        assert c.get("/api/status").status_code == 200
        c.cookies.set("tagger_session", "forged.value.sig")
        assert c.get("/api/status").status_code == 401


def test_proxy_header(pg, world, tmp_path):
    c, _, _ = make_client(pg, world, tmp_path, AUTH_PROXY_HEADER="Remote-User")
    with c:
        assert c.get("/api/status").status_code == 401
        assert c.get("/api/status", headers={"Remote-User": "nick"}).status_code == 200


def test_api_key_never_in_responses(ac, world):
    paths = ["/api/status", "/api/runs", "/api/runs/1", "/api/tags", "/api/discovered-tags",
             "/api/immich-tags", f"/api/tags/{ac.dog}/suggestions", "/api/pending-writes", "/api/settings",
             f"/api/tags/{ac.dog}/matches.csv", "/api/session", "/api/runs/999"]
    for p in paths:
        r = ac.get(p)
        blob = r.text + str(dict(r.headers))
        assert API_KEY not in blob, p
    assert ac.get("/api/settings").json()["env"]["api_key_set"] is True


# ---- status, runs, tags -------------------------------------------------------------

def test_status_shows_dry_run_banner_and_counts(ac):
    s = ac.get("/api/status").json()
    assert s["last_run"]["status"] == "success"
    assert s["pending_total"] > 0 and s["tags"][0]["name"] == "Dog"
    assert s["dry_run"] == {"on": True, "forced": True, "queued": 0}
    assert any(b["id"] == "dry_run" for b in s["banners"])
    assert s["new_tags"] == 2  # Animals, Animals/Cat (Bob's tags and Dog/suggested never)


def test_run_start_conflict(ac):
    ac.ctx.runner.lock.acquire()
    try:
        assert ac.post("/api/runs", json={}).status_code == 409
    finally:
        ac.ctx.runner.lock.release()


def test_run_detail(ac):
    r = ac.get("/api/runs/1").json()
    assert r["tags"][0]["name"] == "Dog" and r["tags"][0]["positives"] > 0
    assert ac.get("/api/runs").json()["items"][0]["id"] == 1


def test_track_refuses_other_users_and_suggested_tags(ac, world):
    for t in ("B:Dog", "Dog/suggested"):
        assert ac.post("/api/tags", json={"immich_tag_id": world.tags[t]}).status_code == 404


def test_patch_and_untrack_keeps_decisions(ac, world):
    r = ac.patch(f"/api/tags/{ac.dog}", json={"threshold": 0.5, "method": "centroid"})
    assert r.status_code == 200 and r.json()["threshold"] == 0.5
    assert ac.patch(f"/api/tags/{ac.dog}", json={"threshold": None}).json()["threshold"] is None
    assert ac.patch(f"/api/tags/{ac.dog}", json={"method": "magic"}).status_code == 422
    one = pending(ac)[0]
    ac.post("/api/suggestions/decide", json={"ids": [one["id"]], "decision": "reject"})
    assert ac.delete(f"/api/tags/{ac.dog}").status_code == 204
    assert ac.get("/api/tags").json() == []
    # Re-tracking reuses the row, so the rejection still applies.
    r = ac.post("/api/tags", json={"immich_tag_id": world.tags["Dog"]})
    assert r.json()["id"] == ac.dog
    ac.ctx.runner.run_now()
    assert one["asset_id"] not in {p["asset_id"] for p in pending(ac)}


def test_discovered_track_and_ignore(ac, world):
    names = {d["name"]: d["immich_tag_id"] for d in ac.get("/api/discovered-tags").json()}
    assert set(names) == {"Animals", "Animals/Cat"}
    assert ac.post(f"/api/discovered-tags/{names['Animals/Cat']}/ignore").status_code == 200
    assert ac.post(f"/api/discovered-tags/{names['Animals']}/track").status_code == 201
    assert [d["name"] for d in ac.get("/api/discovered-tags").json()] == []
    assert [d["name"] for d in ac.get("/api/discovered-tags", params={"status": "ignored"}).json()] == ["Animals/Cat"]


# ---- review ------------------------------------------------------------------------

def test_pagination_is_complete_and_ordered(ac):
    items = pending(ac)
    body = ac.get(f"/api/tags/{ac.dog}/suggestions").json()
    assert len(items) == body["counts"]["pending"] == len({i["id"] for i in items})
    scores = [i["score"] for i in items]
    assert scores == sorted(scores, reverse=True)


def test_other_users_tiles_are_view_only(ac, world):
    items = pending(ac)
    bob = [i for i in items if i["owner_id"] == world.b]
    mine = [i for i in items if i["owner_id"] == world.a]
    assert bob and mine
    assert all(not i["writable"] and i["immich_url"] is None and i["owner_name"] == "Bob" for i in bob)
    assert all(i["writable"] and i["immich_url"] == f"https://photos.example/photos/{i['asset_id']}" for i in mine)
    assert {i["owner_id"] for i in pending(ac, owner="mine")} == {world.a}
    assert {i["owner_id"] for i in pending(ac, owner=world.b)} == {world.b}
    owners = ac.get(f"/api/tags/{ac.dog}/suggestions").json()["owners"]
    assert owners[0] == {"id": world.a, "name": "Alice", "mine": True}


def test_decisions_queue_writes_only_for_own_photos(ac, world):
    items = pending(ac)
    mine = [i["id"] for i in items if i["writable"]][:3]
    bob = [i["id"] for i in items if not i["writable"]][:3]
    r = ac.post("/api/suggestions/decide", json={"ids": mine + bob, "decision": "accept"})
    assert r.status_code == 200 and r.json()["decided"] == 6 and r.json()["queued"] == 3
    with ac.ctx.sessions() as s:
        queued = list(s.scalars(select(PendingWrite)))
    assert {q.asset_id for q in queued} <= {i["asset_id"] for i in items if i["writable"]}
    assert all(q.kind == "tag_add" and q.immich_tag_id == world.tags["Dog"] for q in queued)
    st = ac.get("/api/status").json()
    assert st["dry_run"]["queued"] == 3 and "3 changes" in next(b for b in st["banners"] if b["id"] == "dry_run")["message"]
    pw = ac.get("/api/pending-writes").json()
    assert pw["total"] == 3 and pw["items"][0]["tag_name"] == "Dog"
    assert ac.mock.writes == []


def test_reject_never_reappears_accept_becomes_positive(ac):
    items = pending(ac)
    acc = [i for i in items if i["writable"]][:5]
    match = [i for i in items if not i["writable"]][:2]
    rej = [i for i in items if i not in acc and i not in match][:10]
    ac.post("/api/suggestions/decide", json={"ids": [i["id"] for i in acc + match], "decision": "accept"})
    ac.post("/api/suggestions/decide", json={"ids": [i["id"] for i in rej], "decision": "reject"})
    before = next(t for t in ac.get("/api/tags").json() if t["id"] == ac.dog)["positive_count"]
    assert ac.post("/api/runs", json={"full": True}).status_code == 202
    ac.ctx.runner.lock.acquire()  # wait for the background run
    ac.ctx.runner.lock.release()
    tag = next(t for t in ac.get("/api/tags").json() if t["id"] == ac.dog)
    # Accepted (own, still queued) and matched (other user) both train.
    assert tag["positive_count"] == before + len(acc) + len(match)
    assert tag["negative_count"] == len(rej)
    again = {p["asset_id"] for p in pending(ac)}
    assert not again & {i["asset_id"] for i in rej + acc + match}


def test_undo_within_window_then_409(ac):
    items = pending(ac)
    mine = [i["id"] for i in items if i["writable"]][:2]
    ac.post("/api/suggestions/decide", json={"ids": mine, "decision": "accept"})
    assert ac.get("/api/status").json()["dry_run"]["queued"] == 2
    r = ac.post("/api/suggestions/undo")
    assert r.status_code == 200 and r.json()["undone"] == 2
    assert ac.get("/api/status").json()["dry_run"]["queued"] == 0
    assert {i["id"] for i in pending(ac)} >= set(mine)
    assert ac.post("/api/suggestions/undo").status_code == 409  # already undone
    ac.post("/api/suggestions/decide", json={"ids": mine, "decision": "reject"})
    with ac.ctx.sessions.begin() as s:
        for a in s.scalars(select(ActionLog)):
            a.created_at -= timedelta(seconds=31)
    assert ac.post("/api/suggestions/undo").status_code == 409


def test_apply_refused_in_dry_run(ac):
    assert ac.post("/api/pending-writes/apply").status_code == 409
    assert ac.post("/api/pending-writes/discard").json() == {"discarded": 0}


def test_matches_csv(ac, world):
    items = pending(ac)
    pick = [i for i in items if i["writable"]][:1] + [i for i in items if not i["writable"]][:1]
    ac.post("/api/suggestions/decide", json={"ids": [i["id"] for i in pick], "decision": "accept"})
    r = ac.get(f"/api/tags/{ac.dog}/matches.csv")
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert {x["asset_id"] for x in rows} == {i["asset_id"] for i in pick}
    assert {x["owner_name"] for x in rows} == {"Alice", "Bob"}
    assert all(x["original_path"].endswith(".jpg") for x in rows)


# ---- thumbnails ---------------------------------------------------------------------

def _thumb_path(ac, world, asset_id: str) -> str:
    owner = world.lib.assets[asset_id].owner
    return str(ac.ctx.cfg.media_path / f"thumbs/{owner}/{asset_id[:2]}/{asset_id}-thumbnail.webp")


def test_thumbnail_from_disk(ac, world):
    for i in pending(ac)[:2]:
        p = _thumb_path(ac, world, i["asset_id"])
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "wb").write(b"RIFFfake-webp")
        r = ac.get(i["thumb"])
        assert r.status_code == 200 and r.content == b"RIFFfake-webp"
    assert not any("/thumbnail" in str(q.url) for q in ac.mock.requests)


def test_thumbnail_fallback_only_for_own(ac, world):
    items = pending(ac)
    mine = next(i for i in items if i["writable"])
    bob = next(i for i in items if not i["writable"])
    assert ac.get(mine["thumb"]).content == b"\xff\xd8api-thumb"
    assert ac.get(bob["thumb"]).status_code == 404


def test_thumbnail_refuses_hidden_trashed_and_junk(ac, world):
    g = world.groups
    for a in g["a_dog_hidden"][:1] + g["a_dog_trashed"][:1] + g["c_dog"][:1]:
        assert ac.get(f"/api/thumb/{a}").status_code == 404
    assert ac.get("/api/thumb/not-a-uuid").status_code == 404
    assert ac.get(f"/api/thumb/{g['a_dog_timeline'][0]}", params={"size": "../../etc"}).status_code == 404


def test_thumbnail_cannot_escape_mount(ac, world, tmp_path):
    cfg = ac.ctx.cfg
    assert media_file(ac.ctx, "/usr/src/app/upload/../../../etc/passwd") is None
    assert media_file(ac.ctx, "/etc/passwd") is None
    assert map_media("/usr/src/app/upload", cfg.media_path, "/usr/src/app/uploadX/thumbs/a.webp") is None
    assert media_file(ac.ctx, "/data/thumbs/../../../etc/passwd") is None
    # With no prefix set, whatever precedes /thumbs/ is Immich's own root.
    assert media_file(ac.ctx, "/data/thumbs/u/a.webp") == cfg.media_path / "thumbs/u/a.webp"
    # A symlink inside the mount pointing out of it is refused too.
    secret = tmp_path / "secret.txt"
    secret.write_text("nope")
    a = next(i for i in pending(ac) if i["writable"])["asset_id"]
    p = _thumb_path(ac, world, a)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    os.symlink(secret, p)
    r = ac.get(f"/api/thumb/{a}")
    assert r.status_code == 403 and "nope" not in r.text
    assert cfg.media_path.exists()


# ---- scale ---------------------------------------------------------------------------

def test_2000_pending_pages_fast(ac, world):
    import time

    with ac.ctx.sessions.begin() as s:
        tag = s.get(TrackedTag, ac.dog)
        have = set(s.scalars(select(Suggestion.asset_id).where(Suggestion.tracked_tag_id == tag.id)))
        extra = [a for a in world.lib.assets if a not in have][: 2000 - len(have)]
        s.add_all(Suggestion(tracked_tag_id=tag.id, asset_id=a, owner_id=world.lib.assets[a].owner,
                             writable=world.lib.assets[a].owner == world.a, score=0.5, status="pending")
                  for a in extra)
    t0 = time.monotonic()
    n, cur, pages = 0, None, 0
    while True:
        b = ac.get(f"/api/tags/{ac.dog}/suggestions", params={"limit": 200, **({"cursor": cur} if cur else {})}).json()
        n += len(b["items"])
        pages += 1
        cur = b["next"]
        if not cur:
            break
    assert n == 2000 and pages == 10
    assert time.monotonic() - t0 < 5


def test_clear_waits_for_a_run(ac):
    n = len(pending(ac))
    ac.ctx.runner.lock.acquire()
    try:
        assert ac.post("/api/suggestions/clear", json={}).status_code == 409
    finally:
        ac.ctx.runner.lock.release()
    assert ac.post("/api/suggestions/clear", json={"tag_id": ac.dog}).json() == {"cleared": n}
    assert pending(ac) == [] and ac.get("/api/status").json()["pending_total"] == 0
    assert ac.post("/api/suggestions/clear", json={}).json() == {"cleared": 0}
    assert ac.mock.writes == []
