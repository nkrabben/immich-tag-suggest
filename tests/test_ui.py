"""Playwright smoke test for Review (spec §10 Phase 2).

Runs the real app (built UI + API) on a local port against the synthetic
Postgres library, with the mocked Immich API. Uses the system Chromium.
"""

from __future__ import annotations

import os
import shutil
import socket
import struct
import threading
import time
import zlib
from pathlib import Path

import httpx
import pytest
import uvicorn

from tagger import config
from tagger.api.context import build
from tagger.app import WEB_BUILD, create_app
from tests.mock_immich import MockImmich

CHROMIUM = shutil.which("chromium") or shutil.which("chromium-browser")
pytestmark = [
    pytest.mark.skipif(not (WEB_BUILD / "index.html").exists(), reason="UI not built (cd web && npm run build)"),
    pytest.mark.skipif(CHROMIUM is None, reason="chromium not installed"),
]

SHOTS = Path(os.environ.get("TAGGER_SCREENSHOTS", "")) if os.environ.get("TAGGER_SCREENSHOTS") else None


@pytest.fixture(scope="session")
def browser_type_launch_args():
    return {"executable_path": CHROMIUM, "args": ["--no-sandbox"]}


def png(w: int, h: int, rgb: tuple[int, int, int]) -> bytes:
    """A solid-colour PNG, so thumbnails have real aspect ratios."""
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


@pytest.fixture(scope="session")
def media(tmp_path_factory):
    """Shared by all tests: the synthetic libraries are the same every time, and
    writing thousands of files took most of each test's setup. Read-only."""
    return tmp_path_factory.mktemp("media")


@pytest.fixture
def server(pg, world, tmp_path, media):
    for i, a in enumerate(world.lib.assets.values()):
        for kind, (w, h) in (("thumbnail", (64, 48) if i % 3 else (36, 64)), ("preview", (320, 240))):
            p = media / f"thumbs/{a.owner}/{a.id[:2]}/{a.id}-{kind}.webp"
            if p.exists():
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(png(w, h, ((i * 37) % 200 + 30, (i * 91) % 200 + 30, (i * 53) % 200 + 30)))

    cfg = config.load({**pg.env("world"), "IMMICH_API_KEY": "test-key", "DATA_DIR": str(tmp_path / "data"),
                       "DRY_RUN": "true", "IMMICH_URL": "http://immich", "IMMICH_MEDIA_PATH": str(media),
                       "AUTH_DISABLED": "true"})
    mock = MockImmich(owner_id=world.a)
    ctx = build(cfg, mock.client())
    app = create_app(cfg, ctx)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    while not srv.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    http = httpx.Client(base_url=base)
    tag = http.post("/api/tags", json={"immich_tag_id": world.tags["Dog"]}).json()["id"]
    ctx.runner.run_now()
    yield {"base": base, "http": http, "tag": tag, "ctx": ctx, "mock": mock}
    srv.should_exit = True
    th.join(5)


def counts(srv) -> dict:
    return srv["http"].get(f"/api/tags/{srv['tag']}/suggestions?limit=1").json()["counts"]


def settle(srv, decided: int, timeout: float = 10) -> dict:
    """Wait for the UI's background API calls to land."""
    end = time.monotonic() + timeout
    while True:
        c = counts(srv)
        if c["accepted"] + c["rejected"] == decided or time.monotonic() > end:
            return c
        time.sleep(0.1)


