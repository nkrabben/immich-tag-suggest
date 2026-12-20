"""Phase 1 acceptance (spec §10) against a real Postgres with an
Immich-shaped schema and a mocked Immich API. DRY_RUN is forced on."""

from __future__ import annotations

import numpy as np
import psycopg
import pytest
from sqlalchemy import select

from tagger import config, state
from tagger.immich_api import ImmichAPI
from tagger.immich_db import Provider
from tagger.runner import Runner, RunInProgress
from tagger.state import DiscoveredTag, EmbeddedAsset, PendingWrite, Run, RunTagStat, Suggestion, TrackedTag
from tagger.writes import Writer
from tests.mock_immich import MockImmich
from tests.pg import Library
from tests.world import build_world

class App:
    """The pieces the real app wires together, pointed at a test database."""

    def __init__(self, pg, dbname: str, owner_id: str, tmp_path):
        self.cfg = config.load({**pg.env(dbname), "IMMICH_API_KEY": "test-key", "DATA_DIR": str(tmp_path),
                                "DRY_RUN": "true", "IMMICH_URL": "http://immich"})
        self.mock = MockImmich(owner_id=owner_id)
        self.api = ImmichAPI(self.cfg.immich_url, self.cfg.immich_api_key, client=self.mock.client(),
                             writes_per_second=1000, backoff_base=0)
        self.provider = Provider(self.cfg.db_conninfo)
        self.sessions = state.session_factory(state.make_engine(":memory:"))
        self.writer = Writer(self.cfg, self.api, self._owners)
        self.runner = Runner(self.sessions, self.provider, self.api, self.writer)

    def _owners(self, ids):
        with self.provider.db() as db:
            return db.owners(ids)

    def track(self, *tags: tuple[str, str], **kw) -> None:
        with self.sessions.begin() as s:
            for name, tid in tags:
                s.add(TrackedTag(immich_tag_id=tid, name=name, **kw))

    def run(self, full: bool = False) -> Run:
        rid = self.runner.run_now(full=full)
        with self.sessions() as s:
            return s.get(Run, rid)

    def suggestions(self, tag_name: str) -> list[Suggestion]:
        with self.sessions() as s:
            tag = s.scalar(select(TrackedTag).where(TrackedTag.name == tag_name))
            return list(s.scalars(select(Suggestion).where(Suggestion.tracked_tag_id == tag.id)
                                  .order_by(Suggestion.score.desc())))

    def stat(self, tag_name: str) -> RunTagStat:
        with self.sessions() as s:
            tag = s.scalar(select(TrackedTag).where(TrackedTag.name == tag_name))
            return s.scalars(select(RunTagStat).where(RunTagStat.tracked_tag_id == tag.id)
                             .order_by(RunTagStat.id.desc())).first()


@pytest.fixture
def app(pg, world, tmp_path):
    a = App(pg, "world", world.a, tmp_path)
    yield a
    a.provider.close()


@pytest.fixture
def dog_run(app, world):
    app.track(("Dog", world.tags["Dog"]))
    app.track(("Animals", world.tags["Animals"]), include_descendants=True)
    run = app.run()
    assert run.status == "success", run.error_text
    return run


# ---- Phase 1 acceptance ---------------------------------------------------------

def test_recall_at_200_on_holdout(app, world, dog_run):
    top = [s.asset_id for s in app.suggestions("Dog")[:200]]
    held = world.groups["dog_heldout"]
    recall = len(set(held) & set(top)) / len(held)
    assert len(held) >= 15
    assert recall >= 0.7, f"recall@200 {recall:.2f}"


def test_run_records_dimension_and_version(app, dog_run):
    assert dog_run.clip_dim == 512
    assert dog_run.immich_version == "2.3.1"
    assert dog_run.model_fingerprint


def test_positives_are_owner_eligible_tags_only(app, world, dog_run):
    g = world.groups
    with app.provider.db() as db:
        pos = db.tag_asset_ids(world.a, world.tags["Dog"], include_descendants=True)
    # Not the hidden/trashed tagged ones, not the /suggested child's photos.
    assert pos == set(g["dog_tagged"])
    assert app.stat("Dog").positives == len(g["dog_tagged"])
    # Bob's tags are never read, even ones with the same name.
    with app.provider.db() as db:
        assert db.tag_asset_ids(world.a, world.tags["B:Dog"], include_descendants=True) == set()


def test_discovery_sees_only_owner_tags_without_suggested(app, world, dog_run):
    with app.sessions() as s:
        found = {d.immich_tag_id: d.name for d in s.scalars(select(DiscoveredTag))}
    assert set(found.values()) == {"Animals/Cat"}  # Dog and Animals are tracked
    assert world.tags["B:Dog"] not in found and world.tags["B:Birds"] not in found
    assert world.tags["Dog/suggested"] not in found


def test_archived_and_locked_are_suggested(app, world, dog_run):
    # The auto threshold targets ~80% recall, so not every true match clears
    # it: require all scored and most suggested.
    got = {s.asset_id for s in app.suggestions("Dog")}
    with app.sessions() as s:
        embedded = set(s.scalars(select(EmbeddedAsset.asset_id)))
    for grp in ("a_dog_archive", "a_dog_locked"):
        ids = set(world.groups[grp])
        assert ids <= embedded, grp
        assert len(ids & got) >= len(ids) / 2, grp


