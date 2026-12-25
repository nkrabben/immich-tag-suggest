"""Sort: one tag per category for photos carrying a chosen tag."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tagger import categories, config
from tagger.api.context import build
from tagger.app import create_app
from tagger.state import PendingWrite
from tests.mock_immich import MockImmich
from tests.pg import Library
from tests.synth import make_embeddings

T0 = datetime(2025, 1, 1, tzinfo=UTC)


@dataclass
class W:
    lib: Library
    a: str
    b: str
    tags: dict[str, str] = field(default_factory=dict)
    truth: dict[str, tuple[str, str]] = field(default_factory=dict)  # inbox photo -> (place, subject)


def build_sort_world() -> W:
    """Topics 0-3 are places and 8-11 subjects; a photo is a blend of one of each."""
    vecs, topics = make_embeddings(3000, 12, seed=5)
    by = [vecs[topics == t] for t in range(12)]
    lib = Library(512, seed=5)
    w = W(lib, lib.user("Alice"), lib.user("Bob"))
    place, subject = ["Beach", "Home", "City", "Forest"], ["Dog", "Food", "People", "Car"]

    def tag(name: str, parent: str | None = None) -> str:
        w.tags[name] = lib.tag(w.a, name, parent=w.tags[parent] if parent else None)
        return w.tags[name]

    for root, kids in (("Place", place), ("Subject", subject)):
        tag(root)
        for k in kids:
            tag(f"{root}/{k}", root)
    tag("Place/Moon", "Place")  # no photos yet: can be picked, never recommended
    tag("Place/Abroad", "Place")  # a parent itself: not an option of Place
    tag("Place/Abroad/Paris", "Place/Abroad")
    tag("Outer")
    tag("Outer/Inner", "Outer")
    tag("Outer/Inner/Leaf", "Outer/Inner")
    tag("Empty")
    tag("Inbox")
    n = 0

    def photo(p: int, q: int, owner: str) -> str:
        nonlocal n
        v = by[p][n % len(by[p])] + by[8 + q][(n * 7) % len(by[8 + q])]
        n += 1
        return lib.asset(owner, (v / np.linalg.norm(v)).astype(np.float32), created=T0 + timedelta(minutes=n))

    rng = np.random.default_rng(3)
    for _ in range(240):
        p, q = rng.integers(4), rng.integers(4)
        aid = photo(p, q, w.a)
        lib.tag_with(w.tags[f"Place/{place[p]}"], [aid])
        lib.tag_with(w.tags[f"Subject/{subject[q]}"], [aid])
    for _ in range(60):
        p, q = rng.integers(4), rng.integers(4)
        aid = photo(p, q, w.a)
        w.truth[aid] = (w.tags[f"Place/{place[p]}"], w.tags[f"Subject/{subject[q]}"])
    lib.tag_with(w.tags["Inbox"], w.truth)
    lib.tag_with(w.tags["Inbox"], [photo(0, 0, w.b)])  # Bob's: can't be tagged, so not offered
    return w


@pytest.fixture(scope="module")
def sw(pg):
    w = build_sort_world()
    pg.create_db("sortworld")
    with pg.connect("sortworld") as c:
        w.lib.load(c)
    return w


@pytest.fixture
def sc(pg, sw, tmp_path):
    cfg = config.load({**pg.env("sortworld"), "IMMICH_API_KEY": "test-key", "DATA_DIR": str(tmp_path / "data"),
                       "IMMICH_URL": "http://immich", "AUTH_DISABLED": "true"})
    mock = MockImmich(owner_id=sw.a)
    mock.tags = {t: {"id": t, "name": n, "value": n, "parentId": None} for n, t in sw.tags.items()}
    ctx = build(cfg, mock.client())
    with TestClient(create_app(cfg, ctx, web_dir=None)) as c:
        c.ctx, c.mock = ctx, mock
        yield c


def configure(c, sw, cats=("Place", "Subject")) -> None:
    r = c.put("/api/sort/setup", json={"tag_id": sw.tags["Inbox"], "category_ids": [sw.tags[x] for x in cats]})
    assert r.status_code == 200, r.text


def choose(item, truth) -> dict:
    return dict(zip(item["answers"], truth))


def test_setup_is_checked(sc, sw):
    assert sc.get("/api/sort").json() == {"configured": False}
    t = sw.tags
    for tag, cats, why in (("Inbox", ["Empty"], "no tags directly under it"),
                           ("Inbox", ["Outer"], "no tags directly under it"), ("Inbox", ["Inbox"], "can't be a category"),
                           ("Place", ["Place"], "can't be a category")):
        r = sc.put("/api/sort/setup", json={"tag_id": t[tag], "category_ids": [t[x] for x in cats]})
        assert r.status_code == 422 and why in r.json()["detail"]
    assert sc.put("/api/sort/setup", json={"category_ids": [t["Place"]]}).status_code == 422
    configure(sc, sw)
    s = sc.get("/api/sort/setup").json()
    assert s["tag_id"] == t["Inbox"] and s["category_ids"] == [t["Place"], t["Subject"]]
    opts = {x["name"]: {o["name"] for o in x["options"]} for x in s["tags"] if x["options"]}
    assert opts == {"Place": {"Beach", "Home", "City", "Forest", "Moon"}, "Place/Abroad": {"Paris"},
                    "Subject": {"Dog", "Food", "People", "Car"}, "Outer/Inner": {"Leaf"}}


def test_nested_parents_are_separate_categories(sc, sw):
    configure(sc, sw, cats=("Place", "Place/Abroad"))
    d = sc.get("/api/sort").json()
    assert [[o["name"] for o in c["options"]] for c in d["categories"]][1] == ["Paris"]
    it = d["items"][0]
    paris = sw.tags["Place/Abroad/Paris"]
    r = sc.post("/api/sort/save", json={"asset_id": it["asset_id"], "choices": choose(it, (paris, None))})
    assert r.status_code == 409  # Paris isn't directly under Place
    r = sc.post("/api/sort/save", json={"asset_id": it["asset_id"], "choices": choose(it, (None, paris))})
    assert r.status_code == 200 and r.json()["queued"] == 1


def test_recommendations(sc, sw):
    configure(sc, sw)
    d = sc.get("/api/sort", params={"limit": 100}).json()
    assert d["left"] == d["total"] == 60  # Bob's photo isn't offered
    assert [c["name"] for c in d["categories"]] == ["Place", "Subject"]
    assert {o["name"] for o in d["categories"][0]["options"]} == {"Beach", "Home", "City", "Forest", "Moon"}
    picked = right = 0
    for it in d["items"]:
        for ans, truth in zip(it["answers"].values(), sw.truth[it["asset_id"]]):
            assert sw.tags["Place/Moon"] not in ans["top"]
            if ans["pick"]:
                picked += 1
                right += ans["pick"] == truth
    print(f"preselected {picked}/120, right {right}")
    assert picked >= 60 and right / picked >= 0.8


def test_paging_covers_every_photo_once(sc, sw):
    configure(sc, sw)
    seen, cur = [], None
    while True:
        d = sc.get("/api/sort", params={"limit": 25, **({"cursor": cur} if cur else {})}).json()
        seen += [i["asset_id"] for i in d["items"]]
        cur = d["next"]
        if not cur:
            break
    assert len(seen) == 60 and set(seen) == set(sw.truth)


def test_dry_run_save_and_undo(sc, sw):
    configure(sc, sw)
    it = sc.get("/api/sort").json()["items"][0]
    a, (place, subject) = it["asset_id"], sw.truth[it["asset_id"]]
    cat = list(it["answers"])
    r = sc.post("/api/sort/save", json={"asset_id": a, "choices": {cat[0]: place}})
    assert r.status_code == 409 and "Subject" in r.json()["detail"]
    r = sc.post("/api/sort/save", json={"asset_id": a, "choices": {cat[0]: subject, cat[1]: None}})
    assert r.status_code == 409  # a tag from another category
    r = sc.post("/api/sort/save", json={"asset_id": a, "choices": {cat[0]: place, cat[1]: None}}).json()
    assert r["queued"] == 1 and not r["failed"] and sc.mock.writes == []
    d = sc.get("/api/sort", params={"limit": 100}).json()
    assert d["left"] == 59 and a not in [i["asset_id"] for i in d["items"]]
    assert sc.post("/api/sort/save", json={"asset_id": a, "choices": {}}).status_code == 409  # already sorted

    assert sc.post("/api/sort/undo", json={"action_id": r["action_id"] + 1}).status_code == 409
    assert sc.post("/api/sort/undo", json={"action_id": r["action_id"]}).status_code == 200
    assert sc.get("/api/sort").json()["left"] == 60
    with sc.ctx.sessions() as s:
        assert [w.status for w in s.scalars(select(PendingWrite))] == ["discarded"]


def test_discarded_choice_is_asked_again(sc, sw):
    configure(sc, sw)
    it = sc.get("/api/sort").json()["items"][0]
    sc.post("/api/sort/save", json={"asset_id": it["asset_id"], "choices": choose(it, (sw.tags["Place/Moon"], None))})
    assert sc.get("/api/sort").json()["left"] == 59
    sc.post("/api/pending-writes/discard")
    d = sc.get("/api/sort").json()
    ans = next(i for i in d["items"] if i["asset_id"] == it["asset_id"])["answers"]
    assert not ans[sw.tags["Place"]]["tagged"] and ans[sw.tags["Subject"]]["none"]


def test_live_adds_tags_and_never_removes_the_sorted_one(sc, sw, pg):
    sc.put("/api/settings", json={"dry_run": False})
    configure(sc, sw)
    it = sc.get("/api/sort").json()["items"][0]
    a, truth = it["asset_id"], sw.truth[it["asset_id"]]
    r = sc.post("/api/sort/save", json={"asset_id": a, "choices": choose(it, truth)}).json()
    assert r["applied"] == 2
    assert [(m, ids) for m, _, ids in sc.mock.writes] == [("PUT", [a]), ("PUT", [a])]
    assert not any(sw.tags["Inbox"] in p for _, p, _ in sc.mock.writes)
    # The mock doesn't touch Postgres: play Immich's part, then check the photo is done.
    with pg.connect("sortworld") as c:
        c.cursor().executemany("INSERT INTO tag_asset VALUES (%s, %s)", [(a, t) for t in truth])
        try:
            assert sc.get("/api/sort").json()["left"] == 59
        finally:
            c.execute('DELETE FROM tag_asset WHERE "assetsId" = %s AND "tagsId" = ANY(%s::uuid[])', (a, list(truth)))
    assert sc.post("/api/sort/undo", json={"action_id": r["action_id"]}).status_code == 200
    assert [m for m, _, _ in sc.mock.writes] == ["PUT", "PUT", "DELETE", "DELETE"]


def test_failed_write_is_asked_again(sc, sw):
    sc.put("/api/settings", json={"dry_run": False})
    configure(sc, sw, cats=("Place",))
    it = sc.get("/api/sort").json()["items"][0]
    sc.mock.locked_assets.add(it["asset_id"])
    r = sc.post("/api/sort/save", json={"asset_id": it["asset_id"], "choices": choose(it, sw.truth[it["asset_id"]])}).json()
    assert "Locked" in r["failed"][0]["error"]
    assert sc.get("/api/sort").json()["left"] == 60


def test_train_edge_cases():
    rng = np.random.default_rng(0)
    v = lambda c, n: categories.l2_normalize(c + 0.3 * rng.normal(size=(n, 16)))  # noqa: E731
    a, b = np.eye(16)[0], np.eye(16)[1]
    assert categories.train({"x": v(a, 2)}) is None
    one = categories.train({"x": v(a, 5), "y": v(b, 2)})
    assert one.tags == ["x"] and one.rank(v(a, 1))[0] == (["x"], None)  # nothing to compare with
    two = categories.train({"x": v(3 * a, 5), "y": v(3 * b, 5)})
    assert two.rank(categories.l2_normalize(np.stack([a, b, np.eye(16)[7]])))[2][1] is None  # like neither
    assert [r[0][0] for r in two.rank(np.stack([a, b]))] == ["x", "y"]
