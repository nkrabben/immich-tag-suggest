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
    boxes = page.get_by_role("group", name="Categories")
    assert boxes.get_by_role("checkbox").count() == 4  # Outer has no options of its own
    for c in ("Subject", "Place"):
        boxes.get_by_role("checkbox", name=c, exact=True).check()
    assert page.locator("#sorting h2").bounding_box()["y"] < 400  # the link lands on the card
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

    # Skip leaves it for later.
    page.get_by_role("button", name="Skip").click()
    assert img.get_attribute("src") != first and "60 of 60" in left.inner_text()
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    assert server["mock"].writes == []
