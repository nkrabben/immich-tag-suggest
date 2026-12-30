"""Changes Immich accepts and then loses (settle.py). The mock is told what
Immich's background jobs would do: finish with a photo's file, or lose a tag."""

from __future__ import annotations

import time
from datetime import timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from tagger import config, state
from tagger.api.context import build
from tagger.app import create_app
from tagger.state import PendingWrite, WriteCheck
from tests.mock_immich import MockImmich
from tests.pg import Library
from tests.test_tagmove import link, move, names

DDL = """
CREATE TABLE asset_exif ("assetId" uuid PRIMARY KEY, "lockedProperties" varchar[]);
CREATE TABLE asset_job_status ("assetId" uuid PRIMARY KEY, "metadataExtractedAt" timestamptz);
INSERT INTO asset_exif SELECT id FROM asset;
INSERT INTO asset_job_status SELECT id, now() - interval '1 day' FROM asset;
"""


@pytest.fixture
def im(pg, tmp_path):
    lib = Library(8, seed=4)
    me = lib.user("Alice")
    T: dict[str, str] = {}
    for n in ("Inbox", "Place", "Place/Beach", "Place/City", "Who", "Who/Ann", "Who/Bo", "Trips"):
        T[n] = lib.tag(me, n, parent=T.get(n.rpartition("/")[0]))
    rng = np.random.default_rng(1)
    P = {x: lib.asset(me, rng.normal(size=8).astype(np.float32), visibility="locked" if x == "locked" else "timeline")
         for x in ("a", "b", "locked")}
    lib.tag_with(T["Inbox"], P.values())
    pg.create_db("lost")
    su = pg.connect("lost")
    lib.load(su)
    su.execute(DDL)
    cfg = config.load({**pg.env("lost"), "IMMICH_API_KEY": "test-key", "DATA_DIR": str(tmp_path / "data"),
                       "IMMICH_URL": "http://immich", "AUTH_DISABLED": "true"})
    mock = MockImmich(owner_id=me)
    link(mock, lib, pg, "lost")
    ctx = build(cfg, mock.client())
    ctx.scheduler.follower = None  # the tests say when to look
    with TestClient(create_app(cfg, ctx, web_dir=None)) as c:
        c.ctx, c.mock, c.T, c.P, c.su = ctx, mock, T, P, su
        c.put("/api/settings", json={"dry_run": False})
        r = c.put("/api/sort/setup", json={"tag_id": T["Inbox"], "category_ids": [T["Place"], T["Who"]], "untag": True})
        assert r.status_code == 200, r.text
        yield c
    su.close()


def settle(c, *photos) -> None:
    """Immich has read the photos' files again."""
    c.su.execute('UPDATE asset_job_status SET "metadataExtractedAt" = clock_timestamp() WHERE "assetId" = ANY(%s::uuid[])',
                 ([c.P[p] for p in photos],))


def lose(c, tag, photo, back=False) -> None:
    on = c.mock.tag_assets.setdefault(c.T[tag], set())
    (on.add if back else on.discard)(c.P[photo])
    c.mock.after_write()


def tags_of(c, photo) -> set[str]:
    return {n for n, on in names(c).items() if c.P[photo] in on}


