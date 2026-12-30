"""Rename, move and combine tags. The mocked Immich copies its state to Postgres
after every write, as the move checks there what is left on the old tags."""

from __future__ import annotations

import time

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tagger import config, tagmove
from tagger.api.context import build
from tagger.app import create_app
from tagger.state import ActionLog, SortAnswer, TrackedTag, get_setting
from tests.mock_immich import MockImmich
from tests.pg import Library


def link(mock: MockImmich, lib: Library, pg, name: str) -> None:
    """Give the mock the library's tags, and Postgres whatever the mock is told."""
    mock.tags = {t.id: {"id": t.id, "name": t.value.rsplit("/", 1)[-1], "value": t.value, "parentId": t.parent, "color": None}
                 for t in lib.tags.values() if t.user == mock.owner_id}
    for a, t in lib.tag_assets:
        mock.tag_assets.setdefault(t, set()).add(a)
    mock.locked_assets = {a.id for a in lib.assets.values() if a.visibility == "locked"}

    def sync() -> None:
        with pg.connect(name) as c, c.transaction():
            c.execute("DELETE FROM tag_asset")
            c.execute("DELETE FROM tag_closure")
            c.execute("DELETE FROM tag")
            for t in sorted(mock.tags.values(), key=lambda t: t["value"].count("/")):
                c.execute("INSERT INTO tag VALUES (%s, %s, %s, %s)", (t["id"], mock.owner_id, t["value"], t["parentId"]))
                up = t["id"]
                while up:
                    c.execute("INSERT INTO tag_closure VALUES (%s, %s)", (up, t["id"]))
                    up = mock.tags[up]["parentId"]
            c.cursor().executemany("INSERT INTO tag_asset VALUES (%s, %s)", [(a, t) for t, on in mock.tag_assets.items() for a in on])
    mock.after_write = sync


@pytest.fixture
def mv(pg, tmp_path):
    lib = Library(8, seed=2)
    me = lib.user("Alice")
    T: dict[str, str] = {}
    for n in ("Inbox", "Place", "Place/Beach", "Place/Beach/Nude", "Place/Beach/suggested", "Place/City", "Trips", "Trips/beach", "Trips/beach/Sand", "Solo"):
        T[n] = lib.tag(me, n, parent=T.get(n.rpartition("/")[0]))
    rng = np.random.default_rng(1)
    new = lambda **k: lib.asset(me, rng.normal(size=8).astype(np.float32), **k)  # noqa: E731
    P = {"a": new(), "b": new(), "trash": new(trashed=True), "hidden": new(visibility="hidden"), "both": new(), "nude": new(), "city": new()}
    lib.tag_with(T["Place/Beach"], [P[x] for x in ("a", "b", "trash", "hidden", "both")])
    lib.tag_with(T["Place/Beach/Nude"], [P["nude"]])
    lib.tag_with(T["Place/City"], [P["city"]])
    lib.tag_with(T["Trips/beach"], [P["both"]])
    pg.create_db("moves")
    with pg.connect("moves") as c:
        lib.load(c)
    cfg = config.load({**pg.env("moves"), "IMMICH_API_KEY": "test-key", "DATA_DIR": str(tmp_path / "data"),
                       "IMMICH_URL": "http://immich", "AUTH_DISABLED": "true"})
    mock = MockImmich(owner_id=me)
    link(mock, lib, pg, "moves")
    ctx = build(cfg, mock.client())
    with TestClient(create_app(cfg, ctx, web_dir=None)) as c:
        c.ctx, c.mock, c.T, c.P = ctx, mock, T, P
        c.put("/api/settings", json={"dry_run": False})
        yield c


def names(c) -> dict[str, set[str]]:
    return {t["value"]: set(c.mock.tag_assets.get(i, ())) for i, t in c.mock.tags.items()}


def move(c, tag, parent, name, **kw) -> dict:
    where = {"tag_id": c.T[tag], "parent_id": c.T[parent] if parent else None, "name": name}
    p = c.post("/api/tag-move/plan", json=where)
    assert p.status_code == 200, p.text
    combine = [t["to"] for t in p.json()["tags"] if t["combine"]]
    r = c.post("/api/tag-move", json={**where, "combine": combine, **kw})
    assert r.status_code == 202, r.text
    while (s := c.get("/api/tag-move").json())["state"] == "running":
        time.sleep(0.02)
    return s


