"""Playwright: set up sorting, then sort photos, at phone size."""

from __future__ import annotations

import re

import pytest

from tests.test_sort import build_sort_world
from tests.test_ui import SHOTS, browser_type_launch_args, pytestmark, server  # noqa: F401

MORE = re.compile(r"\d+ more…|New tag…")  # the second when every tag already shows


@pytest.fixture
def world(pg):
    """test_ui's server fixture, on the sorting library."""
    w = build_sort_world()
    w.tags["Dog"] = w.tags["Subject/Dog"]  # the tag that fixture tracks
    # One Beach photo mislabelled City, for Mistakes.
    a = sorted(a for a, t in w.lib.tag_assets if t == w.tags["Place/Beach"])[0]
    w.lib.tag_assets.remove((a, w.tags["Place/Beach"]))
    w.lib.tag_assets.add((a, w.tags["Place/City"]))
    w.wrong = a
    pg.create_db("world_sort_ui")
    with pg.connect("world_sort_ui") as c:
        w.lib.load(c)
    return w


@pytest.fixture(autouse=True)
def use_db(pg, monkeypatch):
    real = pg.env
    monkeypatch.setattr(pg, "env", lambda _: real("world_sort_ui"))


def test_sort_flow(server, page, world):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    shot = lambda n: SHOTS and (page.wait_for_timeout(400), page.screenshot(path=str(SHOTS / n)))  # noqa: E731
    page.goto(f"{server['base']}/sort")
    page.get_by_role("link", name="Set up sorting").click()
    page.get_by_label("Sort photos tagged").select_option(world.tags["Inbox"])
    page.get_by_role("button", name="Choose categories").click()
    boxes = page.get_by_role("group", name="Categories")
    assert boxes.get_by_role("checkbox").count() == 4  # Outer has no options of its own
    for c in ("Subject", "Place"):
        boxes.get_by_role("checkbox", name=c, exact=True).check()
    shot("sort-drop.png")
    page.get_by_role("heading", name="Sorting").click()  # a tap elsewhere closes the list
    assert boxes.count() == 0
    # In the order ticked, until moved.
    order = page.locator(".order li .name")
    assert order.all_inner_texts() == ["Subject", "Place"]
    page.get_by_role("button", name="Move Place up").click()
    assert order.all_inner_texts() == ["Place", "Subject"]
    shot("sort-setup.png")
    page.locator("#sorting").get_by_role("button", name="Save").click()
    page.get_by_text("Saved").wait_for()

    page.goto(f"{server['base']}/sort")
    left = page.get_by_test_id("left")
    left.wait_for()
    assert "60 of 60 left" in left.inner_text()
    img = page.locator(".photo img")
    page.wait_for_function("document.querySelector('.photo img')?.naturalWidth > 0")
    shot("sort.png")
    first = img.get_attribute("src")

    # Any tag can be picked from the full list; "None" is an answer too.
    place = page.get_by_role("region", name="Place")
    place.get_by_role("button", name=MORE).click()
    shot("sort-all.png")
    # The rest join the first tags in one list: every tag once.
    chips = [t for t in place.locator(".chip").all_inner_texts() if t not in ("None", "Show fewer")]
    assert sorted(chips) == ["Beach", "City", "Forest", "Home", "Moon"]
    place.get_by_role("button", name="Moon").click()
    page.get_by_role("region", name="Subject").get_by_role("button", name="None").click()
    page.get_by_role("button", name="Save & next").click()
    page.wait_for_function("document.querySelector('[data-testid=left]').textContent.includes('59 of 60')")
    assert img.get_attribute("src") != first
    q = server["http"].get("/api/pending-writes").json()["items"]
    assert [(w["kind"], w["immich_tag_id"]) for w in q] == [("tag_remove", world.tags["Inbox"]), ("tag_add", world.tags["Place/Moon"])]

    # Undo brings the photo back with the same choices.
    page.get_by_role("button", name="Undo").click()
    page.wait_for_function("document.querySelector('[data-testid=left]').textContent.includes('60 of 60')")
    assert img.get_attribute("src") == first
    assert place.get_by_role("button", name="Moon").get_attribute("aria-pressed") == "true"

    # A name that doesn't exist yet can be created on the spot.
    place.get_by_role("button", name=MORE).click()
    place.get_by_label("Search Place").fill("Lake")
    place.get_by_role("button", name="Create “Lake” in Place").click()
    shot("sort-new.png")
    page.get_by_role("button", name="Save & next").click()
    page.wait_for_function("document.querySelector('[data-testid=left]').textContent.includes('59 of 60')")
    assert server["http"].get("/api/pending-writes").json()["items"][1]["tag_name"].endswith("Lake (new)")
    place.get_by_role("button", name=MORE).click()
    assert place.get_by_role("button", name="Lake").is_visible()
    page.get_by_role("button", name="Undo").click()
    page.wait_for_function("document.querySelector('[data-testid=left]').textContent.includes('60 of 60')")

    # Skip leaves it for later.
    page.get_by_role("button", name="Skip").click()
    assert img.get_attribute("src") != first and "60 of 60" in left.inner_text()
    assert page.evaluate("document.documentElement.scrollWidth") <= 390

    # Similar shots are one card; one taken out comes up next on its own.
    cats = [world.tags["Place"], world.tags["Subject"]]
    server["http"].put("/api/sort/setup", json={"tag_id": world.tags["Burst"], "category_ids": cats})
    page.reload()
    strip = page.get_by_role("group", name="Similar shots")
    page.locator(".photo img").wait_for()
    for _ in range(3):
        assert strip.count() == 0
        page.get_by_role("button", name="Skip").click()
    strip.wait_for()
    assert strip.get_by_role("button").count() == 3
    strip.get_by_role("button", name="Shot 2").click()
    page.get_by_text("2 of 3 similar shots").wait_for()
    shot("sort-group.png")
    page.get_by_role("region", name="Subject").get_by_role("button", name="None").click()
    page.get_by_role("region", name="Place").get_by_role("button", name="Beach").click()
    page.get_by_role("button", name="Save 2 photos").click()
    page.wait_for_function("document.querySelector('[data-testid=left]').textContent.includes('4 of 6')")
    assert strip.count() == 0 and world.burst["s1"] in img.get_attribute("src")
    page.get_by_role("button", name="Undo").click()
    page.get_by_text("2 of 3 similar shots").wait_for()
    assert server["mock"].writes == []


