"""Searching other Immich servers, against two real databases."""

from __future__ import annotations

import csv
import io

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Json
from sqlalchemy import select

from tagger import config
from tagger.api.context import build
from tagger.app import create_app
from tagger.servers import make_key, split_key
from tagger.state import EmbeddedAsset, PendingWrite, Suggestion
from tests.mock_immich import MockImmich
from tests.pg import Library
from tests.synth import make_embeddings
from tests.world import DOG, build_world

DIM = 64
_n = 0


def model_name(conn, name: str) -> None:
    conn.execute("INSERT INTO system_metadata VALUES ('system-config', %s) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                 (Json({"machineLearning": {"clip": {"modelName": name}}}),))


class Two:
    """Main server (world) plus "Cabin", whose vectors come from the same topic
    centres (same seed), i.e. the same model, but are different photos."""

    def __init__(self, pg, tmp_path, dim=DIM):
        global _n
        _n += 1
        self.pg, self.main, self.other = pg, f"main{_n}", f"cabin{_n}"
        self.w = build_world(dim=DIM, n=1200, seed=11)
        pg.create_db(self.main)
        self.su = pg.connect(self.main)
        self.w.lib.load(self.su)

        self.lib = Library(dim, seed=5)
        self.dana = self.lib.user("Dana")
        vecs, topics = make_embeddings(500, 24, dim=dim, seed=11)
        ids = [self.lib.asset(self.dana, v) for v in vecs]
        self.dogs = {a for a, t in zip(ids, topics) if t == DOG}
        pg.create_db(self.other)
        self.su2 = pg.connect(self.other)
        self.lib.load(self.su2)

        self.media = tmp_path / "media"
        self.media.mkdir()
        cfg = config.load({**pg.env(self.main), "IMMICH_API_KEY": "test-key", "DATA_DIR": str(tmp_path / "data"),
                           "IMMICH_URL": "http://immich", "IMMICH_MEDIA_PATH": str(self.media), "AUTH_DISABLED": "true"})
        self.mock = MockImmich(owner_id=self.w.a)
        self.ctx = build(cfg, self.mock.client())
        self.ctx.api.backoff_base = 0
        self.c = TestClient(create_app(cfg, self.ctx, web_dir=None))

    def add(self, **kw):
        env = self.pg.env(self.other)
        r = self.c.post("/api/servers", json={"name": "Cabin", "db_host": env["DB_HOST"], "db_port": int(env["DB_PORT"]),
                                              "db_name": self.other, **kw})
        assert r.status_code == 201, r.text
        return r.json()

    def share(self, n=3, same=True):
        """Put n identical files on both servers, embedded by the same model or not."""
        a = self.w.groups["a_unrel"][:n]
        b = [x for x in self.lib.assets if x not in self.dogs][:n]
        for i, (x, y) in enumerate(zip(a, b)):
            self.su.execute("UPDATE asset SET checksum = %s WHERE id = %s", (bytes([i] * 20), x))
            self.su2.execute("UPDATE asset SET checksum = %s WHERE id = %s", (bytes([i] * 20), y))
            v = self.w.lib.assets[x].vec
            self.su2.execute('UPDATE smart_search SET embedding = %s WHERE "assetId" = %s', (v if same else v[::-1].copy(), y))

    def track_dog(self):
        self.dog = self.c.post("/api/tags", json={"immich_tag_id": self.w.tags["Dog"]}).json()["id"]

    def run(self, full=False):
        return self.c.get(f"/api/runs/{self.ctx.runner.run_now(full=full)}").json()

    def items(self, status="pending"):
        return self.c.get(f"/api/tags/{self.dog}/suggestions?limit=500&status={status}").json()["items"]

    def remote(self, status="pending"):
        return [i for i in self.items(status) if i["server"]]


@pytest.fixture
def two(pg, tmp_path):
    t = Two(pg, tmp_path)
    with t.c:
        yield t
    t.su.close()
    t.su2.close()


def test_keys_round_trip():
    assert split_key(make_key(3, "ab-c")) == (3, "ab-c") and split_key("ab-c") == (None, "ab-c")


# ---- same-model check ----------------------------------------------------------

def test_shared_photos_prove_the_model(two):
    two.share()
    chk = two.add()["last_check"]
    assert chk["ok"] and "3 photos on both servers" in chk["message"]


def test_shared_photos_expose_a_different_model_even_with_equal_names(two):
    two.share(same=False)
    model_name(two.su, "ViT-B-32__openai")
    model_name(two.su2, "ViT-B-32__openai")
    sv = two.add(model_confirmed=True)  # vouching doesn't override evidence
    assert not sv["last_check"]["ok"] and "Different CLIP model" in sv["last_check"]["message"]
    two.track_dog()
    r = two.run()
    assert r["status"] == "partial" and "Cabin skipped" in r["error_text"]
    assert two.items() and not two.remote()


def test_model_names_decide_without_shared_photos(two):
    model_name(two.su, "ViT-B-32__openai")
    model_name(two.su2, "ViT-B-32__openai")
    sv = two.add()
    assert sv["last_check"]["ok"] and "ViT-B-32__openai" in sv["last_check"]["message"]
    model_name(two.su2, "ViT-B-16__openai")  # same size, other model
    assert not two.c.post(f"/api/servers/{sv['id']}/test").json()["last_check"]["ok"]


def test_unknown_model_needs_confirmation(two):
    sv = two.add()
    assert not sv["last_check"]["ok"] and sv["last_check"]["needs_confirm"]
    sv = two.c.patch(f"/api/servers/{sv['id']}", json={"model_confirmed": True}).json()
    assert sv["last_check"]["ok"] and "confirmed by you" in sv["last_check"]["message"]


def test_different_dimensions_never_match(pg, tmp_path):
    t = Two(pg, tmp_path, dim=32)
    with t.c:
        chk = t.add(model_confirmed=True)["last_check"]
        assert not chk["ok"] and "32" in chk["message"] and "64" in chk["message"]
        t.track_dog()
        assert t.run()["status"] == "partial"
    t.su.close()
    t.su2.close()


# ---- runs and review -------------------------------------------------------------

def test_other_servers_photos_are_suggested_and_view_only(two):
    two.share()
    two.add(public_url="https://cabin.example/")
    two.track_dog()
    r = two.run()
    assert r["status"] == "success", r["error_text"]
    got = two.remote()
    hits = {split_key(i["asset_id"])[1] for i in got}
    assert len(hits & two.dogs) >= 0.5 * len(two.dogs)
    one = got[0]
    assert one["owner_name"] == "Dana · Cabin" and one["server"] == "Cabin" and not one["writable"]
    assert one["immich_url"] == f"https://cabin.example/photos/{split_key(one['asset_id'])[1]}"
    assert any(i["server"] is None for i in two.items())

    # Matching records the decision only; nothing is queued for or sent to Immich.
    d = two.c.post("/api/suggestions/decide", json={"ids": [i["id"] for i in got[:3]], "decision": "accept"}).json()
    assert d["decided"] == 3 and d["queued"] == 0
    with two.ctx.sessions() as s:
        assert not list(s.scalars(select(PendingWrite)))
    assert two.mock.writes == []
    rows = list(csv.DictReader(io.StringIO(two.c.get(f"/api/tags/{two.dog}/matches.csv").text)))
    assert {x["server"] for x in rows} == {"Cabin"} and all(x["original_path"].endswith(".jpg") for x in rows)
    # They train the next run, and don't come back.
    before = two.c.get("/api/tags").json()[0]["positive_count"]
    two.run(full=True)
    assert two.c.get("/api/tags").json()[0]["positive_count"] == before + 3
    assert not {i["asset_id"] for i in two.remote()} & {i["asset_id"] for i in got[:3]}


def test_writer_refuses_other_servers_assets(two):
    from tagger.writes import SafetyError
    two.share()
    two.add()
    two.track_dog()
    two.run()
    key = two.remote()[0]["asset_id"]
    with two.ctx.sessions() as s, pytest.raises(SafetyError):
        two.ctx.writer.request(s, "tag_add", two.w.tags["Dog"], [key])


def test_offline_server_keeps_suggestions_and_catches_up(two):
    two.share()
    sv = two.add()
    two.track_dog()
    two.run()
    before = {i["asset_id"] for i in two.remote()}
    assert before
    with two.ctx.sessions.begin() as s:  # address goes dead, as if switched off
        from tagger.state import Server
        s.get(Server, sv["id"]).db_name = "gone"
    r = two.run()
    assert r["status"] == "partial" and "Not reachable" in r["error_text"]
    assert {i["asset_id"] for i in two.remote()} == before
    assert any(b["id"] == f"server:{sv['id']}" for b in two.c.get("/api/status").json()["banners"])
    with two.ctx.sessions() as s:
        assert not [a for a in s.scalars(select(EmbeddedAsset.asset_id)) if ":" in a]
    with two.ctx.sessions.begin() as s:
        s.get(Server, sv["id"]).db_name = two.other
    r = two.run()  # back: its photos count as new again
    assert r["status"] == "success" and r["assets_scanned"] >= 500 - len(before)
    assert {i["asset_id"] for i in two.remote()} >= before


def test_disable_withdraws_and_delete_never_reuses_the_id(two):
    two.share()
    sv = two.add()
    two.track_dog()
    two.run()
    n = len(two.remote())
    assert n and two.c.get("/api/servers").json()["servers"][0]["pending"] == n
    two.c.patch(f"/api/servers/{sv['id']}", json={"enabled": False})
    assert not two.remote() and two.items()
    two.c.patch(f"/api/servers/{sv['id']}", json={"enabled": True})
    two.run()
    assert two.remote()
    assert two.c.delete(f"/api/servers/{sv['id']}").status_code == 204
    assert not two.remote()
    assert two.add()["id"] > sv["id"]


def test_trashed_on_the_other_server_expires(two):
    two.share()
    two.add()
    two.track_dog()
    two.run()
    key = two.remote()[0]["asset_id"]
    two.su2.execute('UPDATE asset SET "deletedAt" = now() WHERE id = %s', (split_key(key)[1],))
    two.run()
    assert key not in {i["asset_id"] for i in two.remote()}
    with two.ctx.sessions() as s:
        assert s.scalar(select(Suggestion.status).where(Suggestion.asset_id == key)) == "expired"


# ---- thumbnails and secrets --------------------------------------------------------

def test_thumbnails_from_mount_then_api(two, tmp_path):
    two.share()
    sv = two.add()
    two.track_dog()
    two.run()
    it = two.remote()[0]
    aid = split_key(it["asset_id"])[1]
    assert two.c.get(it["thumb"]).status_code == 404  # no source yet
    url = f"/api/servers/{sv['id']}"
    two.c.patch(url, json={"immich_url": "http://cabin", "api_key": "test-key"})
    assert two.c.get(it["thumb"]).content == b"\xff\xd8api-thumb"
    assert two.mock.requests[-1].url.host == "cabin"
    mount = tmp_path / "media-cabin"
    f = mount / f"thumbs/{two.dana}/{aid[:2]}/{aid}-thumbnail.webp"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"cabin-webp")
    assert two.c.patch(url, json={"media_path": "/etc"}).status_code == 422
    assert two.c.patch(url, json={"media_path": str(tmp_path / "data")}).status_code == 422
    assert str(mount) in two.c.get("/api/servers").json()["mounts"]
    assert two.c.patch(url, json={"media_path": str(mount)}).status_code == 200
    assert two.c.get(it["thumb"]).content == b"cabin-webp"
    assert two.c.get(f"/api/thumb/99:{aid}").status_code == 404