def test_rename_in_place(mv):
    T = mv.T
    mv.post("/api/tags", json={"immich_tag_id": T["Place/Beach"]})
    mv.put("/api/settings", json={"exclude_tag_ids": [T["Place/City"]]})
    before = names(mv)
    s = move(mv, "Place", None, "Places")
    assert s["state"] == "done" and s["new_id"] == T["Place"]
    assert names(mv) == {n.replace("Place", "Places", 1) if n.startswith("Place") else n: v for n, v in before.items()}
    assert [m for m, _, _ in mv.mock.writes] == ["PATCH"]
    with mv.ctx.sessions() as db:
        assert db.scalar(select(TrackedTag.name)) == "Places/Beach"
        assert get_setting(db, "exclude_tags") == [{"id": T["Place/City"], "name": "Places/City"}]


def test_rename_immich_too_old(mv):
    # Immich 2 takes the request and leaves the name as it was.
    mv.mock.handle = lambda req, real=mv.mock.handle: (
        real(req) if req.method not in ("PATCH", "PUT") else __import__("httpx").Response(200, json={"value": "Solo"}))
    s = move(mv, "Solo", None, "Alone")
    assert s["state"] == "failed" and "didn't rename" in s["error"]


def test_plan_refuses(mv):
    T = mv.T
    plan = lambda tag, parent, name: mv.post("/api/tag-move/plan", json={"tag_id": T[tag], "parent_id": parent and T[parent], "name": name})  # noqa: E731
    for args, why in ((("Place", None, "Place"), "where it is now"), (("Place", "Place/Beach", "x"), "inside itself"),
                      (("Place", "Place", "x"), "inside itself"), (("Solo", None, "a/b"), "slash"), (("Solo", None, " "), "1 to 100"),
                      (("Solo", None, "Suggested"), "used by this app"), (("Solo", "Place/Beach/suggested", "x"), "parent no longer"),
                      (("Place/Beach/suggested", None, "x"), "no longer exists")):
        r = plan(*args)
        assert r.status_code == 409 and why in r.json()["detail"], args
    assert mv.mock.writes == []


def test_dry_run_only_previews(mv):
    mv.put("/api/settings", json={"dry_run": True})
    where = {"tag_id": mv.T["Solo"], "parent_id": mv.T["Trips"], "name": "Solo"}
    p = mv.post("/api/tag-move/plan", json=where).json()
    assert p["dry_run"] and p["kind"] == "move" and p["tags"] == [{"from": "Solo", "to": "Trips/Solo", "combine": False}]
    r = mv.post("/api/tag-move", json=where)
    assert r.status_code == 409 and "Dry run" in r.json()["detail"] and mv.mock.writes == []
    assert not mv.ctx.runner.lock.locked()


def test_move_takes_everything_along(mv, pg, monkeypatch):
    monkeypatch.setattr(tagmove, "BATCH", 2)
    T, P = mv.T, mv.P
    mv.mock.tags[T["Place/Beach"]]["color"] = "#ff0000"
    mv.post("/api/tags", json={"immich_tag_id": T["Place/Beach"]})
    mv.put("/api/settings", json={"exclude_tag_ids": [T["Place/Beach/Nude"]]})
    mv.put("/api/sort/setup", json={"tag_id": T["Inbox"], "category_ids": [T["Place"], T["Place/Beach"]], "multi_ids": [T["Place/Beach"]]})
    with mv.ctx.sessions.begin() as s:
        a = ActionLog(suggestion_ids=[], decision="sort", writes_performed=[])
        s.add(a)
        s.flush()
        s.add(SortAnswer(asset_id=P["city"], category_id=T["Place/Beach"], action_id=a.id))
        s.scalar(select(TrackedTag)).suggested_tag_id = T["Place/Beach/suggested"]
        old_action = a.id
    on = names(mv)
    s = move(mv, "Place/Beach", None, "Shore", delete_old=True)
    assert s["state"] == "done" and s["moved"] == s["total"] == s["done"] == 6 and s["kept"] == [] and s["deleted"] == 3
    after = names(mv)
    # Trashed and hidden photos too: deleting the old tag would have lost theirs.
    assert after["Shore"] == on["Place/Beach"] and after["Shore/Nude"] == {P["nude"]} and "Shore/suggested" in after
    assert not any(n.startswith("Place/Beach") for n in after) and after["Place/City"] == {P["city"]}
    id_ = {t["value"]: i for i, t in mv.mock.tags.items()}
    assert mv.mock.tags[id_["Shore"]]["color"] == "#ff0000" and s["new_id"] == id_["Shore"]
    with mv.ctx.sessions() as db:
        t = db.scalar(select(TrackedTag))
        assert (t.immich_tag_id, t.name, t.suggested_tag_id) == (id_["Shore"], "Shore", id_["Shore/suggested"])
        assert get_setting(db, "exclude_tags") == [{"id": id_["Shore/Nude"], "name": "Shore/Nude"}]
        conf = get_setting(db, "sort")
        assert conf["category_ids"] == [T["Place"], id_["Shore"]] and conf["multi_ids"] == [id_["Shore"]]
        assert db.scalar(select(SortAnswer.category_id)) == id_["Shore"]
    # What came before can't be undone any more: its tags may be gone.
    assert mv.post("/api/sort/undo", json={"action_id": old_action}).status_code == 409
    assert not mv.ctx.runner.lock.locked()


