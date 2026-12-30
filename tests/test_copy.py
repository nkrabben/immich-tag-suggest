"""Copy tags from one photo to others."""

from __future__ import annotations

from tests.test_sort import configure, sc, sw  # noqa: F401


def listed(c) -> tuple[dict, dict[str, set[str]]]:
    d = c.get("/api/copy").json()
    return d, {a: {d["tags"][i]["id"] for i in on} for a, _, on in d["photos"]}


def ids(sw, *names) -> list[str]:  # noqa: F811
    return [sw.tags[n] for n in names]


def test_listing(sc, sw):  # noqa: F811
    configure(sc, sw)
    outer = sw.tags["Outer"]
    sc.put("/api/settings", json={"exclude_tag_ids": [outer]})
    d, on = listed(sc)
    by = {t["name"]: t for t in d["tags"]}
    # The tag being sorted, and skipped ones with those inside, aren't copied.
    assert not any(by[n]["copyable"] for n in ("Inbox", "Outer", "Outer/Inner", "Outer/Inner/Leaf"))
    assert by["Place/Beach"]["single"] == sw.tags["Place"] and by["Place/Abroad/Paris"]["single"] is None
    assert len(on) == 306 and [p[1] for p in d["photos"]] == sorted((p[1] for p in d["photos"]), reverse=True)
    assert all(on[a] == {sw.tags["Inbox"]} for a in sw.truth)
    # A category that takes several has no limit here either.
    place, subject = ids(sw, "Place", "Subject")
    sc.put("/api/sort/setup", json={"tag_id": sw.tags["Inbox"], "category_ids": [place, subject], "multi_ids": [subject]})
    single = {t["name"]: t["single"] for t in listed(sc)[0]["tags"]}
    assert single["Subject/Dog"] is None and single["Place/Beach"] == place


def test_copy_in_dry_run(sc, sw):  # noqa: F811
    configure(sc, sw)
    beach, city, dog = ids(sw, "Place/Beach", "Place/City", "Subject/Dog")
    a, b, c = list(sw.truth)[:3]
    post = lambda assets, tags, **kw: sc.post("/api/copy", json={"asset_ids": assets, "tag_ids": tags, **kw})  # noqa: E731
    assert post([a], [sw.tags["Inbox"]]).status_code == 409 and post([a], ["gone"]).status_code == 409
    assert post(["00000000-0000-0000-0000-000000000000"], [dog]).status_code == 409
    assert post([a], [city]).json()["changed"] == 1
    # a has City already: it keeps that, and gets only Dog.
    r = post([a, b], [beach, dog]).json()
    inbox = sw.tags["Inbox"]
    assert {k: set(v) for k, v in r["tags"].items()} == {a: {inbox, city, dog}, b: {inbox, beach, dog}}
    assert listed(sc)[1][a] == {inbox, city, dog}
    assert post([b], [beach, dog]).json()["changed"] == 0  # nothing new, nothing queued
    # Replacing takes off only what the page showed.
    assert set(post([a], [beach], remove={a: [dog]}).json()["tags"][a]) == {inbox, city, dog}
    r = post([a, c], [beach], remove={a: [city]}).json()
    assert set(r["tags"][a]) == {inbox, beach, dog} and set(r["tags"][c]) == {inbox, beach}
    assert sc.post("/api/sort/undo", json={"action_id": r["action_id"]}).status_code == 200
    assert listed(sc)[1][a] == {inbox, city, dog} and listed(sc)[1][c] == {inbox} and sc.mock.writes == []


def test_copy_live_never_loses_a_tag(sc, sw):  # noqa: F811
    configure(sc, sw)
    beach, city = ids(sw, "Place/Beach", "Place/City")
    _, on = listed(sc)
    a, b = [x for x in sorted(on) if city in on[x]][:2]
    sc.mock.tag_assets[city] = {a, b}
    sc.put("/api/settings", json={"dry_run": False})
    sc.mock.locked_assets.add(b)
    r = sc.post("/api/copy", json={"asset_ids": [a, b], "tag_ids": [beach], "remove": {a: [city], b: [city]}}).json()
    assert r["changed"] == 1 and [(f["asset_id"], "Locked" in f["error"]) for f in r["failed"]] == [(b, True)]
    assert sc.mock.tag_assets == {city: {b}, beach: {a}} and city in r["tags"][b] and beach not in r["tags"][b]
    sc.post("/api/sort/undo", json={"action_id": r["action_id"]})
    assert sc.mock.tag_assets == {city: {a, b}, beach: set()}


def test_similar_shots_with_different_tags(sc, sw):  # noqa: F811
    configure(sc, sw, tag="Burst")
    b, (beach, dog) = sw.burst, ids(sw, "Place/Beach", "Subject/Dog")
    shots = {b[f"s{i}"] for i in range(4)}
    mine = lambda: [g for g in sc.get("/api/copy/similar").json()["groups"] if shots & set(g)]  # noqa: E731
    post = lambda assets, tags: sc.post("/api/copy", json={"asset_ids": assets, "tag_ids": tags}).json()  # noqa: E731
    assert mine() == []  # only the starting tag on them: nothing to copy
    post([b["s0"]], [beach])
    # The other photo in between is no part of it, nor is the one an hour later.
    (g,) = mine()
    assert set(g) == shots
    assert sc.get("/api/status").json()["similar"] == sc.get("/api/copy/similar").json()["total"]
    r = sc.post("/api/copy/similar/ok", json={"asset_ids": g}).json()
    assert mine() == []
    sc.post("/api/sort/undo", json={"action_id": r["action_id"]})
    assert mine() == [g]
    sc.post("/api/copy/similar/ok", json={"asset_ids": g})
    post([b["s1"]], [dog])  # a tag changed since: asked again
    assert mine() == [g]
    post(g, [beach, dog])
    assert mine() == []