def test_none_for_all_under_a_parent(server, page, world):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    cats = [world.tags[c] for c in ("Subject", "Place", "Place/Abroad")]
    server["http"].put("/api/sort/setup", json={"tag_id": world.tags["Inbox"], "category_ids": cats})
    page.goto(f"{server['base']}/sort")
    none = page.get_by_role("button", name=re.compile("^None for all of"))
    none.wait_for()
    assert none.count() == 1 and none.get_attribute("aria-label") == "None for all of Place"
    subject, place, abroad = (page.get_by_role("region", name=c, exact=True) for c in ("Subject", "Place", "Place/Abroad"))
    place.get_by_role("button", name="City").click()
    none.click()
    for c in (place, abroad):
        assert c.get_by_role("button", name="None", exact=True).get_attribute("aria-pressed") == "true"
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=str(SHOTS / "sort-none-all.png"), full_page=True)
    none.click()  # a second tap puts the choice back
    assert place.get_by_role("button", name="City").get_attribute("aria-pressed") == "true"
    none.click()
    # Save doesn't wait for a pick: what isn't picked is None.
    page.reload()
    none.wait_for()
    abroad.get_by_text("None unless you pick").wait_for()  # Paris has no photos: never recommended
    save = page.get_by_role("button", name="Save & next")
    assert re.search(r"[123] as None", save.inner_text())
    if SHOTS:
        page.screenshot(path=str(SHOTS / "sort-as-none.png"))
    place.get_by_role("button", name="None", exact=True).click()
    subject.get_by_role("button", name="Dog").click()
    assert "1 as None" in save.inner_text()
    page.get_by_role("button", name="Save & next").click()
    page.wait_for_function("document.querySelector('[data-testid=left]').textContent.includes('59 of 60')")
    q = server["http"].get("/api/pending-writes").json()["items"]
    assert [w["immich_tag_id"] for w in q] == [world.tags["Inbox"], world.tags["Subject/Dog"]]
    page.reload()
    page.get_by_test_id("left").wait_for()
    assert "59 of 60" in page.get_by_test_id("left").inner_text()  # the unpicked ones stay answered