def test_review_smoke(server, page):
    page.goto(f"{server['base']}/review?tag={server['tag']}")
    tiles = page.locator(".tile")
    tiles.first.wait_for()
    pending = counts(server)["pending"]
    assert tiles.count() == min(pending, 200)
    assert page.get_by_role("link", name="Dry run").is_visible()
    if SHOTS:
        page.wait_for_timeout(500)
        page.screenshot(path=str(SHOTS / "review.png"))

    # Shift-click a range of 5, reject them.
    tiles.nth(0).click()
    tiles.nth(4).click(modifiers=["Shift"])
    assert page.get_by_text("5 selected").is_visible()
    page.keyboard.press("r")
    assert settle(server, 5)["rejected"] == 5
    assert tiles.count() == min(pending - 5, 200)
    # Menu counts follow: the sidebar badge and the tag picker.
    badge = page.locator("nav .count")
    picker = page.get_by_label("Tag").locator("option:checked")
    page.wait_for_function(f"document.querySelector('nav .count')?.textContent.trim() === '{pending - 5}'")
    assert picker.inner_text().endswith(f"({pending - 5})")

    # Undo brings them back, on screen and on the server.
    page.keyboard.press("Control+z")
    c = settle(server, 0)
    assert c["rejected"] == 0 and c["pending"] == pending
    page.wait_for_function(f"document.querySelectorAll('.tile').length === {min(pending, 200)}")
    page.wait_for_function(f"document.querySelector('nav .count')?.textContent.trim() === '{pending}'")
    assert badge.inner_text().strip() == str(pending) and picker.inner_text().endswith(f"({pending})")

    # Fast mode: 50 keyboard decisions in under a minute.
    page.keyboard.press("f")
    page.locator(".fast .big").wait_for()
    if SHOTS:
        page.screenshot(path=str(SHOTS / "fast.png"))
    t0 = time.monotonic()
    for i in range(50):
        page.keyboard.press("a" if i % 3 == 0 else "r")
    c = settle(server, 50)
    elapsed = time.monotonic() - t0
    assert c["accepted"] + c["rejected"] == 50, c
    assert elapsed < 60
    assert page.get_by_test_id("progress").inner_text().startswith("50 of")

    # Accepts of own photos are queued, never sent.
    assert server["mock"].writes == []
    st = server["http"].get("/api/status").json()
    assert st["dry_run"]["queued"] > 0


@pytest.fixture
def phone(browser):
    ctx = browser.new_context(viewport={"width": 390, "height": 780}, has_touch=True, is_mobile=True, device_scale_factor=2)
    yield ctx.new_page()
    ctx.close()


def shot(page, name):
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=str(SHOTS / f"{name}.png"))


def test_phone_tabs_and_review_dock(server, phone):
    page = phone
    page.goto(f"{server['base']}/review?tag={server['tag']}")
    tiles = page.locator(".tile")
    tiles.first.wait_for()
    nav = page.locator("nav")
    dock = page.locator(".dock")

    # The four jobs are always one tap away, below everything docked at the bottom.
    assert nav.get_by_role("link").count() == 4 and nav.bounding_box()["y"] > 700
    assert tiles.first.bounding_box()["y"] < 330  # photos start in the top half
    shot(page, "phone-review")

    tiles.nth(0).tap()
    tiles.nth(1).tap()
    assert dock.get_by_text("2 selected").is_visible()
    shot(page, "phone-dock")
    accept, reject = (dock.get_by_role("button", name=n) for n in ("Accept", "Reject"))
    if accept.count() == 0:
        accept = dock.get_by_role("button", name="Match")
    d, n = dock.bounding_box(), nav.bounding_box()
    assert d["y"] + d["height"] <= n["y"] + 1
    boxes = [reject.bounding_box(), accept.bounding_box()]
    assert all(b["height"] >= 48 and b["width"] >= 150 for b in boxes)  # easy thumb targets, side by side
    assert abs(boxes[0]["y"] - boxes[1]["y"]) < 1
    reject.tap()
    assert settle(server, 2)["rejected"] == 2
    assert dock.count() == 0
    page.get_by_text("Rejected 2 photos").wait_for()
    shot(page, "phone-undo")
    page.locator(".snack").get_by_role("button", name="Undo").tap()
    assert settle(server, 0)["rejected"] == 0

    page.get_by_role("button", name="Fast mode").tap()
    page.locator(".fast .big").wait_for()
    shot(page, "phone-fast")
    page.get_by_label("Next photo").tap()
    page.locator(".fast").get_by_role("button", name="Reject").tap()
    assert settle(server, 1)["rejected"] == 1
    page.locator(".fast").get_by_role("button", name="Undo").tap()
    assert settle(server, 0)["rejected"] == 0


