"""Phase 3 acceptance (spec §10): incremental runs, tag tracking, model
changes, scheduler and settings. Each test gets its own library database
that it may change, as Immich would between runs."""

from __future__ import annotations

import itertools
import uuid
from datetime import UTC, datetime

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tagger import config, review, scheduler, state
from tagger.api.context import build
from tagger.app import create_app
from tagger.state import Decision, DiscoveredTag, EmbeddedAsset, PendingWrite, Suggestion, TrackedTag
from tests.mock_immich import MockImmich
from tests.test_runner import App
from tests.world import build_world

_n = itertools.count()


class Live:
    """A world loaded into its own database, plus a superuser connection
    standing in for Immich changing its own data."""

    def __init__(self, pg, tmp_path):
        self.name = f"live{next(_n)}"
        self.w = build_world(n=1600, seed=11)
        pg.create_db(self.name)
        self.su = pg.connect(self.name)
        self.w.lib.load(self.su)
        from pgvector.psycopg import register_vector
        register_vector(self.su)
        self.app = App(pg, self.name, self.w.a, tmp_path)

    def stat(self, tag):
        return self.app.stat(tag)

    def run(self, full=False, ok=("success",)):
        r = self.app.run(full=full)
        assert r.status in ok, r.error_text
        return r

    def suggestion(self, tag, asset):
        return next((s for s in self.app.suggestions(tag) if s.asset_id == asset), None)

    def new_asset(self, owner, vec=None, created=None) -> str:
        aid = str(uuid.uuid4())
        self.su.execute('INSERT INTO asset (id, "ownerId", "createdAt", "fileCreatedAt", "originalPath") '
                        "VALUES (%s, %s, %s, %s, %s)",
                        (aid, owner, created or datetime.now(UTC), created or datetime.now(UTC), f"/x/{aid}.jpg"))
        if vec is not None:
            self.embed(aid, vec)
        return aid

    def embed(self, aid, vec):
        self.su.execute('INSERT INTO smart_search ("assetId", embedding) VALUES (%s, %s)', (aid, vec))

    def dog_like(self, k=0) -> np.ndarray:
        # Centre of the tagged dogs, nudged: clearly a dog, not a duplicate.
        v = np.mean([self.w.lib.assets[a].vec for a in self.w.groups["dog_tagged"]], axis=0)
        v = v + np.random.default_rng(k).normal(scale=0.01, size=v.shape)
        return (v / np.linalg.norm(v)).astype(np.float32)

    def close(self):
        self.app.provider.close()
        self.su.close()


@pytest.fixture
def live(pg, tmp_path):
    lv = Live(pg, tmp_path)
    yield lv
    lv.close()


@pytest.fixture
def tracked(live):
    live.app.track(("Dog", live.w.tags["Dog"]))
    live.run()
    return live


def n_eligible(live) -> int:
    with live.app.sessions() as s:
        return len(list(s.scalars(select(EmbeddedAsset.asset_id))))


# ---- incremental --------------------------------------------------------------------

def test_second_run_scores_only_new_photos(tracked):
    first = tracked.stat("Dog").scored
    assert first > 500
    tracked.run()
    assert tracked.stat("Dog").scored == 0
    a = tracked.new_asset(tracked.w.a, tracked.dog_like())
    b = tracked.new_asset(tracked.w.b, tracked.dog_like(1))
    tracked.run()
    st = tracked.stat("Dog")
    assert st.scored == 2 and st.suggested == 2
    assert tracked.suggestion("Dog", a).writable and not tracked.suggestion("Dog", b).writable


def test_late_embedding_is_scored_next_run(tracked):
    # Uploaded long ago (old createdAt), embedding computed only now.
    aid = tracked.new_asset(tracked.w.a, None, created=datetime(2020, 1, 1, tzinfo=UTC))
    tracked.run()
    assert tracked.stat("Dog").scored == 0
    tracked.embed(aid, tracked.dog_like())
    tracked.run()
    assert tracked.stat("Dog").scored == 1
    assert tracked.suggestion("Dog", aid) is not None


def test_newly_tracked_tag_gets_full_pass(tracked):
    tracked.app.track(("Animals", tracked.w.tags["Animals"]), include_descendants=True)
    tracked.run()
    assert tracked.stat("Dog").scored == 0
    animals = tracked.stat("Animals")
    assert animals.positives == 15
    assert animals.scored == n_eligible(tracked) - 15