def save(c, *photos, place="Place/Beach", who="Who/Ann", **kw):
    r = c.post("/api/sort/save", json={"asset_ids": [c.P[p] for p in photos],
                                       "choices": {c.T["Place"]: c.T[place], c.T["Who"]: c.T[who]}, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def sent(c) -> list[tuple[str, str]]:
    return [(m, p.removeprefix("/api/tags/")) for m, p, _ in c.mock.writes]


def left(c) -> int:
    return c.get("/api/sort/left").json()["left"]


def test_one_change_then_the_removal(im):
    r = save(im, "a", "b")
    assert not r["failed"] and r["applied"] == 6 and r["queued"] == 0
    assert sent(im) == [("PUT", "assets")]  # both tags at once
    assert tags_of(im, "a") == {"Inbox", "Place/Beach", "Who/Ann"}
    assert left(im) == 1 and im.get("/api/sort").json()["still_tagged"] == 0  # done, as far as the user is concerned
    im.ctx.follower.tick()
    assert len(sent(im)) == 1  # Immich isn't done with the file
    settle(im, "a")
    im.ctx.follower.tick()
    assert tags_of(im, "a") == {"Place/Beach", "Who/Ann"} and "Inbox" in tags_of(im, "b")
    settle(im, "a", "b")
    im.ctx.follower.tick()
    settle(im, "b")
    im.ctx.follower.tick()
    assert tags_of(im, "b") == {"Place/Beach", "Who/Ann"} and len(sent(im)) == 3
    with im.ctx.sessions() as s:
        assert not list(s.scalars(select(WriteCheck)))
        assert {w.status for w in s.scalars(select(PendingWrite))} == {"applied"}


def test_busy_file_is_not_settled(im):
    save(im, "a")
    settle(im, "a")
    im.su.execute("""UPDATE asset_exif SET "lockedProperties" = '{tags}'""")
    im.ctx.follower.tick()
    assert "Inbox" in tags_of(im, "a")
    # Immich never gets to it, e.g. a read-only folder: not held up for ever.
    with im.ctx.sessions.begin() as s:
        s.execute(update(WriteCheck).values(sent_at=WriteCheck.sent_at))
        for c in s.scalars(select(WriteCheck)):
            c.sent_at -= timedelta(seconds=61)
    im.ctx.follower.tick()
    assert tags_of(im, "a") == {"Place/Beach", "Who/Ann"}


def test_lost_tag_is_sent_again(im):
    save(im, "a")
    lose(im, "Who/Ann", "a")
    settle(im, "a")
    assert left(im) == 2  # b and the locked one: no flicker while it is being looked after
    im.ctx.follower.tick()
    assert tags_of(im, "a") == {"Inbox", "Place/Beach", "Who/Ann"}  # back, and Inbox waits for it
    settle(im, "a")
    im.ctx.follower.tick()
    assert tags_of(im, "a") == {"Place/Beach", "Who/Ann"}
    # The removal can be lost as well: that is the photo that comes back.
    lose(im, "Inbox", "a", back=True)
    settle(im, "a")
    im.ctx.follower.tick()
    assert tags_of(im, "a") == {"Place/Beach", "Who/Ann"}


def test_gives_up_and_says_so(im):
    save(im, "a")
    for _ in range(3):
        lose(im, "Who/Ann", "a")
        settle(im, "a")
        im.ctx.follower.tick()
    assert tags_of(im, "a") == {"Inbox", "Place/Beach"}  # Inbox stays: the photo isn't done
    errors = [i["error_text"] for i in im.get("/api/pending-writes?status=failed").json()["items"]]
    assert len(errors) == 2 and any("gone again" in e for e in errors) and any("kept" in e for e in errors)
    assert left(im) == 3


def test_undo_before_and_after_the_removal(im):
    r = save(im, "a")
    assert im.post("/api/sort/undo", json={"action_id": r["action_id"]}).status_code == 200
    assert left(im) == 3
    for _ in range(4):
        settle(im, "a")
        im.ctx.follower.tick()
    assert tags_of(im, "a") == {"Inbox"}
    r = save(im, "a")
    for _ in range(2):
        settle(im, "a")
        im.ctx.follower.tick()
    assert "Inbox" not in tags_of(im, "a")
    im.post("/api/sort/undo", json={"action_id": r["action_id"]})
    for _ in range(4):
        settle(im, "a")
        im.ctx.follower.tick()
    assert tags_of(im, "a") == {"Inbox"}


def test_changing_back_drops_the_waiting_removal(im):
    im.post("/api/copy", json={"asset_ids": [im.P["a"]], "tag_ids": [im.T["Place/Beach"]]})
    settle(im, "a")
    im.ctx.follower.tick()
    beach, city, a = im.T["Place/Beach"], im.T["Place/City"], im.P["a"]
    im.post("/api/copy", json={"asset_ids": [a], "tag_ids": [city], "remove": {a: [beach]}})
    assert "Place/Beach" in tags_of(im, "a")  # waiting to go
    im.post("/api/copy", json={"asset_ids": [a], "tag_ids": [beach], "remove": {a: [city]}})
    for _ in range(3):
        settle(im, "a")
        im.ctx.follower.tick()
    assert tags_of(im, "a") == {"Inbox", "Place/Beach"}


def test_locked_photo_still_gets_its_reason(im):
    r = save(im, "a", "locked")
    assert {f["asset_id"] for f in r["failed"]} == {im.P["locked"]} and "Locked" in r["failed"][0]["error"]
    assert tags_of(im, "a") >= {"Place/Beach", "Who/Ann"}


def test_dry_run_turned_on_meanwhile(im):
    save(im, "a")
    im.put("/api/settings", json={"dry_run": True})
    n = len(sent(im))
    settle(im, "a")
    im.ctx.follower.tick()
    assert len(sent(im)) == n
    assert [i["kind"] for i in im.get("/api/pending-writes").json()["items"]] == ["tag_remove"]


def test_move_waits_until_the_old_tag_is_off(im, monkeypatch):
    save(im, "a")
    settle(im, "a")
    im.ctx.follower.tick()
    settle(im, "a")
    im.ctx.follower.tick()
    real = im.ctx.follower.tick
    seen = []

    def tick():
        seen.append(names(im)["Place/Beach"] & {im.P["a"]})
        settle(im, "a")
        real()
    monkeypatch.setattr(im.ctx.follower, "tick", tick)
    monkeypatch.setattr("tagger.settle.time.sleep", lambda _: None)
    s = move(im, "Place/Beach", "Trips", "Beach", delete_old=True)
    assert s["state"] == "done" and s["deleted"] == 1 and seen and seen[0]
    assert "Place/Beach" not in names(im) and names(im)["Trips/Beach"] == {im.P["a"]}


def test_scheduler_looks_by_itself(im, monkeypatch):
    monkeypatch.setattr("tagger.scheduler.EVERY", 0.1)
    im.ctx.scheduler.shutdown()
    from tagger.scheduler import Scheduler
    sch = Scheduler(im.ctx.runner, im.ctx.sessions, im.ctx.follower)
    sch.start()
    try:
        save(im, "a")
        for _ in range(50):
            settle(im, "a")
            if tags_of(im, "a") == {"Place/Beach", "Who/Ann"}:
                break
            time.sleep(0.1)
        assert tags_of(im, "a") == {"Place/Beach", "Who/Ann"}
    finally:
        sch.shutdown()


def test_past_losses_are_listed(im):
    save(im, "a", "b")
    with im.ctx.sessions.begin() as s:  # as recorded by an earlier version: no checks, Inbox gone
        s.query(WriteCheck).delete()
        for w in s.scalars(select(PendingWrite)):
            w.status = "applied"
        assert state.get_setting(s, "dry_run") is False
    assert im.get("/api/lost").json() == {"tags": []}
    lose(im, "Who/Ann", "a")
    lose(im, "Who/Ann", "b")
    lose(im, "Place/Beach", "b")
    d = {t["name"]: {a for a, _ in t["photos"]} for t in im.get("/api/lost").json()["tags"]}
    a, b = im.P["a"], im.P["b"]
    assert d == {"Who/Ann": {a, b}, "Place/Beach": {b}}
    assert im.post("/api/lost/restore", json={"tag_id": im.T["Who/Ann"], "asset_ids": [a]}).json()["restored"] == 1
    assert "Who/Ann" in tags_of(im, "a")
    assert im.post("/api/lost/dismiss", json={"tag_id": im.T["Who/Ann"], "asset_ids": [b]}).status_code == 200
    assert [t["name"] for t in im.get("/api/lost").json()["tags"]] == ["Place/Beach"]
    # Only for what is listed.
    assert im.post("/api/lost/restore", json={"tag_id": im.T["Trips"], "asset_ids": [a]}).status_code == 409