def test_clear_all_and_undo(server, phone):
    phone.goto(f"{server['base']}/review")
    phone.locator(".tile").first.wait_for()
    n = counts(server)["pending"]
    phone.get_by_role("button", name="Clear all").click()
    shot(phone, "clear")
    assert phone.evaluate("document.documentElement.scrollWidth <= innerWidth")
    phone.get_by_role("button", name=f"Clear {n} for every tag").click()
    phone.get_by_text("Nothing pending for this tag").wait_for()
    assert counts(server)["pending"] == 0 and phone.locator(".tile").count() == 0
    assert phone.get_by_role("button", name="Clear all").is_disabled()
    shot(phone, "cleared")
    phone.get_by_role("button", name="Undo").click()
    phone.locator(".tile").first.wait_for()
    assert counts(server)["pending"] == n


def test_grid_never_crops_and_large_view_is_about_one_photo(server, phone):
    page = phone
    page.goto(f"{server['base']}/review?tag={server['tag']}")
    tiles = page.locator(".tile")
    tiles.first.wait_for()
    # Portrait and landscape test images: each tile takes its photo's exact shape.
    crop = """() => [...document.querySelectorAll('.tile')].slice(0, 12).map(t => {
        const i = t.querySelector('img'), b = t.getBoundingClientRect();
        return i.naturalHeight ? Math.abs(b.width / b.height - i.naturalWidth / i.naturalHeight) : 9 })"""
    page.wait_for_function(f"({crop})().every(d => d < 0.03)")
    shot(page, "phone-grid")

    # Select two, look at a third, reject it: only that one goes, the selection stays.
    tiles.nth(0).tap()
    tiles.nth(1).tap()
    third = tiles.nth(2).get_attribute("data-asset")
    tiles.nth(2).tap()
    tiles.nth(2).tap()
    big = page.locator(".fast .big")
    big.wait_for()
    assert third in big.get_attribute("src") and "size=preview" in big.get_attribute("src")
    fit = big.bounding_box()["width"]
    page.get_by_label("Zoom in").tap()
    page.get_by_label("Fit to screen").wait_for()
    assert big.bounding_box()["width"] >= 1.9 * fit * 0.9
    shot(page, "phone-zoom")
    page.get_by_label("Fit to screen").tap()
    page.get_by_label("Zoom in").wait_for()
    page.locator(".fast").get_by_role("button", name="Reject").tap()
    assert settle(server, 1)["rejected"] == 1
    page.locator(".fast").get_by_role("button", name="Close").tap()
    assert page.locator(".dock").get_by_text("2 selected").is_visible()
    assert page.locator(f"[data-asset='{third}']").count() == 0


def test_phone_settings_connection_and_servers(server, phone, pg):
    page = phone
    page.goto(server["base"] + "/settings")
    shot(page, "phone-settings")
    page.get_by_role("link", name="Connection and login").tap()
    page.get_by_role("heading", name="Connection").wait_for()
    page.get_by_role("button", name="Test connection").tap()
    page.get_by_text("tags of Owner").wait_for()
    page.get_by_text("photos with smart search data").wait_for()
    page.get_by_label("Address you open in a browser").first.fill("https://photos.example")
    page.locator("#connection").get_by_role("button", name="Save", exact=True).tap()
    page.get_by_role("button", name="Reset address you open in a browser to default").wait_for()
    assert server["http"].get("/api/settings").json()["env"]["immich_public_url"] == "https://photos.example"
    page.locator("#connection").scroll_into_view_if_needed()
    shot(page, "phone-connection")

    # The same database stands in for a second server: no file checksums and no
    # model name in it, so the app has to ask.
    env = pg.env("world")
    page.goto(server["base"] + "/settings/servers")
    page.get_by_role("button", name="Add server").tap()
    f = page.locator("#servers")
    f.get_by_label("Name", exact=True).fill("Cabin")
    f.get_by_label("Host").fill(env["DB_HOST"])
    f.get_by_label("Port").fill(env["DB_PORT"])
    f.get_by_label("Database").fill("world")
    f.get_by_role("button", name="Save and test").tap()
    f.get_by_text("Can't verify the CLIP model").wait_for()
    f.scroll_into_view_if_needed()
    shot(page, "phone-server")
    f.get_by_role("button", name="It's the same model").tap()
    f.get_by_text("confirmed by you").wait_for()
    # Nothing sticks out sideways on a phone.
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.goto(server["base"] + "/tags")
    page.get_by_text("How matching works").tap()
    page.get_by_text("Averages the tag's photos").wait_for()
    shot(page, "phone-strategies")