def test_several_tags(server, page, world):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    cats = [world.tags[c] for c in ("Place", "Subject")]
    server["http"].put("/api/sort/setup", json={"tag_id": world.tags["Inbox"], "category_ids": cats})
    page.goto(f"{server['base']}/settings/sorting")
    page.get_by_label("Several tags for Subject").check()
    page.locator("#sorting").get_by_role("button", name="Save").click()
    page.get_by_text("Saved").wait_for()
    if SHOTS:
        page.screenshot(path=str(SHOTS / "multi-setup.png"), full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth") <= 390

    page.goto(f"{server['base']}/sort")
    place, subject = (page.get_by_role("region", name=c) for c in ("Place", "Subject"))
    subject.get_by_text("pick any number").wait_for()
    on = lambda r: r.locator("button[aria-pressed=true]").all_inner_texts()  # noqa: E731
    subject.get_by_role("button", name="None", exact=True).click()  # a known start
    for t in ("Dog", "Car", "Food"):
        subject.get_by_role("button", name=t).click()
    subject.get_by_role("button", name="Food").click()  # a second tap takes it back
    subject.get_by_role("button", name="New tag…").click()
    subject.get_by_label("Search Subject").fill("Bird")
    subject.get_by_role("button", name="Create “Bird” in Subject").click()
    assert sorted(t.split()[0] for t in on(subject)) == ["Bird", "Car", "Dog"]
    place.get_by_role("button", name="City").click()
    place.get_by_role("button", name="Home").click()  # one only: replaces City
    assert on(place) == ["Home"]
    if SHOTS:
        page.screenshot(path=str(SHOTS / "multi-sort.png"), full_page=True)
    page.get_by_role("button", name="Save & next").click()
    page.wait_for_function("document.querySelector('[data-testid=left]').textContent.includes('59 of 60')")
    names = [w["tag_name"] for w in server["http"].get("/api/pending-writes").json()["items"] if w["kind"] == "tag_add"]
    assert len(names) == 4 and sum("Subject" in n for n in names) == 3
    page.get_by_role("button", name="Undo").click()
    page.wait_for_function("document.querySelector('[data-testid=left]').textContent.includes('60 of 60')")
    assert sorted(t.split()[0] for t in on(subject)) == ["Bird", "Car", "Dog"]


def test_change_a_tag_already_set(server, page, world, pg):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    http = server["http"]
    cats = [world.tags[c] for c in ("Place", "Subject")]
    http.put("/api/sort/setup", json={"tag_id": world.tags["Inbox"], "category_ids": cats, "untag": False})
    a = http.get("/api/sort").json()["items"][0]["photos"][0]["asset_id"]
    with pg.connect("world_sort_ui") as c:
        c.execute("INSERT INTO tag_asset VALUES (%s, %s)", (a, world.tags["Place/Beach"]))
    page.goto(f"{server['base']}/sort")
    place, subject = (page.get_by_role("region", name=c) for c in ("Place", "Subject"))
    place.get_by_text("already set").wait_for()
    on = lambda: place.locator("button[aria-pressed=true]").all_inner_texts()  # noqa: E731
    place.get_by_role("button", name="Change Place").click()
    assert on() == ["Beach"] and place.get_by_text("Save removes").count() == 0
    place.get_by_role("button", name="None", exact=True).click()
    place.get_by_text("Save removes Beach.").wait_for()
    if SHOTS:
        page.screenshot(path=str(SHOTS / "sort-change.png"), full_page=True)
    place.get_by_role("button", name="Keep Place as it was").click()
    place.get_by_text("already set").wait_for()
    place.get_by_role("button", name="Change Place").click()
    more = place.get_by_role("button", name=MORE)
    more.click()
    place.get_by_role("button", name="City").click()
    subject.get_by_role("button", name="None", exact=True).click()
    page.get_by_role("button", name="Save & next").click()
    page.wait_for_function("document.querySelector('[data-testid=left]').textContent.includes('59 of 60')")
    q = {(w["kind"], w["immich_tag_id"]) for w in http.get("/api/pending-writes").json()["items"]}
    assert q == {("tag_add", world.tags["Place/City"]), ("tag_remove", world.tags["Place/Beach"])}
    # Undo comes back to the change as it was, still to be saved.
    page.get_by_role("button", name="Undo").click()
    place.get_by_text("Save removes Beach.").wait_for()
    assert on() == ["City"] and page.evaluate("document.documentElement.scrollWidth") <= 390


def test_refused_photo_stays_with_the_reason(server, page, world):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    http = server["http"]
    http.put("/api/sort/setup", json={"tag_id": world.tags["Inbox"], "category_ids": [world.tags["Place"]]})
    object.__setattr__(server["ctx"].cfg, "dry_run_forced", False)  # the fixture locks dry run on
    assert http.put("/api/settings", json={"dry_run": False}).status_code == 200
    a = http.get("/api/sort").json()["items"][0]["photos"][0]["asset_id"]
    server["mock"].tags = {t: {"id": t, "name": n, "value": n, "parentId": None} for n, t in world.tags.items()}
    server["mock"].locked_assets.add(a)
    page.goto(f"{server['base']}/sort")
    page.get_by_role("region", name="Place").get_by_role("button", name="City").click()
    page.get_by_role("button", name="Save & next").click()
    alert = page.get_by_role("alert")
    alert.get_by_text("Not saved in Immich").wait_for()
    assert "Locked photo" in alert.inner_text() and a in page.locator(".photo img").get_attribute("src")
    assert "60 of 60" in page.get_by_test_id("left").inner_text()
    if SHOTS:
        page.screenshot(path=str(SHOTS / "refused.png"))
    alert.get_by_role("link", name="All failed changes").click()
    page.get_by_role("heading", name="Failed changes (1)").wait_for()
    if SHOTS:
        page.screenshot(path=str(SHOTS / "failed.png"), full_page=True)
    server["mock"].locked_assets.clear()
    page.goto(f"{server['base']}/sort")
    page.get_by_role("region", name="Place").get_by_role("button", name="City").click()
    page.get_by_role("button", name="Save & next").click()
    page.wait_for_function(f"!document.querySelector('.photo img')?.src.includes('{a}')")
    assert page.get_by_role("alert").count() == 0


def test_grid(server, page, world):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    cats = [world.tags[c] for c in ("Place", "Subject")]
    server["http"].put("/api/sort/setup", json={"tag_id": world.tags["Inbox"], "category_ids": cats})
    page.goto(f"{server['base']}/sort")
    page.get_by_role("button", name="All photos").click()
    tiles = page.locator(".tile")
    tiles.first.wait_for()
    assert tiles.count() == 60
    picked = [tiles.nth(i).get_attribute("data-asset") for i in (0, 4)]
    for i in (0, 2, 4):
        tiles.nth(i).click()
    tiles.nth(2).click()  # a second tap drops it
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=str(SHOTS / "grid.png"))
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    page.get_by_role("button", name="Tag 2 photos").click()
    strip = page.get_by_role("group", name="Picked photos")
    strip.wait_for()
    assert not tiles.first.is_visible() and strip.get_by_role("button").count() == 2
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=str(SHOTS / "grid-tag.png"))
    page.get_by_role("button", name="Back").click()  # the selection is still there
    page.get_by_role("button", name="Tag 2 photos").click()
    page.get_by_role("region", name="Place").get_by_role("button", name="City").click()
    page.get_by_role("button", name="Save 2 photos").click()
    page.wait_for_function("document.querySelectorAll('.tile').length === 58")
    assert "58 of 60" in page.get_by_test_id("left").inner_text() and page.locator(".bar").count() == 0
    q = server["http"].get("/api/pending-writes").json()["items"]
    assert {w["asset_id"] for w in q if w["immich_tag_id"] == world.tags["Place/City"]} == set(picked)

    page.reload()  # still the grid, without them
    page.wait_for_function("document.querySelectorAll('.tile').length === 58")
    page.locator(".tile").first.click()
    page.get_by_role("button", name="Tag 1 photo").click()
    page.get_by_role("button", name="Save & next").click()
    page.wait_for_function("document.querySelectorAll('.tile').length === 57")
    page.get_by_role("button", name="Undo").click()
    page.get_by_role("button", name="Save & next").wait_for()
    page.get_by_role("button", name="Back").click()
    page.wait_for_function("document.querySelectorAll('.tile').length === 58")
    page.locator(".tile").nth(1).dblclick()
    page.get_by_role("button", name="Close full screen").click()
    # Sorted while removal was off: one tap takes the tag off, and Undo works.
    setup = {"tag_id": world.tags["Inbox"], "category_ids": cats}
    server["http"].put("/api/sort/setup", json={**setup, "untag": False})
    a = tiles.first.get_attribute("data-asset")
    server["http"].post("/api/sort/save", json={"asset_ids": [a], "choices": dict.fromkeys(cats)})
    server["http"].put("/api/sort/setup", json=setup)
    page.reload()
    page.get_by_text("1 sorted photo still has the tag Inbox.").wait_for()
    if SHOTS:
        page.screenshot(path=str(SHOTS / "still.png"))
    page.get_by_role("button", name="Remove it").click()
    page.get_by_role("button", name="Undo").click()
    page.get_by_role("button", name="Remove it").wait_for()
    # A day's heading picks everything taken that day.
    page.locator(".day").first.click()
    page.get_by_role("button", name="Tag 57 photos").wait_for()
    page.get_by_role("button", name="Clear").click()
    page.get_by_role("button", name="One by one").click()
    page.get_by_role("button", name="Skip").wait_for()


