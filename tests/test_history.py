"""Change history, taking back old actions, exports, snapshots, threshold advice."""

from __future__ import annotations

import csv
import io
from datetime import timedelta

import pytest
from sqlalchemy import select

from tagger import quality
from tagger.state import ActionLog, Decision, PendingWrite, Run, RunTagStat, SortAnswer, Suggestion, TrackedTag, utcnow
from tests.test_tagmove import move, mv, names  # noqa: F401


@pytest.fixture
def c(mv):  # noqa: F811
    # Place/Beach has a tag inside it, so it isn't a choice within Place; this one is.
    sea = mv.T["Place/Sea"] = mv.mock.add_tag("Place/Sea", parent_id=mv.T["Place"])
    mv.mock.tag_assets[sea] = {mv.P["a"], mv.P["b"]}
    mv.mock.after_write()
    r = mv.put("/api/sort/setup", json={"tag_id": mv.T["Inbox"], "category_ids": [mv.T["Place"]], "untag": True})
    assert r.status_code == 200, r.text
    return mv


def later(c) -> None:
    """More than the 30 seconds of undo."""
    with c.ctx.sessions.begin() as s:
        for a in s.scalars(select(ActionLog)):
            a.created_at -= timedelta(hours=1)


def copy(c, photos, tag, remove=None) -> int:
    body = {"asset_ids": [c.P[p] for p in photos], "tag_ids": [c.T[tag]]}
    if remove:
        body["remove"] = {c.P[p]: [c.T[remove]] for p in photos}
    r = c.post("/api/copy", json=body).json()
    assert not r["failed"], r
    return r["action_id"]


def revert(c, action) -> dict:
    r = c.post(f"/api/history/{action}/revert")
    assert r.status_code == 200, r.text
    return r.json()


def history(c, **params) -> list[dict]:
    return c.get("/api/history", params=params).json()["items"]


def test_revert_long_after(c):
    before = names(c)
    act = copy(c, ["a", "b"], "Place/City", remove="Place/Sea")
    copy(c, ["nude"], "Solo")
    later(c)
    assert c.post("/api/sort/undo", json={"action_id": act}).status_code == 409
    newest, h = history(c)
    assert newest["changes"][0]["tag"] == "Solo"
    assert h["action"] == "copy" and h["photos"] == 2 and h["can_revert"]
    assert {(x["add"], x["tag"], x["photos"]) for x in h["changes"]} == {(True, "Place/City", 2), (False, "Place/Sea", 2)}
    assert revert(c, act) == {"undone": 0, "writes_reverted": 4, "left": 0, "failed": 0, "error": None}
    assert {k: v for k, v in names(c).items() if k != "Solo"} == {k: v for k, v in before.items() if k != "Solo"}
    assert c.P["nude"] in names(c)["Solo"]  # the other action stands
    top = history(c)
    assert top[0]["action"] == "revert" and top[0]["undoes"] == act and top[2]["undone"] and not top[2]["can_revert"]
    assert c.post(f"/api/history/{act}/revert").status_code == 409  # once
    assert c.post(f"/api/history/{top[0]['id']}/revert").status_code == 409


def test_revert_leaves_what_changed_since(c):
    first = copy(c, ["a", "b"], "Solo")
    copy(c, ["a"], "Trips")
    with c.ctx.sessions.begin() as s:  # Solo came off a again later, and was put back: not the first action's doing any more
        s.add(PendingWrite(kind="tag_add", immich_tag_id=c.T["Solo"], asset_id=c.P["a"], status="applied"))
    later(c)
    assert revert(c, first)["left"] == 1
    assert names(c)["Solo"] == {c.P["a"]} and names(c)["Trips"] == {c.P["a"]}


def test_revert_when_the_tag_or_photo_is_gone(c, pg):
    act = copy(c, ["a", "b"], "Solo")
    later(c)
    c.mock.tags.pop(c.T["Solo"])
    c.mock.tag_assets.pop(c.T["Solo"])
    c.mock.after_write()
    n = len(c.mock.writes)
    assert revert(c, act)["left"] == 2 and len(c.mock.writes) == n


def test_revert_in_dry_run_is_queued(c):
    act = copy(c, ["a"], "Solo")
    later(c)
    c.put("/api/settings", json={"dry_run": True})
    revert(c, act)
    assert names(c)["Solo"] == {c.P["a"]}
    c.put("/api/settings", json={"dry_run": False, "queued_writes": "apply"})
    assert names(c)["Solo"] == set()


def test_filters(c):
    copy(c, ["a"], "Solo")
    copy(c, ["b"], "Solo")
    copy(c, ["b"], "Trips")
    assert len(history(c)) == 3 and len(history(c, tag=c.T["Solo"])) == 2 and len(history(c, asset=c.P["b"])) == 2
    assert len(history(c, tag=c.T["Solo"], asset=c.P["b"])) == 1
    page = c.get("/api/history", params={"limit": 2}).json()
    assert len(page["items"]) == 2 and len(history(c, before=page["next"])) == 1


def suggest(c, photos, tag="Solo", foreign=()) -> int:
    with c.ctx.sessions.begin() as s:
        t = TrackedTag(immich_tag_id=c.T[tag], name=tag)
        s.add(t)
        s.flush()
        me = c.ctx.tag_owner(s)
        for p in photos:
            s.add(Suggestion(tracked_tag_id=t.id, asset_id=c.P[p], owner_id=me, writable=True, score=0.5))
        for a in foreign:
            s.add(Suggestion(tracked_tag_id=t.id, asset_id=a, owner_id="other", writable=False, score=0.5))
        return t.id


