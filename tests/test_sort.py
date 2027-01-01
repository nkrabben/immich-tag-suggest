"""Sort: one tag per category for photos carrying a chosen tag."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tagger import chooser, config
from tagger.api.context import build
from tagger.app import create_app
from tagger.scorer import l2_normalize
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
    burst: dict[str, str] = field(default_factory=dict)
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
    # Burst: 4 shots of one thing, something else in between, and the same thing an hour later.
    tag("Burst")
    base = by[0][0] + by[8][0]
    for name, v, minute in (*((f"s{i}", base, 5000 + i) for i in range(4)), ("other", by[2][0] + by[10][0], 5002.5), ("later", base, 5070)):
        v = v / np.linalg.norm(v) + 0.15 * rng.normal(size=512) / np.sqrt(512)
        w.burst[name] = lib.asset(w.a, (v / np.linalg.norm(v)).astype(np.float32), created=T0 + timedelta(minutes=minute))
    lib.tag_with(w.tags["Burst"], w.burst.values())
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


def configure(c, sw, cats=("Place", "Subject"), tag="Inbox", untag=False) -> None:
    r = c.put("/api/sort/setup", json={"tag_id": sw.tags[tag], "category_ids": [sw.tags[x] for x in cats], "untag": untag})
    assert r.status_code == 200, r.text


def aid(item) -> str:
    (photo,) = item["photos"]
    return photo["asset_id"]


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
    r = sc.post("/api/sort/save", json={"asset_ids": [aid(it)], "choices": choose(it, (paris, None))})
    assert r.status_code == 409  # Paris isn't directly under Place
    r = sc.post("/api/sort/save", json={"asset_ids": [aid(it)], "choices": choose(it, (None, paris))})
    assert r.status_code == 200 and r.json()["queued"] == 1


def test_recommendations(sc, sw):
    configure(sc, sw)
    d = sc.get("/api/sort", params={"limit": 100}).json()
    assert d["left"] == d["total"] == 60  # Bob's photo isn't offered
    assert [c["name"] for c in d["categories"]] == ["Place", "Subject"]
    assert {o["name"] for o in d["categories"][0]["options"]} == {"Beach", "Home", "City", "Forest", "Moon"}
    picked = right = 0
    for it in d["items"]:
        for ans, truth in zip(it["answers"].values(), sw.truth[aid(it)]):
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
        seen += [aid(i) for i in d["items"]]
        cur = d["next"]
        if not cur:
            break
    assert len(seen) == 60 and set(seen) == set(sw.truth)


def test_dry_run_save_and_undo(sc, sw):
    configure(sc, sw)
    it = sc.get("/api/sort").json()["items"][0]
    a, (place, subject) = aid(it), sw.truth[aid(it)]
    cat = list(it["answers"])
    r = sc.post("/api/sort/save", json={"asset_ids": [a], "choices": {cat[0]: place}})
    assert r.status_code == 409 and "Subject" in r.json()["detail"]
    r = sc.post("/api/sort/save", json={"asset_ids": [a], "choices": {cat[0]: subject, cat[1]: None}})
    assert r.status_code == 409  # a tag from another category
    r = sc.post("/api/sort/save", json={"asset_ids": [a], "choices": {cat[0]: place, cat[1]: None}}).json()
    assert r["queued"] == 1 and not r["failed"] and sc.mock.writes == []
    d = sc.get("/api/sort", params={"limit": 100}).json()
    assert d["left"] == 59 and a not in [aid(i) for i in d["items"]]
    assert sc.post("/api/sort/save", json={"asset_ids": [a], "choices": {}}).status_code == 409  # already sorted

    assert sc.post("/api/sort/undo", json={"action_id": r["action_id"] + 1}).status_code == 409
    assert sc.post("/api/sort/undo", json={"action_id": r["action_id"]}).status_code == 200
    assert sc.get("/api/sort").json()["left"] == 60
    with sc.ctx.sessions() as s:
        assert [w.status for w in s.scalars(select(PendingWrite))] == ["discarded"]


def test_discarded_choice_is_asked_again(sc, sw):
    configure(sc, sw)
    it = sc.get("/api/sort").json()["items"][0]
    sc.post("/api/sort/save", json={"asset_ids": [aid(it)], "choices": choose(it, (sw.tags["Place/Moon"], None))})
    assert sc.get("/api/sort").json()["left"] == 59
    sc.post("/api/pending-writes/discard")
    d = sc.get("/api/sort").json()
    ans = next(i for i in d["items"] if aid(i) == aid(it))["answers"]
    assert not ans[sw.tags["Place"]]["tagged"] and ans[sw.tags["Subject"]]["none"]


def test_live_keeps_the_sorted_tag_when_told_to(sc, sw, pg):
    sc.put("/api/settings", json={"dry_run": False})
    configure(sc, sw)
    it = sc.get("/api/sort").json()["items"][0]
    a, truth = aid(it), sw.truth[aid(it)]
    r = sc.post("/api/sort/save", json={"asset_ids": [a], "choices": choose(it, truth)}).json()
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


def test_several_tags_where_allowed(sc, sw):
    place, subject, dog, car = (sw.tags[t] for t in ("Place", "Subject", "Subject/Dog", "Subject/Car"))
    body = {"tag_id": sw.tags["Inbox"], "category_ids": [place, subject], "untag": False}
    # Only categories of the setup are kept.
    r = sc.put("/api/sort/setup", json={**body, "multi_ids": [subject, sw.tags["Outer/Inner"]]}).json()
    assert r["multi_ids"] == [subject]
    d = sc.get("/api/sort").json()
    assert [c["multi"] for c in d["categories"]] == [False, True]
    a = aid(d["items"][0])
    save = lambda ch, **new: sc.post("/api/sort/save", json={"asset_ids": [a], "choices": ch, "new_tags": new})  # noqa: E731
    r = save({place: [sw.tags["Place/Beach"], sw.tags["Place/City"]], subject: []})
    assert r.status_code == 409 and "takes one tag" in r.json()["detail"]
    r = save({place: [], subject: [dog, car, dog]}, **{subject: ["Bird", "bird", "Fish"]}).json()
    assert r["queued"] == 4 and [c["name"] for c in r["created"]] == ["bird", "Fish"]
    d = sc.get("/api/sort", params={"limit": 100}).json()
    assert d["left"] == 59 and {"bird", "Fish"} <= {o["name"] for o in d["categories"][1]["options"]}
    # Seen from another category's gaps, the photo is done as well, with all four.
    assert sc.get("/api/sort", params={"category": subject}).json()["left"] == 65  # 59 + the 6 of Burst
    assert sc.post("/api/sort/undo", json={"action_id": r["action_id"]}).json()["writes_reverted"] == 4
    assert sc.get("/api/sort").json()["left"] == 60

    # Live: nothing is created in Immich when another answer is refused.
    sc.put("/api/settings", json={"dry_run": False})
    before = len(sc.mock.tags)
    assert save({place: [dog]}, **{subject: ["Bird"]}).status_code == 409 and len(sc.mock.tags) == before
    assert save({place: [], subject: [dog, car]}).json()["applied"] == 2


def test_failed_write_is_asked_again(sc, sw):
    sc.put("/api/settings", json={"dry_run": False})
    configure(sc, sw, cats=("Place",))
    it = sc.get("/api/sort").json()["items"][0]
    sc.mock.locked_assets.add(aid(it))
    r = sc.post("/api/sort/save", json={"asset_ids": [aid(it)], "choices": choose(it, sw.truth[aid(it)])}).json()
    assert "Locked" in r["failed"][0]["error"]
    assert sc.get("/api/sort").json()["left"] == 60


def test_sorted_tag_is_removed_last_and_undone(sc, sw):
    sc.put("/api/settings", json={"dry_run": False})
    configure(sc, sw, untag=True)
    inbox = sw.tags["Inbox"]
    it = sc.get("/api/sort").json()["items"][0]
    a, truth = aid(it), sw.truth[aid(it)]
    sc.mock.tag_assets[inbox] = {a}
    r = sc.post("/api/sort/save", json={"asset_ids": [a], "choices": choose(it, truth)}).json()
    assert r["applied"] == 3 and r["untag_error"] is None
    assert [m for m, _, _ in sc.mock.writes] == ["PUT", "PUT", "DELETE"] and inbox in sc.mock.writes[2][1]
    sc.post("/api/sort/undo", json={"action_id": r["action_id"]})
    assert sc.mock.tag_assets[inbox] == {a} and not any(sc.mock.tag_assets[t] for t in truth)

    # "None" everywhere is an answer too. A refused tag isn't: the sorted tag stays.
    r = sc.post("/api/sort/save", json={"asset_ids": [a], "choices": choose(it, (None, None))}).json()
    assert sc.mock.tag_assets[inbox] == set()
    sc.post("/api/sort/undo", json={"action_id": r["action_id"]})
    del sc.mock.tags[truth[1]]
    r = sc.post("/api/sort/save", json={"asset_ids": [a], "choices": choose(it, truth)}).json()
    assert len(r["failed"]) == 1 and sc.mock.tag_assets[inbox] == {a}


def test_queued_removal_waits_for_every_tag(sc, sw):
    configure(sc, sw, untag=True)
    inbox = sw.tags["Inbox"]
    items = sc.get("/api/sort", params={"limit": 100}).json()["items"]
    # One photo gets a first tag that will fail, one a second tag that will; one is fine.
    beach, moon = sw.tags["Place/Beach"], sw.tags["Place/Moon"]
    dog, car = sw.tags["Subject/Dog"], sw.tags["Subject/Car"]
    ids = [aid(i) for i in items[:3]]
    for a, picks in zip(ids, ((moon, dog), (beach, car), (beach, dog))):
        r = sc.post("/api/sort/save", json={"asset_ids": [a], "choices": choose(items[0], picks)}).json()
        assert r["queued"] == 3
    sc.mock.tag_assets[inbox] = set(ids)
    del sc.mock.tags[moon], sc.mock.tags[car]
    r = sc.put("/api/settings", json={"dry_run": False, "queued_writes": "apply"}).json()
    assert r["applied"] == {"applied": 5, "failed": 4}
    assert sc.mock.tag_assets[inbox] == set(ids[:2])


@pytest.fixture
def half_done(sc, sw, pg):
    """An Inbox photo with Beach set in Immich and no subject yet."""
    a, beach = next(iter(sw.truth)), sw.tags["Place/Beach"]
    sc.mock.tag_assets[beach] = {a}
    with pg.connect("sortworld") as c:
        c.execute("INSERT INTO tag_asset VALUES (%s, %s)", (a, beach))
        yield a
        c.execute('DELETE FROM tag_asset WHERE "assetsId" = %s', (a,))
        c.execute("INSERT INTO tag_asset VALUES (%s, %s)", (a, sw.tags["Inbox"]))


def answers(c, a) -> dict | None:
    items = c.get("/api/sort", params={"limit": 100}).json()["items"]
    return next((i["answers"] for i in items if aid(i) == a), None)


def test_change_a_tag_already_set_live(sc, sw, half_done):
    a = half_done
    sc.put("/api/settings", json={"dry_run": False})
    configure(sc, sw)
    place, subject, beach, city, dog = (sw.tags[t] for t in ("Place", "Subject", "Place/Beach", "Place/City", "Subject/Dog"))
    assert answers(sc, a)[place]["tagged"] == [beach]
    save = lambda **b: sc.post("/api/sort/save", json={"asset_ids": [a], **b}).json()  # noqa: E731
    undo = lambda r: sc.post("/api/sort/undo", json={"action_id": r["action_id"]}).raise_for_status()  # noqa: E731
    has = lambda: {t for t, on in sc.mock.tag_assets.items() if a in on}  # noqa: E731
    did = lambda: [(m, p.split("/")[3]) for m, p, _ in sc.mock.writes]  # noqa: E731

    undo(save(choices={place: [city], subject: []}))  # without edit, the tag set stays
    assert did() == []
    r = save(choices={place: [city], subject: [dog]}, edit={place: [beach]})
    assert r["applied"] == 3 and did() == [("PUT", city), ("PUT", dog), ("DELETE", beach)]  # tags go on before any comes off
    undo(r)
    assert has() == {beach} and did()[3] == ("PUT", beach) and set(did()[4:]) == {("DELETE", dog), ("DELETE", city)}  # back on before any comes off
    r = save(choices={place: [], subject: []}, edit={place: [beach]})  # take it off
    assert has() == set()
    undo(r)
    assert has() == {beach}
    # Nothing to do, and a tag the page never showed isn't removed.
    n = len(did())
    undo(save(choices={place: [beach], subject: []}, edit={place: [beach]}))
    assert len(did()) == n
    undo(save(choices={place: [city], subject: []}, edit={place: []}))
    assert ("DELETE", beach) not in did()[n:]

    # Immich refuses the new tag: the old one stays, and the page can try again
    # although the photo now has an answer everywhere.
    gone = sc.mock.tags.pop(city)
    r = save(choices={place: [city], subject: []}, edit={place: [beach]})
    assert {f["asset_id"] for f in r["failed"]} == {a} and "kept" not in r["failed"][0]["error"] and has() == {beach}
    assert answers(sc, a) is None
    sc.mock.tags[city] = gone
    assert not save(choices={place: [city], subject: []}, edit={place: [beach]})["failed"] and has() == {city}


def test_change_a_tag_already_set_dry_run(sc, sw, half_done):
    a = half_done
    configure(sc, sw, cats=("Place",), tag="Inbox")
    place, subject, beach, city = (sw.tags[t] for t in ("Place", "Subject", "Place/Beach", "Place/City"))
    configure(sc, sw)
    save = lambda **b: sc.post("/api/sort/save", json={"asset_ids": [a], **b}).json()  # noqa: E731
    r = save(choices={place: [city], subject: []}, edit={place: [beach]})
    assert r["queued"] == 2
    # Seen with another category open, the queued swap already shows.
    configure(sc, sw, cats=("Place", "Place/Abroad"))
    assert answers(sc, a)[place]["tagged"] == [city]
    # Swapped back, then sent in order: Beach ends up on it.
    abroad = sw.tags["Place/Abroad"]
    assert save(choices={place: [beach], abroad: []}, edit={place: [city]})["queued"] == 2
    sc.put("/api/settings", json={"dry_run": False, "queued_writes": "apply"})
    assert {t for t, on in sc.mock.tag_assets.items() if a in on} == {beach}


def test_undo_restores_a_replaced_none(sc, sw):
    configure(sc, sw, cats=("Place",))
    a, place, abroad = next(iter(sw.truth)), sw.tags["Place"], sw.tags["Place/Abroad"]
    save = lambda **b: sc.post("/api/sort/save", json={"asset_ids": [a], **b}).json()  # noqa: E731
    save(choices={place: []})
    configure(sc, sw, cats=("Place", "Place/Abroad"))
    assert answers(sc, a)[place]["none"]
    r = save(choices={place: [sw.tags["Place/Moon"]], abroad: []}, edit={place: []})
    assert r["queued"] == 1 and answers(sc, a) is None
    assert sc.post("/api/sort/undo", json={"action_id": r["action_id"]}).status_code == 200
    now = answers(sc, a)
    assert now[place]["none"] and not now[abroad]["none"]


def test_tag_left_on_photos_sorted_before(sc, sw):
    configure(sc, sw, cats=("Place",))  # removal off
    ids = [a for a, _ in sc.get("/api/sort/all").json()["photos"][:2]]
    sc.post("/api/sort/save", json={"asset_ids": ids, "choices": {sw.tags["Place"]: None}})
    assert sc.get("/api/sort").json()["still_tagged"] == 0 and sc.post("/api/sort/untag").status_code == 409
    configure(sc, sw, cats=("Place",), untag=True)
    assert sc.get("/api/sort").json()["still_tagged"] == sc.get("/api/sort/all").json()["still_tagged"] == 2
    r = sc.post("/api/sort/untag").json()
    assert r["removed"] == 2 and sc.get("/api/sort").json()["still_tagged"] == 0
    q = sc.get("/api/pending-writes").json()["items"]
    assert {(w["kind"], w["immich_tag_id"], w["asset_id"]) for w in q} == {("tag_remove", sw.tags["Inbox"], a) for a in ids}
    sc.post("/api/sort/undo", json={"action_id": r["action_id"]})
    assert sc.get("/api/sort").json()["still_tagged"] == 2
    # Going through one category's gaps never touches the tag.
    sc.post("/api/sort/save", json={"asset_ids": [sc.get("/api/sort/all").json()["photos"][0][0]],
                                    "choices": {sw.tags["Subject"]: None}, "category": sw.tags["Subject"]})
    assert sc.get("/api/pending-writes").json()["total"] == 0


def test_grid_and_picked_photos(sc, sw):
    assert sc.get("/api/sort/all").json() == {"configured": False}
    configure(sc, sw)
    d = sc.get("/api/sort/all").json()
    ids = [a for a, _ in d["photos"]]
    assert d["left"] == 60 and set(ids) == set(sw.truth) and d["photos"][0][1][:2] == "20"
    beach, dog = sw.tags["Place/Beach"], sw.tags["Subject/Dog"]
    place, subject = sw.tags["Place"], sw.tags["Subject"]
    one, two = ids[10], ids[40]
    # The first has its place already, and only waits for a subject.
    configure(sc, sw, cats=("Place",))
    sc.post("/api/sort/save", json={"asset_ids": [one], "choices": {place: beach}})
    configure(sc, sw)
    (u,) = sc.post("/api/sort/picked", json={"asset_ids": [two, one]}).json()["items"]
    assert [p["asset_id"] for p in u["photos"]] == [one, two]
    assert not u["answers"][place]["tagged"] and not u["answers"][place]["none"]  # still asked, for the other
    assert u["photos"][0]["answers"][place]["tagged"] == [beach] and u["answers"][subject]["top"]
    r = sc.post("/api/sort/save", json={"asset_ids": [one, two], "choices": {place: sw.tags["Place/City"], subject: dog}}).json()
    assert r["queued"] == 3  # the first keeps Beach
    assert sc.get("/api/sort/all").json()["left"] == 58
    assert sc.post("/api/sort/picked", json={"asset_ids": [one]}).status_code == 409  # done
    assert sc.post("/api/sort/picked", json={"asset_ids": []}).status_code == 422


def test_skipped_tags_leave_the_list(sc, sw, pg):
    configure(sc, sw, cats=("Place",), untag=True)
    skip = lambda *t: sc.put("/api/settings", json={"exclude_tag_ids": [sw.tags[x] for x in t]})  # noqa: E731
    ids = [a for a, _ in sc.get("/api/sort/all").json()["photos"][:2]]
    with pg.connect("sortworld") as c:  # one photo tagged with a child of the skipped tag, one with the tag
        c.cursor().executemany("INSERT INTO tag_asset VALUES (%s, %s)",
                               [(ids[0], sw.tags["Outer/Inner"]), (ids[1], sw.tags["Outer"])])
        try:
            total = sc.get("/api/coverage").json()["total"]
            assert skip("Outer").status_code == 200
            d = sc.get("/api/sort").json()
            assert d["left"] == d["total"] == 58 and not {aid(i) for i in d["items"]} & set(ids)
            assert sc.get("/api/sort/left").json()["left"] == 58
            assert sc.get("/api/coverage").json()["total"] == total - 2
            assert sc.post("/api/sort/save", json={"asset_ids": ids[:1], "choices": {}}).status_code == 409
            # Skipping the sorted tag as well doesn't empty the list, nor undo the other skip.
            skip("Outer", "Inbox")
            assert sc.get("/api/sort").json()["left"] == 58
            skip()
            assert sc.get("/api/sort").json()["left"] == 60
        finally:
            c.execute('DELETE FROM tag_asset WHERE "tagsId" = ANY(%s::uuid[])', ([sw.tags["Outer"], sw.tags["Outer/Inner"]],))


def test_groups(sc, sw):
    configure(sc, sw, tag="Burst")
    b = sw.burst
    items = sc.get("/api/sort").json()["items"]
    got = [[p["asset_id"] for p in i["photos"]] for i in items]
    # Newest first. A different photo in between ends a group, as does an hour's gap.
    assert got == [[b["later"]], [b["s3"]], [b["other"]], [b["s2"], b["s1"], b["s0"]]]
    g = items[3]
    assert g["answers"][sw.tags["Place"]]["pick"] == sw.tags["Place/Beach"]
    ids = got[3][:2]  # one shot left out
    r = sc.post("/api/sort/save", json={"asset_ids": ids, "choices": choose(g, (sw.tags["Place/Beach"], None))}).json()
    assert r["queued"] == 2
    d = sc.get("/api/sort").json()
    assert d["left"] == 4 and [p["asset_id"] for i in d["items"] for p in i["photos"]][-1] == b["s0"]
    assert sc.post("/api/sort/undo", json={"action_id": r["action_id"]}).json()["writes_reverted"] == 2
    assert sc.get("/api/sort").json()["left"] == 6

    # Every photo turns up exactly once, whatever the page size.
    seen, cur = [], None
    while True:
        d = sc.get("/api/sort", params={"limit": 1, **({"cursor": cur} if cur else {})}).json()
        seen += [p["asset_id"] for i in d["items"] for p in i["photos"]]
        if not (cur := d["next"]):
            break
    assert sorted(seen) == sorted(b.values())

    sc.put("/api/sort/setup", json={"tag_id": sw.tags["Burst"], "category_ids": [sw.tags["Place"]], "group": False})
    assert all(len(i["photos"]) == 1 for i in sc.get("/api/sort").json()["items"])


def test_new_tag_in_dry_run_is_created_on_apply(sc, sw):
    configure(sc, sw)
    place, subject = sw.tags["Place"], sw.tags["Subject"]
    one, two = (i["photos"][0]["asset_id"] for i in sc.get("/api/sort").json()["items"][:2])
    send = lambda a, **new: sc.post("/api/sort/save", json={"asset_ids": [a], "choices": {subject: None}, "new_tags": {place: new["name"]}})  # noqa: E731
    for bad, why in ((" ", "1 to 100"), ("a/b", "slash"), ("Abroad", "tags of its own"), ("Suggested", "used by this app")):
        r = send(one, name=bad)
        assert r.status_code == 409 and why in r.json()["detail"]
    r = send(one, name="  Lake  District ").json()
    assert r["created"][0]["name"] == "Lake District" and r["queued"] == 1
    # Queued, it can already be picked, and typing it again doesn't make another.
    opts = sc.get("/api/sort").json()["categories"][0]["options"]
    assert [o["id"] for o in opts if o["name"] == "Lake District"] == [r["created"][0]["id"]]
    assert send(two, name="lake district").json()["created"] == []
    assert sc.get("/api/pending-writes").json()["items"][0]["tag_name"].endswith("Lake District (new)")
    assert sc.mock.writes == []

    r = sc.put("/api/settings", json={"dry_run": False, "queued_writes": "apply"}).json()
    assert r["applied"] == {"applied": 2, "failed": 0}
    made = [t for t in sc.mock.tags.values() if t["name"] == "Lake District"]
    assert len(made) == 1 and made[0]["parentId"] == place
    assert sc.mock.tag_assets[made[0]["id"]] == {one, two}


def test_new_tag_live_and_existing_name(sc, sw):
    sc.put("/api/settings", json={"dry_run": False})
    configure(sc, sw, cats=("Place",))
    one, two = (i["photos"][0]["asset_id"] for i in sc.get("/api/sort").json()["items"][:2])
    r = sc.post("/api/sort/save", json={"asset_ids": [one], "new_tags": {sw.tags["Place"]: "Lake"}}).json()
    assert r["applied"] == 1 and sc.mock.tags[r["created"][0]["id"]]["value"] == "Place/Lake"
    # The name of a tag that exists just picks that tag.
    r = sc.post("/api/sort/save", json={"asset_ids": [two], "new_tags": {sw.tags["Place"]: "beach"}}).json()
    assert r["created"] == [] and two in sc.mock.tag_assets[sw.tags["Place/Beach"]]


def test_coverage_and_sorting_a_gap(sc, sw, pg):
    place = sw.tags["Place"]
    c = sc.get("/api/coverage").json()
    # 240 tagged, 60 in Inbox, 6 in Burst; Bob's photo doesn't count.
    assert c["total"] == 306 and c["covered"][place] == 240 and c["covered"][sw.tags["Place/Abroad"]] == 0
    y = sc.get(f"/api/coverage/{place}").json()
    assert y == {"total": 306, "missing": 66, "years": [{"year": "2025", "total": 306, "missing": 66}]}
    assert sc.get(f"/api/coverage/{sw.tags['Empty']}").status_code == 404

    # No setup needed; only the one category is asked.
    d = sc.get("/api/sort", params={"category": place, "year": "2025", "limit": 100}).json()
    assert d["left"] == 66 and [x["name"] for x in d["categories"]] == ["Place"]
    assert sc.get("/api/sort", params={"category": place, "year": "2024"}).json()["items"] == []
    a = aid(d["items"][0])
    r = sc.post("/api/sort/save", json={"asset_ids": [a], "choices": {place: None}, "category": place})
    assert r.status_code == 200
    assert sc.get("/api/coverage").json()["covered"][place] == 241  # "None" counts as done
    # A tag deeper inside counts for every parent above it, in the gaps as well.
    b = aid(d["items"][1])
    paris, abroad, outer = sw.tags["Place/Abroad/Paris"], sw.tags["Place/Abroad"], sw.tags["Outer"]
    with pg.connect("sortworld") as c:
        c.cursor().executemany("INSERT INTO tag_asset VALUES (%s, %s)", [(b, paris), (b, sw.tags["Outer/Inner/Leaf"])])
        try:
            got = sc.get("/api/coverage").json()["covered"]
            assert (got[place], got[abroad], got[outer]) == (242, 1, 1)
            assert sc.get(f"/api/coverage/{place}").json()["missing"] == 64
            assert sc.get(f"/api/coverage/{outer}").json()["missing"] == 305  # only parents inside: measured, not sortable
            assert sc.get("/api/sort/all", params={"category": place}).json()["left"] == 64
        finally:
            c.execute('DELETE FROM tag_asset WHERE "assetsId" = %s AND "tagsId" = ANY(%s::uuid[])', (b, [paris, sw.tags["Outer/Inner/Leaf"]]))
    # Queued, a new tag counts for the parents above too.
    sc.post("/api/sort/save", json={"asset_ids": [b], "new_tags": {abroad: "Rome"}, "category": abroad})
    got = sc.get("/api/coverage").json()["covered"]
    assert (got[place], got[abroad]) == (242, 1)
    # Locked photos can be skipped everywhere.
    with pg.connect("sortworld") as c:
        vis = "UPDATE asset SET visibility = %s WHERE id = %s"
        c.execute(vis, ("locked", b))
        try:
            configure(sc, sw)
            assert sc.get("/api/sort/left").json()["left"] == 60 or b in sw.burst.values()
            n = sc.get("/api/sort/left").json()["left"]
            assert sc.put("/api/settings", json={"skip_locked": True}).json()["skip_locked"] is True
            assert sc.get("/api/coverage").json()["total"] == 305
            assert sc.get("/api/sort/left").json()["left"] == n - (b in sw.truth)
            sc.put("/api/settings", json={"skip_locked": False})
            assert sc.get("/api/coverage").json()["total"] == 306
        finally:
            c.execute(vis, ("timeline", b))
    # Photos kept out of suggestions are kept out of the gaps too.
    sc.put("/api/settings", json={"exclude_tag_ids": [sw.tags["Burst"]]})
    assert sc.get("/api/coverage").json()["total"] == 300


@pytest.fixture
def mislabelled(sw, pg):
    """A Beach photo tagged City instead, for one test."""
    beach, city = sw.tags["Place/Beach"], sw.tags["Place/City"]
    a = sorted(a for a, t in sw.lib.tag_assets if t == beach)[0]
    move = 'UPDATE tag_asset SET "tagsId" = %s WHERE "assetsId" = %s AND "tagsId" = %s'
    with pg.connect("sortworld") as c:
        c.execute(move, (city, a, beach))
        yield a, city, beach
        c.execute(move, (beach, a, city))


def test_mistakes_found_kept_and_changed(sc, sw, mislabelled):
    a, city, beach = mislabelled
    place = sw.tags["Place"]
    assert sc.get("/api/status").json()["mistakes"] is None
    assert {c["name"] for c in sc.get("/api/mistakes/categories").json()} == {"Place", "Subject"}
    find = lambda: sc.get("/api/mistakes", params={"category": place}).json()  # noqa: E731
    d = find()
    assert d["items"][0]["asset_id"] == a and d["items"][0]["tag_id"] == city and d["items"][0]["top"][0] == beach
    assert d["total"] <= 5  # hardly any of the 239 right ones
    assert sc.get("/api/status").json()["mistakes"] == d["total"]

    def settle(remove, *add):
        return sc.post("/api/mistakes/settle", json={"category": place, "asset_id": a, "tag_id": city, "remove": remove, "add": add})

    assert settle(True, city).status_code == 409 and settle(True, sw.tags["Subject/Dog"]).status_code == 409
    # A page from before "remove" and "add" existed must not count as keeping it.
    assert sc.post("/api/mistakes/settle", json={"category": place, "asset_id": a, "tag_id": city, "to": beach}).status_code == 422
    r = settle(False).json()  # keep
    assert a not in [i["asset_id"] for i in find()["items"]]
    sc.post("/api/sort/undo", json={"action_id": r["action_id"]})
    assert a in [i["asset_id"] for i in find()["items"]]

    # Only add, or only remove. Either way it isn't asked again, until undone.
    for args, kinds in (((False, beach, sw.tags["Place/Home"]), ["tag_add", "tag_add"]), ((True,), ["tag_remove"])):
        r = settle(*args).json()
        assert [w["kind"] for w in sc.get("/api/pending-writes").json()["items"]] == kinds
        assert a not in [i["asset_id"] for i in find()["items"]]
        sc.post("/api/sort/undo", json={"action_id": r["action_id"]})
        assert a in [i["asset_id"] for i in find()["items"]]

    r = settle(True, beach).json()  # change, in dry run
    assert r["queued"] == 2 and sc.mock.writes == []
    assert a not in [i["asset_id"] for i in find()["items"]]
    sc.mock.tag_assets[city] = {a}
    sc.put("/api/settings", json={"dry_run": False, "queued_writes": "apply"})
    assert [(m, p.split("/")[3]) for m, p, _ in sc.mock.writes] == [("PUT", beach), ("DELETE", city)]


def test_change_never_loses_the_old_tag(sc, sw, mislabelled):
    a, city, beach = mislabelled
    sc.mock.tag_assets[city] = {a}
    body = {"category": sw.tags["Place"], "asset_id": a, "tag_id": city, "remove": True, "add": [beach]}
    # Queued, then the new tag turns out to be refused by Immich: the old one stays.
    sc.post("/api/mistakes/settle", json=body)
    sc.mock.locked_assets.add(a)
    r = sc.put("/api/settings", json={"dry_run": False, "queued_writes": "apply"}).json()
    assert r["applied"] == {"applied": 0, "failed": 2}
    assert [m for m, _, _ in sc.mock.writes] == ["PUT"] and sc.mock.tag_assets[city] == {a}
    # The same when live.
    r = sc.post("/api/mistakes/settle", json=body).json()
    assert "Locked" in r["error"] and [m for m, _, _ in sc.mock.writes] == ["PUT", "PUT"]
    # And undo puts the old tag back before taking the new one off.
    sc.mock.locked_assets.clear()
    r = sc.post("/api/mistakes/settle", json=body).json()
    assert r["applied"] == 2 and sc.mock.tag_assets == {city: set(), beach: {a}}
    sc.mock.requests.clear()
    assert sc.post("/api/sort/undo", json={"action_id": r["action_id"]}).status_code == 200
    assert [(m, p.split("/")[3]) for m, p, _ in sc.mock.writes] == [("PUT", city), ("DELETE", beach)]
    assert sc.mock.tag_assets == {city: {a}, beach: set()}
    # Only remove, then only add.
    home = sw.tags["Place/Home"]
    sc.post("/api/mistakes/settle", json={**body, "add": []})
    assert sc.mock.tag_assets[city] == set()
    sc.mock.tag_assets[city] = {a}
    r = sc.post("/api/mistakes/settle", json={**body, "remove": False, "add": [beach, home]}).json()
    assert r["applied"] == 2 and all(sc.mock.tag_assets[t] == {a} for t in (city, beach, home))


def test_empty_tags(sc, sw, pg):
    empty = lambda: {t["name"] for t in sc.get("/api/tags/tree").json() if t["unused"]}  # noqa: E731
    outer = {"Outer", "Outer/Inner", "Outer/Inner/Leaf"}
    assert empty() == {"Place/Moon", "Place/Abroad", "Place/Abroad/Paris", "Empty", *outer}
    # A trashed photo still has its tag, so neither that tag nor its parents are empty.
    a = next(iter(sw.truth))
    leaf = sw.tags["Outer/Inner/Leaf"]
    with pg.connect("sortworld") as c:
        c.execute("INSERT INTO tag_asset VALUES (%s, %s)", (a, leaf))
        c.execute('UPDATE asset SET "deletedAt" = now() WHERE id = %s', (a,))
        try:
            t = next(t for t in sc.get("/api/tags/tree").json() if t["id"] == leaf)
            assert t["photo_count"] == 0 and not t["unused"] and not outer & empty()
        finally:
            c.execute('DELETE FROM tag_asset WHERE "tagsId" = %s', (leaf,))
            c.execute('UPDATE asset SET "deletedAt" = NULL WHERE id = %s', (a,))
    # Nor is one that's waiting in the queue to be used.
    configure(sc, sw, cats=("Place",))
    it = sc.get("/api/sort").json()["items"][0]
    sc.post("/api/sort/save", json={"asset_ids": [aid(it)], "choices": choose(it, (sw.tags["Place/Moon"],))})
    assert "Place/Moon" not in empty()
    assert sc.mock.writes == []


def test_train_edge_cases():
    rng = np.random.default_rng(0)
    v = lambda c, n: l2_normalize(c + 0.3 * rng.normal(size=(n, 16)))  # noqa: E731
    a, b = np.eye(16)[0], np.eye(16)[1]
    assert chooser.train({"x": v(a, 2)}) is None
    one = chooser.train({"x": v(a, 5), "y": v(b, 2)})
    assert one.tags == ["x"] and one.rank(v(a, 1))[0] == (["x"], None)  # nothing to compare with
    two = chooser.train({"x": v(3 * a, 5), "y": v(3 * b, 5)})
    assert two.rank(l2_normalize(np.stack([a, b, np.eye(16)[7]])))[2][1] is None  # like neither
    assert [r[0][0] for r in two.rank(np.stack([a, b]))] == ["x", "y"]


@pytest.fixture
def as_videos(pg):
    """Make some photos videos for one test."""
    with pg.connect("sortworld") as c:
        yield lambda *ids: c.execute("UPDATE asset SET type = 'VIDEO' WHERE id = ANY(%s::uuid[])", (list(ids),))
        c.execute("UPDATE asset SET type = 'IMAGE'")


def test_videos_teach_nothing_and_get_no_pick(sc, sw, as_videos):
    configure(sc, sw)
    items = sc.get("/api/sort", params={"limit": 100}).json()["items"]
    place = sw.tags["Place"]
    a = next(aid(i) for i in items if i["answers"][place]["pick"])
    as_videos(a)
    it = next(i for i in sc.get("/api/sort", params={"limit": 100}).json()["items"] if aid(i) == a)
    assert it["photos"][0]["video"] and it["answers"][place]["pick"] is None and it["answers"][place]["top"]
    assert it["photos"][0]["answers"][place]["pick"] is None
    assert sc.get("/api/sort/all").json()["videos"] == [a] == sc.get("/api/copy").json()["videos"]
    # Picked together with a photo: nothing preselected for the two either.
    b = next(aid(i) for i in items if aid(i) != a)
    assert sc.post("/api/sort/picked", json={"asset_ids": [a, b]}).json()["items"][0]["answers"][place]["pick"] is None
    # With every tagged photo a video there is nothing to learn from.
    as_videos(*(x for x, _ in sw.lib.tag_assets))
    d = sc.get("/api/sort", params={"limit": 100}).json()
    assert d["left"] == 60 and not any(i["answers"][place]["top"] for i in d["items"])


def test_videos_are_no_similar_shots(sc, sw, as_videos):
    configure(sc, sw, tag="Burst")
    b = sw.burst
    sc.post("/api/copy", json={"asset_ids": [b["s0"], b["s2"]], "tag_ids": [sw.tags["Place/Beach"]]})
    mine = lambda: [set(g) for g in sc.get("/api/copy/similar").json()["groups"] if b["s0"] in g or b["s1"] in g]  # noqa: E731
    assert mine() == [{b[f"s{i}"] for i in range(4)}]
    as_videos(b["s1"], b["s3"])
    assert mine() == []
    configure(sc, sw, cats=("Subject",), tag="Burst")
    units = [{p["asset_id"] for p in i["photos"]} for i in sc.get("/api/sort").json()["items"]]
    assert {b["s1"]} in units and {b["s3"]} in units


def test_videos_are_no_mistakes(sc, sw, mislabelled, as_videos):
    a, _, _ = mislabelled
    find = lambda: [i["asset_id"] for i in sc.get("/api/mistakes", params={"category": sw.tags["Place"]}).json()["items"]]  # noqa: E731
    assert a in find()
    as_videos(a)
    assert a not in find()
