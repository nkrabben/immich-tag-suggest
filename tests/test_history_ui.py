"""The change history, threshold advice and snapshots in the browser."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from tagger.state import ActionLog, Suggestion, TrackedTag, utcnow
from tests.test_ui import CHROMIUM, SHOTS, WEB_BUILD, browser_type_launch_args, server  # noqa: F401

pytestmark = [
    pytest.mark.skipif(not (WEB_BUILD / "index.html").exists(), reason="UI not built (cd web && npm run build)"),
    pytest.mark.skipif(CHROMIUM is None, reason="chromium not installed"),
]


def shot(page, name: str) -> None:
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=str(SHOTS / name), full_page=True)


def test_history_and_advice(server, page, world):  # noqa: F811
    page.set_viewport_size({"width": 390, "height": 844})
    http, ctx = server["http"], server["ctx"]
    with ctx.sessions.begin() as s:
        found = list(s.scalars(select(Suggestion).where(Suggestion.writable).order_by(Suggestion.id)))
        now = utcnow()
        # Reviewed in the last months: the sure ones accepted, the unsure ones not.
        old = [a.id for a in world.lib.assets.values() if a.owner == world.a and a.id not in {x.asset_id for x in found}][:60]
        for i, a in enumerate(old):
            no = i % 4 == 0
            s.add(Suggestion(tracked_tag_id=server["tag"], asset_id=a, owner_id=world.a, writable=True, run_id=found[0].run_id,
                             score=0.99 - i / 10000 if not no else 0.95, status="rejected" if no else "accepted",
                             decided_at=now - timedelta(days=31 * ((i * 5) % 7 + (i % 7 == 3)))))
    yes, no = [x.id for x in found[:3]], [x.id for x in found[3:5]]
    http.post("/api/suggestions/decide", json={"ids": no, "decision": "reject"})
    http.post("/api/suggestions/decide", json={"ids": yes, "decision": "accept"})
    with ctx.sessions.begin() as s:  # long past undo
        for a in s.scalars(select(ActionLog)):
            a.created_at -= timedelta(hours=1)

    page.goto(f"{server['base']}/tags/{world.tags['Dog']}")
    chart = page.get_by_test_id("quality")
    chart.wait_for()
    chart.get_by_role("button").last.hover()
    assert "accepted:" in chart.locator(".read").inner_text()
    shot(page, "quality.png")
    chart.get_by_text("As a table").click()
    assert chart.locator("tbody tr").count() == chart.get_by_role("group").get_by_role("button").count()
    advice = page.get_by_test_id("advice")
    advice.get_by_role("button", name="Use").click()
    page.get_by_text("give no reason to change").or_(page.get_by_text("You accept nearly everything")).wait_for()
    with ctx.sessions() as s:
        assert s.scalar(select(TrackedTag.threshold)) is not None

    page.get_by_role("link", name="Changes").click()
    page.locator("article").nth(1).wait_for()
    first = page.locator("article").first
    assert "Accepted suggestions" in first.inner_text() and "3 photos" in first.inner_text()
    shot(page, "history.png")
    first.get_by_role("button", name="Take back").click()
    first.get_by_role("button", name="Take back", exact=True).click()
    page.get_by_text("Taken back.").wait_for()
    page.wait_for_function("document.querySelectorAll('article.undone').length === 1")
    assert http.get(f"/api/tags/{server['tag']}/suggestions?limit=1").json()["counts"]["accepted"] == 45
    # By photo: from a thumbnail, and from a pasted link.
    page.locator("article").nth(1).locator(".thumbs button").first.click()
    page.get_by_role("button", name="Everything done to this photo").click()
    page.wait_for_function("document.querySelectorAll('article').length === 1")
    asset = found[-1].asset_id
    page.get_by_label("Photo", exact=True).fill(f"https://immich.example/photos/{asset}")
    page.get_by_label("Photo", exact=True).press("Enter")
    page.get_by_text("Nothing was done here").wait_for()

    page.goto(f"{server['base']}/settings/backups")
    page.get_by_role("button", name="Write one now").click()
    page.get_by_text("tagger-20").wait_for()
    with page.expect_download() as d:
        page.get_by_role("link", name="Tag changes (CSV)").click()
    assert d.value.suggested_filename == "tag-changes.csv"
    shot(page, "backups.png")