def test_coverage_leads_to_sorting(server, page, world):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{server['base']}/tags")
    page.get_by_text("78% of photos").first.wait_for()  # 240 of 306
    if SHOTS:
        page.screenshot(path=str(SHOTS / "cover-tags.png"))
    page.get_by_role("button", name="Empty 7").click()
    link = page.get_by_role("link", name="Open Place/Moon in Immich")
    assert link.get_attribute("href").endswith("/tags?path=Place%2FMoon")
    assert page.get_by_role("listitem").count() == 7
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    if SHOTS:
        page.screenshot(path=str(SHOTS / "empty.png"))
    page.get_by_role("button", name="All", exact=True).click()
    page.get_by_role("link", name="Place", exact=False).first.click()
    gaps = page.get_by_test_id("gaps")
    gaps.wait_for()
    if SHOTS:
        page.screenshot(path=str(SHOTS / "cover-tag.png"))
    gaps.get_by_role("link", name="2025").click()
    page.get_by_text("No Place, 2025 · 66 of 306 left").wait_for()
    assert page.get_by_role("region", name="Subject").count() == 0
    page.get_by_role("region", name="Place").get_by_role("button", name="None").click()
    page.get_by_role("button", name="Save").click()
    page.wait_for_function("!document.querySelector('[data-testid=left]').textContent.includes('66 of')")


