"""Write path against the mocked Immich API (spec Phase 4)."""

import time
from datetime import timedelta

import pytest
from sqlalchemy import select

from tagger import review, state
from tagger.state import PendingWrite, Suggestion, TrackedTag
from tagger.writes import SafetyError
from tests.conftest import new_id


@pytest.fixture
def world(sessions, mock, owners):
    """A tracked tag with a /suggested child, 3 own + 2 foreign pending suggestions."""
    other = new_id()
    tag_id = mock.add_tag("Animals/Dog")
    sug_id = mock.add_tag("Animals/Dog/suggested", parent_id=tag_id)
    own = [new_id() for _ in range(3)]
    foreign = [new_id() for _ in range(2)]
    for a in own:
        owners.map[a] = mock.owner_id
    for a in foreign:
        owners.map[a] = other
    mock.tag_assets[sug_id] = set(own)
    with sessions.begin() as s:
        state.set_setting(s, "tag_owner_id", mock.owner_id)
        t = TrackedTag(immich_tag_id=tag_id, suggested_tag_id=sug_id, name="Animals/Dog")
        s.add(t)
        s.flush()
        for a in own:
            s.add(Suggestion(tracked_tag_id=t.id, asset_id=a, owner_id=mock.owner_id, writable=True, score=0.9, mirrored=True))
        for a in foreign:
            s.add(Suggestion(tracked_tag_id=t.id, asset_id=a, owner_id=other, writable=False, score=0.8))
    return {"tag": tag_id, "sug": sug_id, "own": own, "foreign": foreign}


def _ids(s, assets):
    return list(s.scalars(select(Suggestion.id).where(Suggestion.asset_id.in_(assets))))


def set_dry(sessions, v):
    with sessions.begin() as s:
        state.set_setting(s, "dry_run", v)


def test_accept_own_adds_real_tag_and_removes_suggested(sessions, writer, mock, world):
    set_dry(sessions, False)
    with sessions.begin() as s:
        out = review.decide(s, writer, _ids(s, world["own"]), "accept")
    assert out["applied"] == 6 and not out["failed"]
    assert mock.tag_assets[world["tag"]] == set(world["own"])
    assert mock.tag_assets[world["sug"]] == set()


def test_reject_removes_suggested_only(sessions, writer, mock, world):
    set_dry(sessions, False)
    with sessions.begin() as s:
        review.decide(s, writer, _ids(s, world["own"][:1]), "reject")
    assert world["tag"] not in mock.tag_assets or not mock.tag_assets[world["tag"]]
    assert world["own"][0] not in mock.tag_assets[world["sug"]]
    assert [w[0] for w in mock.writes] == ["DELETE"]


def test_match_on_foreign_photo_sends_nothing(sessions, writer, mock, world):
    set_dry(sessions, False)
    with sessions.begin() as s:
        out = review.decide(s, writer, _ids(s, world["foreign"]), "accept")
        assert out["decided"] == 2
        assert s.scalar(select(PendingWrite.id)) is None
    assert mock.writes == []


def test_dry_run_queues_and_sends_nothing(sessions, writer, mock, world):
    with sessions.begin() as s:  # dry_run defaults to True
        out = review.decide(s, writer, _ids(s, world["own"]), "accept")
    assert out["queued"] == 6
    assert mock.writes == []


def test_apply_sends_exactly_queue_discard_sends_none(sessions, writer, mock, world):
    with sessions.begin() as s:
        review.decide(s, writer, _ids(s, world["own"][:2]), "accept")
        review.decide(s, writer, _ids(s, world["own"][2:]), "reject")
    set_dry(sessions, False)
    with sessions.begin() as s:
        res = writer.apply_queue(s)
    assert res == {"applied": 5, "failed": 0}
    # Consecutive same-kind writes may share one request; compare per asset, in order.
    sent = [(m, p, a) for m, p, ids in mock.writes for a in ids]
    tag_p, sug_p = f"/api/tags/{world['tag']}/assets", f"/api/tags/{world['sug']}/assets"
    assert sent == [("PUT", tag_p, a) for a in world["own"][:2]] + [("DELETE", sug_p, a) for a in world["own"]]


def test_discard_sends_none_keeps_decisions(sessions, writer, mock, world):
    with sessions.begin() as s:
        review.decide(s, writer, _ids(s, world["own"]), "accept")
    set_dry(sessions, False)
    with sessions.begin() as s:
        assert writer.discard_queue(s) == 6
        assert s.scalar(select(state.Decision.id)) is not None
    assert mock.writes == []


def test_apply_refused_while_dry_run(sessions, writer, world):
    with sessions.begin() as s, pytest.raises(SafetyError):
        writer.apply_queue(s)


def test_never_writes_to_foreign_asset(sessions, writer, mock, world):
    set_dry(sessions, False)
    with sessions.begin() as s, pytest.raises(SafetyError):
        writer.request(s, "tag_add", world["tag"], world["foreign"][:1])
    assert mock.writes == []


def test_never_removes_real_tag_outside_undo(sessions, writer, mock, world):
    set_dry(sessions, False)
    with sessions.begin() as s, pytest.raises(SafetyError):
        writer.request(s, "tag_remove", world["tag"], world["own"][:1])
    assert mock.writes == []