def test_full_rescan_rescores_everything(tracked):
    before = {s.asset_id for s in tracked.app.suggestions("Dog")}
    tracked.run(full=True)
    st = tracked.stat("Dog")
    # Already-suggested photos are not candidates again; everything else is.
    assert st.scored == n_eligible(tracked) - st.positives - len(before)


# ---- tag tracking --------------------------------------------------------------------

def test_new_immich_tag_shows_as_new(tracked):
    tid = str(uuid.uuid4())
    tracked.su.execute('INSERT INTO tag (id, "userId", value) VALUES (%s, %s, %s)', (tid, tracked.w.a, "Beach"))
    # Another user's new tag never shows up.
    tracked.su.execute('INSERT INTO tag (id, "userId", value) VALUES (%s, %s, %s)',
                       (str(uuid.uuid4()), tracked.w.b, "Mountains"))
    tracked.run()
    with tracked.app.sessions() as s:
        d = s.get(DiscoveredTag, tid)
        names = set(s.scalars(select(DiscoveredTag.name)))
    assert d is not None and d.status == "new"
    assert "Mountains" not in names


def test_auto_track(tracked):
    with tracked.app.sessions.begin() as s:
        state.set_setting(s, "auto_track_min_photos", 10)
    tid = str(uuid.uuid4())
    tracked.su.execute('INSERT INTO tag (id, "userId", value) VALUES (%s, %s, %s)', (tid, tracked.w.a, "Cats"))
    with tracked.su.cursor() as c:
        c.executemany('INSERT INTO tag_asset ("assetsId", "tagsId") VALUES (%s, %s)',
                      [(a, tid) for a in tracked.w.groups["a_cat"][:12]])
    tracked.su.execute("INSERT INTO tag_closure VALUES (%s, %s)", (tid, tid))
    tracked.run()
    with tracked.app.sessions() as s:
        t = s.scalar(select(TrackedTag).where(TrackedTag.immich_tag_id == tid))
        assert t is not None and t.enabled
        assert s.get(DiscoveredTag, tid).status == "tracked"
    assert tracked.stat("Cats").positives == 12  # scored in the same run
    # Already-discovered tags over the bar are tracked too; "Animals" has no
    # photos of its own (counts are direct), so it stays new.
    with tracked.app.sessions() as s:
        assert s.scalar(select(TrackedTag).where(TrackedTag.name == "Animals/Cat")) is not None
        assert s.get(DiscoveredTag, tracked.w.tags["Animals"]).status == "new"


def test_deleted_tag_goes_missing_and_keeps_decisions(tracked):
    sg = tracked.app.suggestions("Dog")[0]
    with tracked.app.sessions.begin() as s:
        s.add(Decision(tracked_tag_id=sg.tracked_tag_id, asset_id=sg.asset_id, label="negative", source="review"))
    tid = tracked.w.tags["Dog"]
    tracked.su.execute('DELETE FROM tag_asset WHERE "tagsId" IN (SELECT id FROM tag WHERE id = %s OR "parentId" = %s)',
                       (tid, tid))
    tracked.su.execute('DELETE FROM tag_closure WHERE id_ancestor = %s OR id_descendant IN '
                       '(SELECT id FROM tag WHERE id = %s OR "parentId" = %s)', (tid, tid, tid))
    tracked.su.execute('DELETE FROM tag WHERE "parentId" = %s', (tid,))
    tracked.su.execute("DELETE FROM tag WHERE id = %s", (tid,))
    tracked.run()
    with tracked.app.sessions() as s:
        t = s.scalar(select(TrackedTag).where(TrackedTag.immich_tag_id == tid))
        assert t.status == "missing_in_immich" and not t.enabled
        assert s.scalar(select(Decision).where(Decision.tracked_tag_id == t.id)) is not None
    assert tracked.stat("Dog").run_id == 1  # not scored again


def test_renamed_tag_updates_name(tracked):
    tracked.su.execute("UPDATE tag SET value = 'Dogs' WHERE id = %s", (tracked.w.tags["Dog"],))
    tracked.run()
    with tracked.app.sessions() as s:
        assert s.scalar(select(TrackedTag.name).where(TrackedTag.immich_tag_id == tracked.w.tags["Dog"])) == "Dogs"