def test_mistakes(server, page, world):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{server['base']}/review")
    page.get_by_role("link", name="Mistakes").click()
    img = page.locator(".photo img")
    img.wait_for()
    assert world.wrong in img.get_attribute("src")
    page.get_by_text("but looks more like Beach").wait_for()
    page.wait_for_function("!document.querySelector('[data-testid=found]').textContent.includes('looking')")
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=str(SHOTS / "mistakes.png"))
    act = page.locator(".bar .primary")
    assert act.inner_text() == "Keep City"  # nothing chosen in advance
    page.get_by_role("button", name="Add Beach").click()
    assert act.inner_text() == "Keep City, add Beach"
    page.get_by_role("button", name="Remove City").click()
    assert act.inner_text() == "Change City to Beach"
    if SHOTS:
        page.screenshot(path=str(SHOTS / "mistakes-change.png"))
    page.get_by_role("button", name="Add Beach").click()
    assert act.inner_text() == "Remove City"
    page.get_by_role("button", name="Add Beach").click()
    act.click()
    page.wait_for_function(f"!document.querySelector('.photo img')?.src.includes('{world.wrong}')")
    q = server["http"].get("/api/pending-writes").json()["items"]
    assert sorted(w["kind"] for w in q) == ["tag_add", "tag_remove"]
    page.get_by_role("button", name="Undo").click()
    page.wait_for_function(f"document.querySelector('.photo img')?.src.includes('{world.wrong}')")
    page.get_by_role("button", name="Remove City").wait_for()
    assert act.inner_text() == "Keep City"
    act.click()
    page.wait_for_function(f"!document.querySelector('.photo img')?.src.includes('{world.wrong}')")
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    page.goto(server["base"])
    page.get_by_text("Check for mistakes").wait_for()
    if SHOTS:
        page.wait_for_timeout(600)
        page.screenshot(path=str(SHOTS / "home.png"))