def test_undo_reverts_only_what_action_did(sessions, writer, mock, world):
    set_dry(sessions, False)
    pre_tagged = world["own"][0]
    mock.tag_assets[world["tag"]] = {pre_tagged}  # user tagged this one in Immich meanwhile
    with sessions.begin() as s:
        review.decide(s, writer, _ids(s, world["own"]), "accept")
    with sessions.begin() as s:
        out = review.undo(s, writer)
    assert out["undone"] == 3
    # The pre-existing real tag survives; the two we added are gone.
    assert mock.tag_assets[world["tag"]] == {pre_tagged}
    assert mock.tag_assets[world["sug"]] == set(world["own"])
    with sessions() as s:
        assert {sg.status for sg in s.scalars(select(Suggestion))} == {"pending"}
        assert s.scalar(select(state.Decision.id)) is None


def test_undo_in_dry_run_discards_queued(sessions, writer, mock, world):
    with sessions.begin() as s:
        review.decide(s, writer, _ids(s, world["own"]), "accept")
    with sessions.begin() as s:
        review.undo(s, writer)
        assert {w.status for w in s.scalars(select(PendingWrite))} == {"discarded"}
    assert mock.writes == []


def test_undo_window_and_only_once(sessions, writer, world):
    with sessions.begin() as s:
        review.decide(s, writer, _ids(s, world["own"][:1]), "reject")
    with sessions.begin() as s:
        review.undo(s, writer)
    with sessions.begin() as s, pytest.raises(review.UndoUnavailable):
        review.undo(s, writer)
    with sessions.begin() as s:
        review.decide(s, writer, _ids(s, world["own"][:1]), "reject")
        a = s.scalar(select(state.ActionLog).order_by(state.ActionLog.id.desc()))
        a.created_at -= timedelta(seconds=31)
    with sessions.begin() as s, pytest.raises(review.UndoUnavailable):
        review.undo(s, writer)


def test_locked_photo_write_fails_cleanly(sessions, writer, mock, world):
    set_dry(sessions, False)
    mock.locked_assets.add(world["own"][0])
    with sessions.begin() as s:
        out = review.decide(s, writer, _ids(s, world["own"][:1]), "accept")
    assert "Locked photo" in out["failed"][0]["error"]
    n_requests = len(mock.writes)
    with sessions() as s:  # decision kept, no retry loop
        assert s.scalar(select(state.Decision.label)) == "positive"
    assert n_requests == len(mock.writes)


def test_server_errors_retry_then_fail(sessions, writer, mock, world):
    set_dry(sessions, False)
    mock.fail_status = 503
    with sessions.begin() as s:
        out = review.decide(s, writer, _ids(s, world["own"][:1]), "accept")
    assert out["failed"]
    assert len([w for w in mock.writes if w[0] == "PUT"]) == 3  # RETRIES


def test_placeholder_suggested_tag_created_on_apply(sessions, writer, mock, world):
    with sessions.begin() as s:
        t = s.scalar(select(TrackedTag))
        t.suggested_tag_id = None
        writer.request(s, "tag_add", writer.suggested_tag_id(s, t), world["own"][:1])
    assert mock.writes == []
    set_dry(sessions, False)
    with sessions.begin() as s:
        writer.apply_queue(s)
        t = s.scalar(select(TrackedTag))
        assert t.suggested_tag_id and mock.tags[t.suggested_tag_id]["value"] == "Animals/Dog/suggested"
    assert [w[0] for w in mock.writes] == ["POST", "PUT"]


def test_clear_removes_suggested_and_undo_puts_it_back(sessions, writer, mock, owners, world):
    set_dry(sessions, False)
    gone = world["own"][0]
    del owners.map[gone]  # deleted in Immich since: must not block the others
    with sessions.begin() as s:
        assert review.clear(s, writer) == {"cleared": 5}
    assert mock.tag_assets[world["sug"]] == {gone} and not mock.tag_assets.get(world["tag"])
    with sessions.begin() as s:
        assert {sg.status for sg in s.scalars(select(Suggestion))} == {"expired"}
        assert review.undo(s, writer)["undone"] == 5
    assert mock.tag_assets[world["sug"]] == set(world["own"])
    with sessions() as s:
        assert {sg.status for sg in s.scalars(select(Suggestion))} == {"pending"}
        assert {sg.asset_id for sg in s.scalars(select(Suggestion)) if sg.mirrored} == set(world["own"][1:])


def test_clear_one_tag_only_and_40000_quickly(sessions, writer, world):
    with sessions.begin() as s:
        t = TrackedTag(immich_tag_id="big", name="Big")
        s.add(t)
        s.flush()
        big = t.id
        s.add_all(Suggestion(tracked_tag_id=big, asset_id=f"a{i}", owner_id="x", writable=False, score=0.5)
                  for i in range(40000))
    t0 = time.monotonic()
    with sessions.begin() as s:
        assert review.clear(s, writer, big) == {"cleared": 40000}
    with sessions.begin() as s:
        assert len(list(s.scalars(select(Suggestion.id).where(Suggestion.status == "pending")))) == 5
        assert review.undo(s, writer)["undone"] == 40000
    assert time.monotonic() - t0 < 10