def test_other_users_photos_are_suggested_read_only(app, world, dog_run):
    sugg = {s.asset_id: s for s in app.suggestions("Dog")}
    bob = [sugg[a] for a in world.groups["b_dog_timeline"] if a in sugg]
    assert len(bob) >= 0.7 * len(world.groups["b_dog_timeline"])
    assert all(s.owner_id == world.b and not s.writable for s in bob)
    own = [s for s in sugg.values() if s.owner_id == world.a]
    assert own and all(s.writable for s in own)


def test_hidden_trashed_and_deleted_users_never_appear(app, world, dog_run):
    g = world.groups
    never = set(g["a_dog_hidden"] + g["a_dog_trashed"] + g["b_dog_hidden"] + g["b_dog_trashed"]
                + g["c_dog"] + g["no_embedding"])
    with app.sessions() as s:
        suggested = set(s.scalars(select(Suggestion.asset_id)))
        embedded = set(s.scalars(select(EmbeddedAsset.asset_id)))
    assert not never & suggested
    assert not never & embedded
    # Background noise: no hidden/trashed asset anywhere in the app's state.
    bad = {a.id for a in world.lib.assets.values()
           if a.trashed or a.visibility == "hidden" or world.lib.users[a.owner][1]}
    assert not bad & (suggested | embedded)


def test_suggested_child_never_counts(app, world, dog_run):
    with app.sessions() as s:
        tag = s.scalar(select(TrackedTag).where(TrackedTag.name == "Dog"))
    with app.provider.db() as db:
        pos = db.tag_asset_ids(world.a, world.tags["Dog"], include_descendants=True)
    assert not pos & set(world.groups["a_unrel"][:15])


def test_hierarchy_via_closure(app, world, dog_run):
    # "Animals" has no photos itself; its child "Animals/Cat" supplies them.
    assert app.stat("Animals").positives == 15


def test_parent_ignores_children_by_default(app, world):
    app.track(("Animals", world.tags["Animals"]))
    run = app.run()
    assert run.status == "success"
    assert "needs more examples" in app.stat("Animals").error_text


def test_zero_write_requests(app, world):
    # Even with the /suggested mirror on, dry run sends nothing.
    with app.sessions.begin() as s:
        state.set_setting(s, "show_suggested_in_immich", True)
    app.track(("Dog", world.tags["Dog"]))
    run = app.run()
    assert run.status == "success", run.error_text
    assert app.mock.writes == []
    with app.sessions() as s:
        queued = list(s.scalars(select(PendingWrite)))
    own = [x for x in app.suggestions("Dog") if x.writable]
    assert len(queued) == len(own) > 0
    assert all(q.status == "queued" and q.kind == "tag_add" for q in queued)
    assert {q.asset_id for q in queued} == {x.asset_id for x in own}


def test_connection_is_read_only(app):
    with app.provider.db() as db, pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        db.conn.execute('UPDATE asset SET "originalPath" = \'x\'')


def test_second_run_while_locked_is_refused(app):
    app.runner.lock.acquire()
    try:
        with pytest.raises(RunInProgress):
            app.runner.run_now()
    finally:
        app.runner.lock.release()


# ---- schema variants ------------------------------------------------------------

def test_schema_mismatch_fails_clearly(pg, tmp_path):
    lib = Library(16)
    u = lib.user("Alice")
    lib.asset(u, np.ones(16, dtype=np.float32))
    pg.create_db("broken")
    with pg.connect("broken") as c:
        lib.load(c)
        c.execute('ALTER TABLE tag DROP COLUMN "parentId"')
        c.execute("DROP TABLE smart_search")
    app = App(pg, "broken", u, tmp_path)
    try:
        run = app.run()
        assert run.status == "failed"
        assert "smart_search" in run.error_text and "parentId" in run.error_text
        assert "Traceback" not in run.error_text
        with app.sessions() as s:
            assert "smart_search" in state.get_setting(s, "schema_error")
    finally:
        app.provider.close()


def test_legacy_plural_schema_without_closure(pg, tmp_path):
    # 768-d to make sure nothing assumes 512.
    w = build_world(dim=768, n=2400, seed=2)
    pg.create_db("legacy")
    with pg.connect("legacy") as c:
        w.lib.load(c, legacy=True)
    app = App(pg, "legacy", w.a, tmp_path)
    try:
        app.track(("Dog", w.tags["Dog"]))
        app.track(("Animals", w.tags["Animals"]), include_descendants=True)
        run = app.run()
        assert run.status == "success", run.error_text
        assert run.clip_dim == 768
        g = w.groups
        # Legacy has no hidden-vs-trashed distinction beyond isVisible/deletedAt;
        # both still excluded, and parentId recursion finds Cat under Animals.
        assert app.stat("Dog").positives == len(g["dog_tagged"])
        assert app.stat("Animals").positives == 15
        got = {s.asset_id for s in app.suggestions("Dog")}
        assert not got & set(g["a_dog_hidden"] + g["a_dog_trashed"] + g["c_dog"])
        assert len(set(g["a_dog_archive"]) & got) >= len(g["a_dog_archive"]) / 2
    finally:
        app.provider.close()