def test_server_secrets_stay_put(two):
    sv = two.add(db_password="s3cret-db", immich_url="http://cabin", api_key="s3cret-key")
    url = f"/api/servers/{sv['id']}"
    for r in (two.c.get("/api/servers"), two.c.post(url + "/test"), two.c.get("/api/settings"), two.c.get("/api/status")):
        assert "s3cret" not in r.text
    assert two.c.patch(url, json={"db_host": "evil"}).status_code == 422
    assert two.c.patch(url, json={"immich_url": "http://evil"}).status_code == 422
    assert not any(q.url.host == "evil" for q in two.mock.requests)
    assert two.c.patch(url, json={"name": "Lake"}).json()["name"] == "Lake"


def test_no_changes_during_a_run(two):
    sv = two.add()
    two.ctx.runner.lock.acquire()
    try:
        assert two.c.patch(f"/api/servers/{sv['id']}", json={"enabled": False}).status_code == 409
        assert two.c.delete(f"/api/servers/{sv['id']}").status_code == 409
    finally:
        two.ctx.runner.lock.release()


def test_videos_on_the_other_server_are_marked(two):
    model_name(two.su, "ViT-B-32__openai")
    model_name(two.su2, "ViT-B-32__openai")
    two.su2.execute("UPDATE asset SET type = 'VIDEO' WHERE id = ANY(%s::uuid[])", (sorted(two.dogs),))
    two.add()
    two.track_dog()
    two.run()
    seen = {split_key(i["asset_id"])[1]: i["video"] for i in two.remote()}
    assert seen and all(v == (a in two.dogs) for a, v in seen.items()) and any(seen.values())
    two.su2.execute("UPDATE asset SET type = 'IMAGE'")
    two.run()
    assert not any(i["video"] for i in two.remote())