def test_tagged_in_immich_counts_as_accepted(tracked):
    own = next(s for s in tracked.app.suggestions("Dog") if s.writable)
    other = next(s for s in tracked.app.suggestions("Dog") if not s.writable)
    tracked.su.execute('INSERT INTO tag_asset ("assetsId", "tagsId") VALUES (%s, %s), (%s, %s)',
                       (own.asset_id, tracked.w.tags["Dog"], other.asset_id, tracked.w.tags["Dog"]))
    tracked.run()
    assert tracked.suggestion("Dog", own.asset_id).status == "accepted"
    # Own photos only (spec §6 step 6); Bob's stays pending.
    assert tracked.suggestion("Dog", other.asset_id).status == "pending"
    with tracked.app.sessions() as s:
        d = s.scalar(select(Decision).where(Decision.asset_id == own.asset_id))
    assert d.label == "positive" and d.source == "immich_tag"


# ---- expiry and model changes ----------------------------------------------------------

def test_trashed_or_hidden_suggestion_expires(tracked):
    sugg = tracked.app.suggestions("Dog")
    trash, hide, keep = sugg[0].asset_id, sugg[1].asset_id, sugg[2].asset_id
    tracked.su.execute('UPDATE asset SET "deletedAt" = now() WHERE id = %s', (trash,))
    tracked.su.execute("UPDATE asset SET visibility = 'hidden' WHERE id = %s", (hide,))
    tracked.run()
    assert tracked.suggestion("Dog", trash).status == "expired"
    assert tracked.suggestion("Dog", hide).status == "expired"
    assert tracked.suggestion("Dog", keep).status == "pending"


def _new_model(live, dim=None):
    """Replace every embedding, as re-running smart search with a new CLIP model would."""
    rng = np.random.default_rng(99)
    rot = None
    if dim is None:
        rot, _ = np.linalg.qr(rng.normal(size=(live.w.lib.dim, live.w.lib.dim)))
    rows = live.su.execute('SELECT "assetId", embedding FROM smart_search').fetchall()
    if dim is not None:
        live.su.execute("DROP TABLE smart_search")
        live.su.execute(f'CREATE TABLE smart_search ("assetId" uuid PRIMARY KEY, embedding vector({dim}) NOT NULL)')
        proj = rng.normal(size=(live.w.lib.dim, dim))
    else:
        live.su.execute("DELETE FROM smart_search")
    with live.su.cursor() as c:
        c.executemany('INSERT INTO smart_search ("assetId", embedding) VALUES (%s, %s)',
                      [(a, (e.to_numpy() @ (rot if rot is not None else proj)).astype(np.float32)) for a, e in rows])


@pytest.mark.parametrize("dim", [None, 256], ids=["same-dim", "new-dim"])
def test_model_change_forces_full_run(tracked, dim):
    old = [s.asset_id for s in tracked.app.suggestions("Dog")]
    _new_model(tracked, dim)
    r = tracked.run()
    assert r.clip_dim == (dim or 512)
    with tracked.app.sessions() as s:
        assert state.get_setting(s, "banner_model_changed_at")
        rows = {sg.asset_id: sg for sg in s.scalars(select(Suggestion))}
    # Old suggestions were expired; those the new model likes again are back
    # as pending from this run, the rest stay expired.
    assert all(rows[a].status == "expired" or rows[a].run_id == r.id for a in old)
    assert all(sg.run_id == r.id for sg in rows.values() if sg.status == "pending")
    if dim is None:  # a rotation keeps cosines, so most of the same photos come back
        # (not all: the soft-negative sample is seeded by run id, so the threshold moves a bit)
        assert sum(rows[a].status == "pending" for a in old) >= 0.5 * len(old)
    st = tracked.stat("Dog")
    assert st.run_id == r.id and st.scored == n_eligible(tracked) - st.positives
    assert st.suggested > 0
    # The run after that is incremental again.
    tracked.run()
    assert tracked.stat("Dog").scored == 0


def test_deleted_fingerprint_asset_is_not_a_model_change(tracked):
    with tracked.app.sessions() as s:
        ids = state.get_setting(s, "fingerprint_asset_ids")
    tracked.su.execute('DELETE FROM smart_search WHERE "assetId" = %s', (ids[0],))
    tracked.su.execute('DELETE FROM asset_file WHERE "assetId" = %s', (ids[0],))
    tracked.su.execute('DELETE FROM tag_asset WHERE "assetsId" = %s', (ids[0],))
    tracked.su.execute("DELETE FROM asset WHERE id = %s", (ids[0],))
    tracked.run()
    with tracked.app.sessions() as s:
        assert not state.get_setting(s, "banner_model_changed_at")
        new_ids = state.get_setting(s, "fingerprint_asset_ids")
    assert ids[0] not in new_ids and len(new_ids) == 5


