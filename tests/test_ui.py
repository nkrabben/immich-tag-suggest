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


@pytest.fixture
def server(pg, world, tmp_path):
    media = tmp_path / "media"
    for i, a in enumerate(world.lib.assets.values()):
        for kind, (w, h) in (("thumbnail", (64, 48) if i % 3 else (36, 64)), ("preview", (320, 240))):
            p = media / f"thumbs/{a.owner}/{a.id[:2]}/{a.id}-{kind}.webp"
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
    assert page.locator("[data-banner=dry_run]").is_visible()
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


def test_other_pages_render(server, page):
    base = server["base"]
    page.goto(base + "/")
    page.get_by_role("button", name="Run all").wait_for()
    assert page.get_by_text("Pending suggestions").is_visible()
    assert page.get_by_text("Runs only when you start one").is_visible()  # no nightly tags yet
    run_sel = page.get_by_role("button", name="Run selected")
    assert run_sel.is_disabled()
    page.get_by_label("Select Dog").check()
    run_sel.click()
    page.get_by_text("Run started for 1 tag").wait_for()
    runs = server["http"].get("/api/runs").json()["items"]
    assert runs[0]["tag_names"] == ["Dog"] and runs[0]["trigger"] == "manual"
    page.goto(base + "/tags")
    page.get_by_text("New tags found in Immich").wait_for()
    assert page.get_by_role("heading", name="Dog").is_visible()
    page.get_by_label("Nightly (include in scheduled runs)").check()
    for _ in range(50):
        if server["http"].get("/api/status").json()["nightly_tags"] == 1:
            break
        page.wait_for_timeout(100)
    assert server["http"].get("/api/status").json()["next_run"]
    page.goto(base + "/runs")
    page.locator("table a").first.click()
    page.get_by_text("Per tag").wait_for()
    page.goto(base + "/settings")
    page.get_by_text("Queued changes").wait_for()
    page.get_by_text("Every day at 3 AM").wait_for()
    cron = page.get_by_label("Cron expression")
    cron.fill("30 4 * * 1-5")
    page.get_by_text("Weekdays at 4:30 AM").wait_for()
    page.get_by_role("button", name="Save").click()
    page.get_by_text("Saved").wait_for()
    assert server["http"].get("/api/settings").json()["schedule_cron"] == "30 4 * * 1-5"
    assert page.get_by_label("Dry run: record decisions").is_disabled()  # forced by DRY_RUN
    # Exclude a tag: search, pick, then remove it again.
    page.get_by_label("Add excluded tag").fill("Anim")
    page.locator(".found").get_by_role("button", name="Animals", exact=True).click()
    page.get_by_role("button", name="Remove Animals").wait_for()
    assert [t["name"] for t in server["http"].get("/api/settings").json()["exclude_tags"]] == ["Animals"]
    page.get_by_role("button", name="Remove Animals").click()
    page.get_by_role("button", name="Remove Animals").wait_for(state="detached")
    assert server["http"].get("/api/settings").json()["exclude_tags"] == []
    if SHOTS:
        page.screenshot(path=str(SHOTS / "settings.png"))
    if SHOTS:
        page.goto(base + "/")
        page.get_by_role("button", name="Run all").wait_for()
        page.get_by_label("Select Dog").check()
        page.screenshot(path=str(SHOTS / "dashboard.png"))