def test_no_page_is_wider_than_a_phone(server, phone, world):
    page = phone
    for path in ("", "sort", "review", "review/mistakes", "tags", f"tags/{world.tags['Dog']}", "runs", "runs/1", "settings", "settings/sorting", "settings/schedule",
                 "settings/suggestions", "settings/safety", "settings/connection", "settings/servers"):
        page.goto(f"{server['base']}/{path}")
        page.wait_for_load_state("networkidle")
        shot(page, "p-" + (path.replace("/", "-")[:14] or "home"))
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), path


def test_other_pages_render(server, page, world):
    base = server["base"]
    page.goto(base + "/")
    jobs = page.get_by_test_id("jobs")
    jobs.get_by_text("Set up sorting").wait_for()
    assert jobs.get_by_text("Review matches").is_visible()
    assert page.get_by_text("Runs only when you start one").is_visible()  # no nightly tags yet
    if SHOTS:
        page.screenshot(path=str(SHOTS / "dashboard.png"))
    page.goto(base + "/runs")
    page.locator("summary").click()
    page.get_by_label("Dog").check()
    page.get_by_role("button", name="New photos").click()
    page.get_by_text("Run started for 1 tag").wait_for()
    runs = server["http"].get("/api/runs").json()["items"]
    assert runs[0]["tag_names"] == ["Dog"] and runs[0]["trigger"] == "manual"

    # Tags: a tree with one page per tag.
    page.goto(base + "/tags")
    page.get_by_role("button", name="Show tags in Animals").click()
    page.get_by_role("button", name="Track Animals/Cat").click()
    page.get_by_text("Tracking Animals/Cat").wait_for()
    page.get_by_role("button", name="Tracked 2").click()
    page.get_by_role("link", name="Dog", exact=False).first.wait_for()
    page.goto(f"{base}/tags/{world.tags['Dog']}")
    page.get_by_role("heading", name="Dog").wait_for()
    page.get_by_label("Nightly").check()
    for _ in range(50):
        if server["http"].get("/api/status").json()["nightly_tags"] == 1:
            break
        page.wait_for_timeout(100)
    assert server["http"].get("/api/status").json()["next_run"]
    page.goto(base + "/runs")
    page.locator("table a").first.click()
    page.get_by_text("Per tag").wait_for()
    page.goto(base + "/settings/schedule")
    page.get_by_text("Every day at 3 AM").wait_for()
    page.get_by_label("Cron expression").fill("30 4 * * 1-5")
    page.get_by_text("Weekdays at 4:30 AM").wait_for()
    page.get_by_role("button", name="Save", exact=True).click()
    page.get_by_text("Saved").wait_for()
    assert server["http"].get("/api/settings").json()["schedule_cron"] == "30 4 * * 1-5"
    page.goto(base + "/settings/safety")
    page.get_by_text("Queued changes").wait_for()
    assert page.get_by_label("Dry run: record decisions").is_disabled()  # forced by DRY_RUN
    # Exclude a tag: search, pick, then remove it again.
    page.goto(base + "/settings/suggestions")
    page.get_by_label("Add excluded tag").fill("Anim")
    page.locator(".found").get_by_role("button", name="Animals", exact=True).click()
    page.get_by_role("button", name="Remove Animals").wait_for()
    page.goto(base + "/settings/sorting")  # the same list is there too
    page.get_by_role("button", name="Remove Animals").wait_for()
    if SHOTS:
        page.locator("#skip").scroll_into_view_if_needed()
        page.screenshot(path=str(SHOTS / "skip.png"))
    page.get_by_label("Photos in the locked folder").check()
    page.get_by_text("Saved").first.wait_for()
    assert server["http"].get("/api/settings").json()["skip_locked"] is True
    assert [t["name"] for t in server["http"].get("/api/settings").json()["exclude_tags"]] == ["Animals"]
    page.get_by_role("button", name="Remove Animals").click()
    page.get_by_role("button", name="Remove Animals").wait_for(state="detached")
    assert server["http"].get("/api/settings").json()["exclude_tags"] == []
