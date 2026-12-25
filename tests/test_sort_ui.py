"""Playwright: set up sorting, then sort photos, at phone size."""

from __future__ import annotations

import pytest

from tests.test_sort import build_sort_world
from tests.test_ui import SHOTS, browser_type_launch_args, pytestmark, server  # noqa: F401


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
    order = page.locator(".order li .grow")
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
    place.get_by_role("button", name="All 5…").click()
    shot("sort-all.png")
    place.locator(".all").get_by_role("button", name="Moon").click()
    page.get_by_role("region", name="Subject").get_by_role("button", name="None").click()
    page.get_by_role("button", name="Save & next").click()
    page.wait_for_function("document.querySelector('[data-testid=left]').textContent.includes('59 of 60')")
    assert img.get_attribute("src") != first
    q = server["http"].get("/api/pending-writes").json()["items"]
    assert [(w["kind"], w["immich_tag_id"]) for w in q] == [("tag_add", world.tags["Place/Moon"])]

    # Undo brings the photo back with the same choices.
    page.get_by_role("button", name="Undo").click()
    page.wait_for_function("document.querySelector('[data-testid=left]').textContent.includes('60 of 60')")
    assert img.get_attribute("src") == first
    assert place.get_by_role("button", name="Moon").get_attribute("aria-pressed") == "true"

    # A name that doesn't exist yet can be created on the spot.
    place.get_by_role("button", name="All 5…").click()
    place.get_by_label("Search Place").fill("Lake")
    place.get_by_role("button", name="Create “Lake” in Place").click()
    shot("sort-new.png")
    page.get_by_role("button", name="Save & next").click()
    page.wait_for_function("document.querySelector('[data-testid=left]').textContent.includes('59 of 60')")
    assert server["http"].get("/api/pending-writes").json()["items"][0]["tag_name"].endswith("Lake (new)")
    place.get_by_role("button", name="All 6…").click()
    assert place.locator(".all").get_by_role("button", name="Lake").is_visible()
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
    page.get_by_role("button", name="Change to Beach").click()
    page.wait_for_function(f"!document.querySelector('.photo img')?.src.includes('{world.wrong}')")
    q = server["http"].get("/api/pending-writes").json()["items"]
    assert sorted(w["kind"] for w in q) == ["tag_add", "tag_remove"]
    page.get_by_role("button", name="Undo").click()
    page.wait_for_function(f"document.querySelector('.photo img')?.src.includes('{world.wrong}')")
    page.get_by_role("button", name="Keep City").click()
    page.wait_for_function(f"!document.querySelector('.photo img')?.src.includes('{world.wrong}')")
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    page.goto(server["base"])
    page.get_by_text("Check for mistakes").wait_for()
    if SHOTS:
        page.wait_for_timeout(600)
        page.screenshot(path=str(SHOTS / "home.png"))