def test_copy_tags(server, page, world):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    http = server["http"]
    cats = [world.tags[c] for c in ("Place", "Subject")]
    http.put("/api/sort/setup", json={"tag_id": world.tags["Inbox"], "category_ids": cats})
    shot = lambda n: SHOTS and (page.wait_for_timeout(400), page.screenshot(path=str(SHOTS / n)))  # noqa: E731
    page.goto(f"{server['base']}/tags")
    page.get_by_role("link", name="Copy tags between photos").click()
    tiles = page.locator(".tile")
    tiles.first.wait_for()
    shot("copy-start.png")
    d = http.get("/api/copy").json()
    name = [t["name"] for t in d["tags"]]
    on = {a: {name[i] for i in ts} for a, _, ts in d["photos"]}
    show = page.get_by_label("Show photos")
    tile = lambda a: page.locator(f"[data-asset='{a}']")  # noqa: E731
    # An untagged photo can't be the source.
    show.select_option("Untagged")
    tiles.first.click()
    page.get_by_text("That photo has no tags to copy").wait_for()
    show.select_option("Place/Beach")
    src = next(a for a in on if on[a] == {"Place/Beach", "Subject/Dog"})
    tile(src).click()
    chips = page.get_by_role("region", name="Copy from")
    chips.get_by_role("button", name="Dog").wait_for()
    # Copy to an untagged photo and one with another place.
    show.select_option("")
    other = next(a for a in on if on[a] == {"Place/City", "Subject/Dog"})
    bare = next(a for a in on if on[a] == {"Inbox"})
    tile(bare).click()
    while not tile(other).count():
        page.mouse.wheel(0, 4000)
        page.wait_for_timeout(100)
    tile(other).click()
    cell = lambda a: page.locator(".cell", has=tile(a)).locator(".caption")  # noqa: E731
    assert cell(bare).inner_text() == "+ Beach, Dog" and cell(other).inner_text() == "keeps City"
    page.get_by_role("button", name="Copy to 1 photo").get_by_text("1 keeps a different tag").wait_for()
    page.get_by_label("Replace tags in one-tag categories").check()
    assert cell(other).inner_text().split("\n") == ["+ Beach", "− City"]
    shot("copy-preview.png")
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    page.get_by_role("button", name="Copy to 2 photos").click()
    page.get_by_text("Tags copied to 2 photos").wait_for()
    q = {(w["kind"], w["immich_tag_id"], w["asset_id"]) for w in http.get("/api/pending-writes").json()["items"]}
    t = world.tags
    assert q == {("tag_add", t["Place/Beach"], bare), ("tag_add", t["Subject/Dog"], bare),
                 ("tag_add", t["Place/Beach"], other), ("tag_remove", t["Place/City"], other)}
    assert cell(other).inner_text() == "Beach, Dog"
    page.get_by_role("button", name="Undo").click()
    page.get_by_role("button", name="Copy to 2 photos").wait_for()
    assert http.get("/api/pending-writes").json()["total"] == 0
    # Leaving a tag out, and the full names under the large photo.
    chips.get_by_role("button", name="Beach").click()
    assert cell(other).inner_text() == "has them all"
    cell(other).click()
    page.locator(".details").get_by_text("Place/City").wait_for()
    shot("copy-large.png")
    page.get_by_role("button", name="Close full screen").click()
    # Photos out of view don't stay picked.
    show.select_option("Untagged")
    page.get_by_role("button", name="Copy to 1 photo").wait_for()