def test_regenerating_embeddings_skips_scoring(tracked):
    tracked.app.mock.smart_search_active = True
    tracked.new_asset(tracked.w.a, tracked.dog_like())
    _new_model(tracked)  # half-done regeneration must not look like a model change yet
    r = tracked.run(ok=("partial",))
    assert "regenerated" in r.error_text
    assert tracked.stat("Dog").run_id == 1
    with tracked.app.sessions() as s:
        assert not state.get_setting(s, "banner_model_changed_at")
        assert state.get_setting(s, "embeddings_regenerating")
    tracked.app.mock.smart_search_active = False
    tracked.run()
    with tracked.app.sessions() as s:
        assert not state.get_setting(s, "embeddings_regenerating")
        assert state.get_setting(s, "banner_model_changed_at")


# ---- scheduler and settings -------------------------------------------------------------

def test_describe_cron():
    assert scheduler.describe("0 3 * * *") == "Every day at 3 AM"
    assert scheduler.describe("30 22 * * 1-5") == "Weekdays at 10:30 PM"
    assert scheduler.describe("0 0 * * 0") == "Every Sunday at 12 AM"
    assert scheduler.describe("15 */6 * * *") == "Every 6 hours, at minute 15"
    assert scheduler.describe("0 3 1 * *") == "Custom schedule"
    with pytest.raises(ValueError):
        scheduler.trigger("0 25 * * *")
    with pytest.raises(ValueError):
        scheduler.trigger("every day")
    t = scheduler.next_times("0 3 * * *")
    assert len(t) == 3 and len({x.date() for x in t}) == 3 and all(x.hour == 3 for x in t)


@pytest.fixture
def client(pg, live, tmp_path):
    def make(**env):
        cfg = config.load({**pg.env(live.name), "IMMICH_API_KEY": "test-key", "IMMICH_URL": "http://immich",
                           "DATA_DIR": str(tmp_path / f"d{next(_n)}"), "AUTH_DISABLED": "true", **env})
        mock = MockImmich(owner_id=live.w.a)
        dog = live.w.tags["Dog"]
        mock.tags[dog] = {"id": dog, "name": "Dog", "value": "Dog", "parentId": None}
        ctx = build(cfg, mock.client())
        ctx.api.backoff_base = 0
        c = TestClient(create_app(cfg, ctx, web_dir=None))
        c.ctx, c.mock = ctx, mock
        return c
    return make


def test_schedule_setting_reschedules(client, live):
    with client(DRY_RUN="true") as c:
        tid = c.post("/api/tags", json={"immich_tag_id": live.w.tags["Dog"]}).json()["id"]
        st = c.get("/api/status").json()
        assert st["next_run"] is None and st["nightly_tags"] == 0  # nothing runs on its own by default
        assert c.patch(f"/api/tags/{tid}", json={"scheduled": True}).json()["scheduled"] is True
        st = c.get("/api/status").json()
        assert st["next_run"].endswith(":00") and st["nightly_tags"] == 1  # 03:00 by default
        assert c.put("/api/settings", json={"schedule_cron": "0 25 * * *"}).status_code == 422
        r = c.put("/api/settings", json={"schedule_cron": "30 4 * * 1-5"})
        assert r.status_code == 200 and r.json()["schedule_cron"] == "30 4 * * 1-5"
        nxt = datetime.fromisoformat(c.get("/api/status").json()["next_run"])
        assert (nxt.hour, nxt.minute) == (4, 30) and nxt.isoweekday() <= 5
        p = c.get("/api/settings/cron-preview", params={"expr": "30 4 * * 1-5"}).json()
        assert p["valid"] and p["description"] == "Weekdays at 4:30 AM" and len(p["next"]) == 3
        assert not c.get("/api/settings/cron-preview", params={"expr": "nope"}).json()["valid"]


