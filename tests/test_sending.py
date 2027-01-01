"""What is on record, and who has to wait, while changes are sent to Immich."""

import threading
import time
from contextlib import contextmanager

import httpx
import psycopg
import pytest
from sqlalchemy import select

from tagger import review, state
from tagger.immich_api import ImmichAPI
from tagger.state import ActionLog, PendingWrite, Suggestion, TrackedTag
from tagger.writes import Writer
from tests.conftest import new_id


class Library:
    """Immich's database, as far as the writer looks at it."""

    can_settle = False

    def __init__(self, mock):
        self.mock, self.down = mock, False

    @contextmanager
    def __call__(self):
        if self.down:
            raise psycopg.OperationalError("server closed the connection")
        yield self

    def settle_state(self, assets):
        return {}

    def links_among(self, tags, assets):
        return {(t, a) for t in tags for a in assets if a in self.mock.tag_assets.get(t, ())}


@pytest.fixture
def im(tmp_path, cfg, mock, owners):
    """Live, on a database file: two tags with a suggestion each, for the same photo."""
    class Im:
        sessions = state.session_factory(state.make_engine(tmp_path / "tagger.db"))
        library = Library(mock)
        asset = new_id()
        tags = [mock.add_tag("Cat"), mock.add_tag("Dog")]
        during = staticmethod(lambda req: None)  # called while Immich is busy with a change
    im = Im()
    im.mock = mock

    def serve(req):
        if req.method in ("PUT", "DELETE"):
            im.during(req)
        return mock.serve(req)
    api = ImmichAPI(cfg.immich_url, "test-key", client=httpx.Client(transport=httpx.MockTransport(serve)),
                    writes_per_second=1000, backoff_base=0)
    im.writer = Writer(cfg, api, owners, im.library)
    owners.map[im.asset] = mock.owner_id
    with im.sessions.begin() as s:
        state.set_setting(s, "tag_owner_id", mock.owner_id)
        state.set_setting(s, "dry_run", False)
        for t in im.tags:
            row = TrackedTag(immich_tag_id=t, name=t)
            s.add(row)
            s.flush()
            s.add(Suggestion(tracked_tag_id=row.id, asset_id=im.asset, owner_id=mock.owner_id, writable=True, score=0.9))
    return im


def accept(im):
    with im.sessions.begin() as s:
        return review.decide(s, im.writer, list(s.scalars(select(Suggestion.id))), "accept")


def statuses(im) -> list[str]:
    with im.sessions() as s:
        return [w.status for w in s.scalars(select(PendingWrite).order_by(PendingWrite.id))]


def test_everything_is_on_record_before_immich_hears_of_it(im):
    seen = []

    def during(_):
        with im.sessions() as s:
            a = s.scalar(select(ActionLog))
            seen.append((statuses(im), len(a.writes_performed), {x.status for x in s.scalars(select(Suggestion))}))
    im.during = during
    accept(im)
    assert seen == [(["sending", "sending"], 2, {"accepted"}), (["applied", "sending"], 2, {"accepted"})]
    assert statuses(im) == ["applied", "applied"]


def test_others_can_save_while_immich_is_slow(im):
    took = []

    def during(_):
        t0 = time.monotonic()
        with im.sessions.begin() as s:  # "database is locked" if the sender held on to it
            state.set_setting(s, "similar", len(took))
        took.append(time.monotonic() - t0)
    im.during = during
    accept(im)
    assert len(took) == 2 and max(took) < 1


def test_undo_waits_for_a_send_and_then_takes_it_back(im):
    busy, out = threading.Event(), {}

    def undo():
        busy.wait(5)
        with im.sessions.begin() as s:
            out.update(review.undo(s, im.writer))

    def during(req):
        if req.method == "PUT":
            busy.set()
            time.sleep(0.2)
    im.during = during
    th = threading.Thread(target=undo)
    th.start()
    accept(im)
    th.join(5)
    assert out["writes_reverted"] == 2 and not any(im.mock.tag_assets.values())


def test_immichs_database_goes_away_halfway(im):
    im.library.can_settle = True
    real = im.writer._baseline
    calls = []

    def baseline(assets):
        calls.append(assets)
        if len(calls) == 2:
            raise psycopg.OperationalError("server closed the connection")
        return real(assets)
    im.writer._baseline = baseline
    im.writer._send_together = lambda s, rows: rows  # one by one, to fail between them
    r = accept(im)
    assert r["applied"] == 1 and "couldn't be reached" in r["failed"][0]["error"]
    assert statuses(im) == ["applied", "failed"]
    with im.sessions.begin() as s:
        assert review.undo(s, im.writer)["writes_reverted"] == 1
    assert not any(im.mock.tag_assets.values())


class Killed(BaseException):
    pass


def test_killed_while_sending(im):
    """Immich got the first change, the app died before it heard back."""
    def during(_):
        im.mock.tag_assets[im.tags[0]] = {im.asset}
        raise Killed
    im.during = during
    with pytest.raises(Killed):
        accept(im)
    assert statuses(im) == ["sending", "sending"]
    with im.sessions.begin() as s, pytest.raises(review.UndoUnavailable, match="interrupted"):
        review.undo(s, im.writer)
    im.during = lambda _: None
    with im.sessions() as s:
        im.writer.recover(s)
    assert statuses(im) == ["applied", "failed"]
    with im.sessions.begin() as s:
        review.undo(s, im.writer)
    assert not any(im.mock.tag_assets.values())


def test_recover_leaves_alone_what_is_being_sent(im):
    def during(_):
        def other():
            with im.sessions() as s:
                im.writer.recover(s)
        th = threading.Thread(target=other)
        th.start()
        th.join(0.1)  # it waits for the send, and then finds nothing to do
        others.append(th)
    others = []
    im.during = during
    accept(im)
    for th in others:
        th.join(5)
    assert statuses(im) == ["applied", "applied"] and len(others) == 2