def decide(c, decision, *photos) -> int:
    with c.ctx.sessions() as s:
        ids = list(s.scalars(select(Suggestion.id).where(Suggestion.asset_id.in_([c.P.get(p, p) for p in photos]))))
    return c.post("/api/suggestions/decide", json={"ids": ids, "decision": decision}).json()["action_id"]


def test_old_rejection_can_be_taken_back(c):
    suggest(c, ["a", "b"], foreign=["theirs"])
    act = decide(c, "reject", "a", "b", "theirs")
    later(c)
    h = history(c, asset="theirs")  # nothing was written for any of these
    assert [x["id"] for x in h] == [act] and h[0]["tags"] == ["Solo"] and h[0]["photos"] == 3 and not h[0]["changes"]
    assert len(history(c, tag=c.T["Solo"])) == 1
    assert revert(c, act)["undone"] == 3
    with c.ctx.sessions() as s:
        assert {x.status for x in s.scalars(select(Suggestion))} == {"pending"} and not list(s.scalars(select(Decision)))


def test_move_is_in_the_history_and_cant_be_reverted(c):
    move(c, "Place/Beach", "Trips", "Sea")
    h = history(c)[0]
    assert h["action"] == "move" and h["moved"] == ["Place/Beach", "Trips/Sea"] and h["photos"] and not h["can_revert"] and not h["undone"]


def rows(c, which) -> list[dict]:
    r = c.get(f"/api/export/{which}.csv")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    return list(csv.DictReader(io.StringIO(r.text)))


def test_exports(c):
    act = copy(c, ["a"], "Solo")
    suggest(c, ["b"], "Trips")
    decide(c, "reject", "b")
    with c.ctx.sessions.begin() as s:
        s.add(SortAnswer(asset_id=c.P["city"], category_id=c.T["Place"], action_id=act))
    (r,) = rows(c, "changes")
    assert (r["action"], r["change"], r["tag"], r["photo_id"], r["status"]) == ("copy", "add", "Solo", c.P["a"], "applied")
    assert r["original_path"].endswith(f"{c.P['a']}.jpg") and r["decided_at"].endswith("Z")
    d = {x["decision"]: x for x in rows(c, "decisions")}
    assert d["does not belong to tag"]["tag"] == "Trips" and d["does not belong to tag"]["score"] == "0.5"
    assert d["no tag of category fits"]["tag"] == "Place" and d["no tag of category fits"]["original_path"]
    j = c.get("/api/export/all.json").json()
    assert len(j["changes"]) == 1 and len(j["decisions"]) == 2
    assert "test-key" not in c.get("/api/export/all.json").text


def test_snapshots_in_the_app(c):
    assert c.get("/api/backups").json()["items"] == []
    b = c.post("/api/backups").json()
    assert len(b["items"]) == 1 and b["keep"] == 14 and b["error"] is None
    assert c.put("/api/settings", json={"backup_keep": 3}).json()["backup_keep"] == 3
    # A snapshot that fails is shown until one works again.
    good, c.ctx.db_path = c.ctx.db_path, c.ctx.cfg.data_dir
    assert c.post("/api/backups").status_code == 500
    assert any(x["id"] == "backup" for x in c.get("/api/status").json()["banners"])
    c.ctx.db_path = good
    c.post("/api/backups")
    assert not any(x["id"] == "backup" for x in c.get("/api/status").json()["banners"])


def judged(sessions, good, bad, threshold=0.2, method="centroid") -> TrackedTag:
    with sessions.begin() as s:
        t = TrackedTag(immich_tag_id="t", name="T")
        r = Run(trigger="manual", status="success")
        s.add_all([t, r])
        s.flush()
        s.add(RunTagStat(run_id=r.id, tracked_tag_id=t.id, method=method, threshold_used=threshold))
        for i, (x, st) in enumerate([*((x, "accepted") for x in good), *((x, "rejected") for x in bad)]):
            s.add(Suggestion(tracked_tag_id=t.id, asset_id=str(i), owner_id="me", writable=True, score=x, run_id=r.id, status=st,
                             decided_at=utcnow()))
        return t


def test_advice_to_raise(sessions):
    t = judged(sessions, [0.5 + i / 100 for i in range(40)], [0.3] * 15 + [0.6] * 5)
    with sessions() as s:
        a = quality.advice(s, t)
        assert a["kind"] == "raise" and 0.5 <= a["threshold"] < 0.53 and a["spared"] == 15 and a["missed"] <= 2
        assert quality.by_month(s, t) == [{"month": utcnow().strftime("%Y-%m"), "accepted": 40, "rejected": 20}]
        t.method = "logreg"  # switched since: those scores say nothing about the new one
        assert quality.advice(s, t)["kind"] == "few"


@pytest.mark.parametrize("good,bad,kind", [
    ([0.5] * 10, [0.3] * 10, "few"),
    ([0.3 + i / 100 for i in range(40)], [], "lower"),
    ([0.3 + i / 100 for i in range(40)], [0.3 + i / 50 for i in range(20)], "fine"),
    ([], [0.3] * 40, "fine"),
])
def test_advice_otherwise(sessions, good, bad, kind):
    t = judged(sessions, good, bad)
    with sessions() as s:
        assert quality.advice(s, t)["kind"] == kind