@pytest.mark.parametrize("dow,days", [
    ("1-5", {1, 2, 3, 4, 5}), ("0,6", {6, 7}), ("0", {7}), ("7", {7}), ("5-7", {5, 6, 7}), ("*/2", {2, 4, 6, 7}),
    ("mon-fri", {1, 2, 3, 4, 5}), ("*", {1, 2, 3, 4, 5, 6, 7})])
def test_cron_weekdays_count_from_sunday(dow, days):
    # Independent of today's weekday: look at two weeks of fire times.
    assert {t.isoweekday() for t in scheduler.next_times(f"0 3 * * {dow}", 14)} == days


def test_scheduled_fire_runs_nightly_tags_only(client, live):
    with client(DRY_RUN="true") as c:
        dog = c.post("/api/tags", json={"immich_tag_id": live.w.tags["Dog"]}).json()["id"]
        c.post("/api/tags", json={"immich_tag_id": live.w.tags["Animals/Cat"]})
        assert c.ctx.scheduler.fire() is None  # no nightly tags: no run at all
        assert c.get("/api/runs").json()["items"] == []
        c.patch(f"/api/tags/{dog}", json={"scheduled": True})
        rid = c.ctx.scheduler.fire()
        r = c.get(f"/api/runs/{rid}").json()
        assert r["trigger"] == "schedule" and r["tag_names"] == ["Dog"]
        assert [t["name"] for t in r["tags"]] == ["Dog"]
        c.ctx.runner.lock.acquire()
        try:
            assert c.ctx.scheduler.fire() is None  # busy: skipped, not queued
        finally:
            c.ctx.runner.lock.release()
        c.ctx.runner.lock.acquire()
        try:
            assert c.ctx.scheduler.fire() is None
        finally:
            c.ctx.runner.lock.release()


def test_other_settings(client):
    with client(DRY_RUN="true") as c:
        r = c.put("/api/settings", json={"auto_track_min_photos": 20, "show_suggested_in_immich": True})
        assert r.json()["auto_track_min_photos"] == 20 and r.json()["show_suggested_in_immich"] is True
        assert c.put("/api/settings", json={"auto_track_min_photos": None}).json()["auto_track_min_photos"] is None
        assert c.put("/api/settings", json={"auto_track_min_photos": 0}).status_code == 422
        assert c.put("/api/settings", json={"dry_run": None}).status_code == 422


def test_dry_run_forced_cannot_be_turned_off(client):
    with client(DRY_RUN="true") as c:
        r = c.put("/api/settings", json={"dry_run": False, "queued_writes": "discard"})
        assert r.status_code == 409 and "DRY_RUN" in r.json()["detail"]
        assert c.get("/api/settings").json()["dry_run"] is True


def _queue_two_accepts(c, live):
    c.post("/api/tags", json={"immich_tag_id": live.w.tags["Dog"]})
    c.ctx.runner.run_now()
    tag = c.get("/api/tags").json()[0]["id"]
    items = c.get(f"/api/tags/{tag}/suggestions").json()["items"]
    mine = [i for i in items if i["writable"]][:2]
    c.post("/api/suggestions/decide", json={"ids": [i["id"] for i in mine], "decision": "accept"})
    return {i["asset_id"] for i in mine}


@pytest.mark.parametrize("choice", ["apply", "discard"])
def test_turning_dry_run_off_requires_a_choice(client, live, choice):
    # Mock Immich only (spec §10): DRY_RUN env not forcing, the setting starts on.
    with client(DRY_RUN="false") as c:
        assets = _queue_two_accepts(c, live)
        assert c.mock.writes == []
        r = c.put("/api/settings", json={"dry_run": False})
        assert r.status_code == 409 and "2 queued" in r.json()["detail"]
        assert c.get("/api/settings").json()["dry_run"] is True  # nothing changed
        r = c.put("/api/settings", json={"dry_run": False, "queued_writes": choice})
        assert r.status_code == 200 and r.json()["dry_run"] is False
        if choice == "apply":
            assert r.json()["applied"] == {"applied": 2, "failed": 0}
            [(method, path, ids)] = c.mock.writes
            assert (method, path, set(ids)) == ("PUT", f"/api/tags/{live.w.tags['Dog']}/assets", assets)
        else:
            assert r.json()["discarded"] == 2 and c.mock.writes == []
        with c.ctx.sessions() as s:
            assert not list(s.scalars(select(PendingWrite).where(PendingWrite.status == "queued")))


# ---- chosen-tag runs -------------------------------------------------------------------------