def test_combine_keeps_old_tags_unless_told(mv):
    T, P = mv.T, mv.P
    where = {"tag_id": T["Place/Beach"], "parent_id": T["Trips"], "name": "Beach"}
    p = mv.post("/api/tag-move/plan", json=where).json()
    assert p["kind"] == "combine" and p["to"] == "Trips/beach" and p["photos"] == 6
    assert [(t["to"], t["combine"]) for t in p["tags"]] == [("Trips/beach", True), ("Trips/beach/Nude", False)]
    # The page has to have shown that.
    r = mv.post("/api/tag-move", json=where)
    assert r.status_code == 409 and "changed" in r.json()["detail"]
    s = move(mv, "Place/Beach", "Trips", "Beach")
    after = names(mv)
    assert s["state"] == "done" and s["deleted"] == 0 and s["new_id"] == T["Trips/beach"]
    assert after["Trips/beach"] == {P[x] for x in ("a", "b", "trash", "hidden", "both")} and after["Trips/beach/Nude"] == {P["nude"]}
    assert after["Place/Beach"] == after["Place/Beach/Nude"] == set()


def test_locked_photos_keep_the_old_tag(mv, pg):
    T, P = mv.T, mv.P
    with pg.connect("moves") as c:
        c.execute("UPDATE asset SET visibility = 'locked' WHERE id = %s", (P["nude"],))
    mv.mock.locked_assets = {P["nude"]}
    s = move(mv, "Place/Beach", None, "Shore", delete_old=True)
    after = names(mv)
    # The tag it is on stays, and so does the one above: deleting that takes both.
    assert s["state"] == "done" and s["kept"] == ["Place/Beach/Nude"] and s["deleted"] == 1
    assert after["Place/Beach/Nude"] == {P["nude"]} and "Place/Beach" in after and len(after["Shore"]) == 5
    # Refused one by one, for another reason: kept as well.
    mv.mock.locked_assets = {P["nude"], P["a"]}
    mv.T["Shore"] = s["new_id"]
    s = move(mv, "Shore", "Trips", "Shore", delete_old=True)
    assert s["failed"] == 1 and s["kept"] == ["Shore"] and names(mv)["Shore"] == {P["a"]}


def test_stops_when_immich_refuses_and_can_go_on(mv):
    T, P = mv.T, mv.P
    real = mv.mock.handle
    import httpx
    mv.mock.handle = lambda req: httpx.Response(403, text="tag.asset missing") if req.url.path.endswith("/assets") else real(req)
    on = names(mv)["Place/Beach"]
    s = move(mv, "Place/Beach", None, "Shore", delete_old=True)
    assert s["state"] == "failed" and "nothing lost" in s["error"] and names(mv)["Place/Beach"] == on
    assert not mv.ctx.runner.lock.locked()
    mv.mock.handle = real
    s = move(mv, "Place/Beach", None, "Shore", delete_old=True)  # Shore exists by now: goes on there
    assert s["state"] == "done" and names(mv)["Shore"] == on and "Place/Beach" not in names(mv)


def test_delete_refused(mv):
    real = mv.mock.handle
    import httpx
    mv.mock.handle = lambda req: httpx.Response(403, text="no tag.delete") if req.method == "DELETE" and not req.url.path.endswith("/assets") else real(req)
    s = move(mv, "Place/City", None, "Town", delete_old=True)
    assert s["state"] == "done" and s["deleted"] == 0 and "tag.delete" in s["delete_error"] and names(mv)["Place/City"] == set()