def test_similar_shots(server, page, world):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    http, t, b = server["http"], world.tags, world.burst
    cats = [t["Place"], t["Subject"]]
    http.put("/api/sort/setup", json={"tag_id": t["Burst"], "category_ids": cats})
    copy = lambda a, *names: http.post("/api/copy", json={"asset_ids": [a], "tag_ids": [t[n] for n in names]})  # noqa: E731
    for s in ("s0", "s1", "s2", "s3"):
        copy(b[s], "Subject/Dog")
    copy(b["s0"], "Place/Beach")
    page.goto(server["base"])
    page.get_by_role("link", name="Compare similar shots").click()
    card = page.get_by_role("region", name="Similar shots").filter(has=page.locator(f"[data-shot='{b['s0']}']"))
    card.wait_for()
    assert "All have Dog" in card.inner_text() and card.locator(".extra").all_inner_texts() == ["Beach"]
    total = http.get("/api/status").json()["similar"]
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=str(SHOTS / "similar.png"))
    shot = lambda s: card.locator(f"[data-shot='{b[s]}']")  # noqa: E731
    shot("s1").get_by_role("button", name="View large").click()
    page.get_by_role("button", name="Close full screen").click()
    shot("s0").get_by_role("button", name="Copy from this").click()
    assert "+ Beach" in shot("s1").inner_text()
    shot("s3").get_by_role("button", name="Copy to this").click()  # leave one out
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=str(SHOTS / "similar-copy.png"))
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    page.get_by_role("button", name="Copy to 2 photos").click()
    page.get_by_text("Tags copied to 2 photos").wait_for()
    assert card.locator(".extra").all_inner_texts() == ["Beach"] * 3  # s3 still differs
    card.get_by_role("button", name="Fine as they are").click()
    card.wait_for(state="detached")
    page.get_by_role("button", name=f"Similar shots {total - 1}", exact=True).wait_for()
    page.get_by_role("button", name="Undo").click()
    card.wait_for()
    shot("s0").get_by_role("button", name="Copy from this").click()
    page.get_by_role("button", name="Copy to 1 photo").click()
    card.wait_for(state="detached")
    page.get_by_role("button", name="All photos").click()
    page.locator(".tile").first.wait_for()


def test_rename_and_move_a_tag(server, page, world, pg):  # noqa: F811
    from tests.test_tagmove import link

    page.set_viewport_size({"width": 390, "height": 844})
    http, mock, t = server["http"], server["mock"], world.tags
    link(mock, world.lib, pg, "world_sort_ui")
    shot = lambda n: SHOTS and (page.wait_for_timeout(300), page.screenshot(path=str(SHOTS / n), full_page=True))  # noqa: E731
    page.goto(f"{server['base']}/tags")
    page.get_by_role("button", name="Show tags in Place", exact=True).click()
    page.get_by_role("link", name="Beach").wait_for()
    shot("tags-tree.png")
    page.goto(f"{server['base']}/tags/{t['Place']}")
    page.get_by_text("Rename or move").click()
    page.get_by_label("Name").fill("Places")
    plan = page.get_by_test_id("plan")
    plan.get_by_text("Place/Beach → Places/Beach").wait_for()
    assert plan.get_by_role("button", name="Rename").is_disabled()  # dry run
    shot("tag-rename.png")
    object.__setattr__(server["ctx"].cfg, "dry_run_forced", False)
    assert http.put("/api/settings", json={"dry_run": False}).status_code == 200
    page.get_by_label("Name").fill("Location")
    plan.get_by_text("Place/Beach → Location/Beach").wait_for()
    page.get_by_role("button", name="Rename").click()
    page.get_by_text("Now called Location").wait_for()
    page.get_by_role("heading", name="Location", exact=True).wait_for()

    page.goto(f"{server['base']}/tags/{t['Subject/Car']}")
    page.get_by_text("Rename or move").click()
    page.get_by_label("Inside").select_option(t["Outer"])
    plan.get_by_text("Subject/Car → Outer/Car").wait_for()
    page.get_by_label("Delete the old tag from Immich once empty").check()
    shot("tag-move.png")
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    n = len(mock.tag_assets[t["Subject/Car"]])
    page.get_by_role("button", name="Move", exact=True).click()
    page.get_by_text("1 old tag deleted").wait_for()
    assert page.get_by_text(f"{n} photos moved over.").is_visible()
    page.get_by_role("heading", name="Car", exact=True).wait_for()
    page.locator(".sub", has_text=f"{n} photos").wait_for()
    shot("tag-moved.png")
    page.get_by_label("Inside").select_option(t["Subject"])
    page.get_by_label("Name").fill("dog")
    page.get_by_text("Subject/Dog already exists.").wait_for()
    shot("tag-combine.png")