def test_one_tag_run_scores_only_that_tag(tracked):
    tracked.app.track(("Animals/Cat", tracked.w.tags["Animals/Cat"]))
    with tracked.app.sessions() as s:
        cat = s.scalar(select(TrackedTag.id).where(TrackedTag.name == "Animals/Cat"))
    new = tracked.new_asset(tracked.w.a, tracked.dog_like())
    rid = tracked.app.runner.run_now(tag_ids=[cat])
    assert tracked.stat("Animals/Cat").run_id == rid
    assert tracked.stat("Dog").run_id == 1  # Dog untouched...
    tracked.run()  # ...and the next all-tags run still picks up the new photo for Dog
    assert tracked.stat("Dog").scored == 1 and tracked.suggestion("Dog", new) is not None


def test_one_tag_full_rescan_resets_only_that_tag(tracked):
    tracked.app.track(("Animals/Cat", tracked.w.tags["Animals/Cat"]))
    tracked.run()
    with tracked.app.sessions() as s:
        cat = s.scalar(select(TrackedTag).where(TrackedTag.name == "Animals/Cat"))
    tracked.app.runner.run_now(full=True, tag_ids=[cat.id])
    assert tracked.stat("Animals/Cat").scored > 500
    with tracked.app.sessions() as s:
        assert s.scalar(select(TrackedTag).where(TrackedTag.name == "Dog")).last_scored_seen_at is not None


def test_run_api_with_chosen_tags(client, live):
    with client(DRY_RUN="true") as c:
        dog = c.post("/api/tags", json={"immich_tag_id": live.w.tags["Dog"]}).json()["id"]
        cat = c.post("/api/tags", json={"immich_tag_id": live.w.tags["Animals/Cat"]}).json()["id"]
        c.post("/api/tags", json={"immich_tag_id": live.w.tags["Animals"]})
        assert c.post("/api/runs", json={"tag_ids": [dog, 999]}).status_code == 404
        assert c.post("/api/runs", json={"tag_ids": []}).status_code == 422
        c.patch(f"/api/tags/{cat}", json={"enabled": False})
        assert c.post("/api/runs", json={"tag_ids": [dog, cat]}).status_code == 409
        c.patch(f"/api/tags/{cat}", json={"enabled": True})
        rid = c.post("/api/runs", json={"tag_ids": [cat, dog]}).json()["id"]
        c.ctx.runner.lock.acquire()  # wait for the background run
        c.ctx.runner.lock.release()
        r = c.get(f"/api/runs/{rid}").json()
        assert r["tag_ids"] == sorted([dog, cat]) and r["status"] == "success"
        assert sorted(t["name"] for t in r["tags"]) == ["Animals/Cat", "Dog"]  # not Animals
        assert sorted(c.get("/api/runs").json()["items"][0]["tag_names"]) == ["Animals/Cat", "Dog"]
        all_id = c.post("/api/runs", json={}).json()["id"]
        c.ctx.runner.lock.acquire()
        c.ctx.runner.lock.release()
        assert c.get(f"/api/runs/{all_id}").json()["tag_names"] is None  # all enabled tags


# ---- re-checking old photos ------------------------------------------------------------

def _dog(live):
    with live.app.sessions() as s:
        return s.scalar(select(TrackedTag).where(TrackedTag.name == "Dog"))


def test_growth_rechecks_old_photos(tracked):
    st = tracked.stat("Dog")
    assert st.full_pass and _dog(tracked).positives_at_full == st.positives
    tracked.run()
    assert not tracked.stat("Dog").full_pass  # nothing new: incremental
    # Tag a few more in Immich: under 25% growth, still incremental.
    own = [s.asset_id for s in tracked.app.suggestions("Dog") if s.writable]
    base = st.positives
    few = own[: max(1, base // 10)]
    tracked.su.execute('INSERT INTO tag_asset ("assetsId", "tagsId") SELECT unnest(%s::uuid[]), %s',
                       (few, tracked.w.tags["Dog"]))
    tracked.run()
    assert not tracked.stat("Dog").full_pass
    # Past 25%: the next run re-checks every photo, then goes back to incremental.
    more = own[len(few): len(few) + base // 4 + 1]
    assert len(few) + len(more) >= base * 0.25
    tracked.su.execute('INSERT INTO tag_asset ("assetsId", "tagsId") SELECT unnest(%s::uuid[]), %s',
                       (more, tracked.w.tags["Dog"]))
    tracked.run()
    st = tracked.stat("Dog")
    assert st.full_pass and st.scored > 500
    assert _dog(tracked).positives_at_full == st.positives
    tracked.run()
    assert not tracked.stat("Dog").full_pass


def test_cap_keeps_the_rest_for_next_run(live):
    live.app.track(("Dog", live.w.tags["Dog"]), max_suggestions_per_run=5)
    live.run()
    st = live.stat("Dog")
    assert st.suggested == 5 and st.capped
    assert _dog(live).last_scored_seen_at is None  # not moved past the dropped matches
    live.run()
    st = live.stat("Dog")
    assert st.suggested == 5 and st.capped
    assert len(live.app.suggestions("Dog")) == 10  # five new ones, not the same five
    with live.app.sessions() as s:
        _dog_row = s.scalar(select(TrackedTag).where(TrackedTag.name == "Dog"))
        _dog_row.max_suggestions_per_run = 10_000
        s.commit()
    live.run()
    st = live.stat("Dog")
    assert not st.capped and st.suggested > 0
    assert _dog(live).last_scored_seen_at is not None
    live.run()
    assert live.stat("Dog").scored == 0


# ---- excluded tags -----------------------------------------------------------------------

def _wait(c):
    c.ctx.runner.lock.acquire()  # wait for the background run
    c.ctx.runner.lock.release()


def test_excluded_tag_photos_are_never_suggested(client, live):
    with client(DRY_RUN="true") as c:
        dog = c.post("/api/tags", json={"immich_tag_id": live.w.tags["Dog"]}).json()["id"]
        c.post("/api/runs", json={}); _wait(c)
        with c.ctx.sessions() as s:
            hide = [sg.asset_id for sg in s.scalars(select(Suggestion).where(
                Suggestion.tracked_tag_id == dog, Suggestion.status == "pending", Suggestion.writable)
                .order_by(Suggestion.id).limit(3))]
        assert len(hide) == 3

        # "Private" on two photos, its child "Private/Kids" on a third.
        priv, kids = str(uuid.uuid4()), str(uuid.uuid4())
        live.su.execute('INSERT INTO tag (id, "userId", value) VALUES (%s, %s, %s)', (priv, live.w.a, "Private"))
        live.su.execute('INSERT INTO tag (id, "userId", value, "parentId") VALUES (%s, %s, %s, %s)',
                        (kids, live.w.a, "Private/Kids", priv))
        live.su.execute("INSERT INTO tag_closure VALUES (%s, %s), (%s, %s), (%s, %s)",
                        (priv, priv, kids, kids, priv, kids))
        live.su.execute('INSERT INTO tag_asset ("assetsId", "tagsId") VALUES (%s, %s), (%s, %s), (%s, %s)',
                        (hide[0], priv, hide[1], priv, hide[2], kids))

        assert c.put("/api/settings", json={"exclude_tag_ids": [str(uuid.uuid4())]}).status_code == 422
        assert c.put("/api/settings", json={"exclude_tag_ids": [live.w.tags["Dog/suggested"]]}).status_code == 422
        assert c.put("/api/settings", json={"exclude_tag_ids": None}).status_code == 422
        r = c.put("/api/settings", json={"exclude_tag_ids": [priv]}).json()
        assert r["expired"] == 3  # pending ones go right away, not at the next run
        assert r["exclude_tags"] == [{"id": priv, "name": "Private"}]

        def status(a):
            with c.ctx.sessions() as s:
                return s.scalar(select(Suggestion.status).where(
                    Suggestion.tracked_tag_id == dog, Suggestion.asset_id == a))

        assert {status(a) for a in hide} == {"expired"}
        c.post("/api/runs", json={"full": True}); _wait(c)
        assert {status(a) for a in hide} == {"expired"}  # a full rescan doesn't bring them back

        # Removing the exclusion re-checks old photos on the next (normal) run.
        assert c.put("/api/settings", json={"exclude_tag_ids": []}).json()["exclude_tags"] == []
        c.post("/api/runs", json={}); _wait(c)
        assert {status(a) for a in hide} == {"pending"}

        # Locked photos: the same, both ways.
        live.su.execute("UPDATE asset SET visibility = 'locked' WHERE id = %s", (hide[0],))
        assert c.put("/api/settings", json={"skip_locked": True}).json()["expired"] >= 1
        c.post("/api/runs", json={"full": True}); _wait(c)
        locked = {r[0] for r in live.su.execute("SELECT id::text FROM asset WHERE visibility = 'locked'")}
        assert all((status(h) == "expired") == (h in locked) for h in hide)
        c.put("/api/settings", json={"skip_locked": False})
        c.post("/api/runs", json={}); _wait(c)
        assert status(hide[0]) == "pending"

        # A tag renamed in Immich keeps its place in the list, with the new name.
        c.put("/api/settings", json={"exclude_tag_ids": [priv]})
        live.su.execute("UPDATE tag SET value = 'Secret' WHERE id = %s", (priv,))
        c.post("/api/runs", json={}); _wait(c)
        assert c.get("/api/settings").json()["exclude_tags"] == [{"id": priv, "name": "Secret"}]


# ---- videos ---------------------------------------------------------------------------

def test_videos_are_never_examples_but_are_suggested(tracked, monkeypatch):
    lv = tracked
    before = lv.stat("Dog").positives
    dogs = sorted(lv.w.groups["dog_tagged"])
    make = lambda ids: lv.su.execute("UPDATE asset SET type = 'VIDEO' WHERE id = ANY(%s::uuid[])", (list(ids),))  # noqa: E731
    make(dogs[:2])
    bystander = sorted(lv.w.groups["a_unrel"])[:40]  # untagged: not counter-examples either
    make(bystander)
    with lv.app.sessions.begin() as s:  # as left by a version that learned from videos
        state.set_setting(s, "without_videos", [])
        rejected = next(x for x in s.scalars(select(Suggestion).where(Suggestion.status == "pending").order_by(Suggestion.id)))
        s.add(Decision(tracked_tag_id=rejected.tracked_tag_id, asset_id=rejected.asset_id, label="negative", source="review"))
        rejected.status = "rejected"
        make([rejected.asset_id])
    used: set[str] = set()
    real = type(lv.app.runner)._vectors
    monkeypatch.setattr(type(lv.app.runner), "_vectors", staticmethod(lambda db, ids, mat, row: (used.update(ids), real(db, ids, mat, row))[1]))
    lv.run()
    st = lv.stat("Dog")
    assert st.positives == before - 2 and st.full_pass and st.scored > 500
    assert used and not used & {*dogs[:2], *bystander, rejected.asset_id}
    # Once is enough, and a video that looks right is still suggested.
    a = lv.new_asset(lv.w.a, lv.dog_like())
    make([a])
    lv.run()
    st = lv.stat("Dog")
    assert not st.full_pass and st.scored == 1 and lv.suggestion("Dog", a) is not None
    make(dogs[2:])
    lv.run(full=True)
    assert "not counting" in lv.stat("Dog").error_text and "videos" in lv.stat("Dog").error_text


# ---- clearing the review list -----------------------------------------------------

def test_cleared_matches_stay_away_until_a_full_rescan(live):
    live.app.track(("Dog", live.w.tags["Dog"]))
    with live.app.sessions.begin() as s:
        s.scalar(select(TrackedTag)).max_suggestions_per_run = 5
    live.run()
    live.run()  # over its limit: each run adds the next few
    before = {p.asset_id for p in live.app.suggestions("Dog")}
    assert live.stat("Dog").capped and len(before) == 10

    with live.app.sessions.begin() as s:
        mark = s.scalar(select(TrackedTag)).last_scored_seen_at
        assert review.clear(s, live.app.runner.writer) == {"cleared": 10}
    with live.app.sessions.begin() as s:
        assert s.scalar(select(Decision.id)) is None
        assert review.undo(s, live.app.runner.writer)["undone"] == 10
        assert s.scalar(select(TrackedTag)).last_scored_seen_at == mark
        assert {p.status for p in s.scalars(select(Suggestion))} == {"pending"}

    with live.app.sessions.begin() as s:
        review.clear(s, live.app.runner.writer)
    live.run()
    assert live.stat("Dog").scored == 0
    new = live.new_asset(live.w.a, live.dog_like())
    live.run()
    with live.app.sessions() as s:
        assert [p.asset_id for p in s.scalars(select(Suggestion).where(Suggestion.status == "pending"))] == [new]
    live.run(full=True)
    with live.app.sessions() as s:
        assert before & {p.asset_id for p in s.scalars(select(Suggestion).where(Suggestion.status == "pending"))}