def test_with_one_tag_without_another(server, page, world):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    t, links = world.tags, world.lib.tag_assets
    on = lambda name: {a for a, x in links if any(x == i for n, i in t.items() if n == name or n.startswith(name + "/"))}  # noqa: E731
    page.goto(f"{server['base']}/tags/{t['Place/Beach']}")
    page.get_by_role("link", name="those without another tag").click()
    shown = lambda k: page.get_by_text(f"{k} photos", exact=True).wait_for()  # noqa: E731
    shown(len(on("Place/Beach")))
    page.get_by_label("Without tag").select_option("without Subject/Dog")
    want = on("Place/Beach") - on("Subject/Dog")
    shown(len(want))
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=str(SHOTS / "without.png"))
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    assert {e.get_attribute("data-asset") for e in page.locator(".tile").all()} == want
    page.reload()
    shown(len(want))
    page.get_by_label("Without tag").select_option("without Subject")  # those inside it count
    page.get_by_text("No photos here.").wait_for()
    page.get_by_label("Show photos").select_option("")
    shown(len(world.lib.assets) - 1 - len(on("Subject")))  # Bob's one isn't listed


def test_videos_are_marked(server, page, world, pg):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    http = server["http"]
    http.put("/api/sort/setup", json={"tag_id": world.tags["Inbox"], "category_ids": [world.tags["Place"]]})
    a = http.get("/api/sort").json()["items"][0]["photos"][0]["asset_id"]
    s = http.get(f"/api/tags/{server['tag']}/suggestions").json()["items"][0]["asset_id"]
    with pg.connect("world_sort_ui") as c:
        c.execute("UPDATE asset SET type = 'VIDEO' WHERE id = ANY(%s::uuid[])", ([a, s],))
    page.goto(f"{server['base']}/sort")
    page.get_by_text("This is a video.").wait_for()
    page.get_by_role("img", name="Video").wait_for()
    assert page.locator(".chip[aria-pressed=true]").count() == 0
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=str(SHOTS / "video-sort.png"))
    page.get_by_role("button", name="All photos").click()
    page.locator(f"[data-asset='{a}']").get_by_role("img", name="Video").wait_for()
    page.goto(f"{server['base']}/review?tag={server['tag']}")
    page.locator(f"[data-asset='{s}']").get_by_role("img", name="Video").wait_for()


def test_lost_tags(server, page, world):  # noqa: F811
    from tagger.state import PendingWrite

    page.set_viewport_size({"width": 390, "height": 844})
    photos = sorted(world.truth)[:5]
    with server["ctx"].sessions.begin() as s:  # added by the app once, and not on the photos
        s.add_all(PendingWrite(kind="tag_add", immich_tag_id=world.tags["Place/Moon"], asset_id=a, status="applied") for a in photos)
    page.goto(f"{server['base']}/settings")
    page.get_by_role("link", name="Lost tags").click()
    page.get_by_role("link", name="Place/Moon").click()
    page.get_by_role("button", name="Put back on all 5").wait_for()
    page.locator(f"[data-asset='{photos[0]}']").click()
    page.locator(f"[data-asset='{photos[1]}']").click()
    page.get_by_role("button", name="Put back on 2").wait_for()
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=str(SHOTS / "lost.png"))
    page.get_by_role("button", name="Meant to be gone").click()
    page.get_by_text("2 photos won't be listed again").wait_for()
    page.get_by_role("button", name="Put back on all 3").click()
    page.get_by_text("Place/Moon queued for 3 photos (dry run)").wait_for()
    page.get_by_text("Nothing is missing.").wait_for()
    q = server["http"].get("/api/pending-writes").json()["items"]
    assert {w["asset_id"] for w in q} == set(photos[2:]) and {w["kind"] for w in q} == {"tag_add"}
