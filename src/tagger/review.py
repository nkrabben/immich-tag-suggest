"""Accept/reject and undo (spec §7 /api/suggestions/decide and /undo)."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from .state import (
    UNSENT,
    ActionLog,
    Decision,
    EmbeddedAsset,
    PendingWrite,
    SimilarOk,
    SortAnswer,
    Suggestion,
    TagKeep,
    TrackedTag,
    get_setting,
    utcnow,
)
from .writes import Writer, log_writes, new_action

UNDO_WINDOW = timedelta(seconds=30)


class UndoUnavailable(RuntimeError):
    pass


def decide(s: Session, writer: Writer, ids: list[int], decision: str) -> dict:
    if decision not in ("accept", "reject"):
        raise ValueError(decision)
    sugg = list(s.scalars(select(Suggestion).where(Suggestion.id.in_(ids), Suggestion.status == "pending")))
    # First, as it may ask Immich for the tag: nothing is decided yet.
    mirror = {t: writer.suggested_tag_id(s, s.get_one(TrackedTag, t)) for t in {sg.tracked_tag_id for sg in sugg if sg.mirrored and sg.writable}}
    now = utcnow()
    label = "positive" if decision == "accept" else "negative"
    writes: list[PendingWrite] = []

    by_tag: dict[int, list[Suggestion]] = {}
    for sg in sugg:
        sg.status = "accepted" if decision == "accept" else "rejected"
        sg.decided_at = now
        s.add(Decision(tracked_tag_id=sg.tracked_tag_id, asset_id=sg.asset_id, label=label, source="review"))
        by_tag.setdefault(sg.tracked_tag_id, []).append(sg)
    s.flush()

    for tag_id, group in by_tag.items():
        tag = s.get(TrackedTag, tag_id)
        assert tag is not None
        own = [sg for sg in group if sg.writable]  # other users' photos: no Immich writes, ever
        if decision == "accept" and own:
            writes += writer.request(s, "tag_add", tag.immich_tag_id, [sg.asset_id for sg in own], hold=True)
        mirrored = [sg for sg in own if sg.mirrored]
        if mirrored:
            writes += writer.request(s, "tag_remove", mirror[tag_id], [sg.asset_id for sg in mirrored], hold=True)
            for sg in mirrored:
                sg.mirrored = False

    action = new_action(s, decision, [sg.id for sg in sugg])
    log_writes(action, writes)
    writer.send(s, writes)
    failed = [w for w in writes if w.status == "failed"]
    return {
        "action_id": action.id,
        "decided": len(sugg),
        "queued": sum(w.status == "queued" for w in writes),
        "applied": sum(w.status in ("applied", "waiting") for w in writes),
        "failed": [{"asset_id": w.asset_id, "error": w.error_text} for w in failed],
    }


def clear(s: Session, writer: Writer, tag_id: int | None = None) -> dict:
    """Empty the review list, of one tag or all, without deciding anything:
    nothing is learned from it. The caller holds the run lock."""
    scope = [Suggestion.status == "pending"]
    if tag_id is not None:
        scope.append(Suggestion.tracked_tag_id == tag_id)
    rows = s.execute(select(Suggestion.id, Suggestion.tracked_tag_id, Suggestion.asset_id,
                            Suggestion.mirrored & Suggestion.writable).where(*scope)).all()
    if not rows:
        return {"cleared": 0}
    log: list[dict] = []
    writes: list[PendingWrite] = []

    # A tag that hit its limit looks at its old photos again on every run, which
    # would bring these straight back. Go on from the photos known now; a full
    # rescan, or the tag growing enough, still looks at everything.
    newest = s.scalar(select(func.max(EmbeddedAsset.first_seen_at)))
    mirrored: dict[int, dict[str, int]] = {}
    for sid, tid, asset, shown in rows:
        if shown:
            mirrored.setdefault(tid, {})[asset] = sid
    for tid in sorted({r[1] for r in rows}):
        tag = s.get(TrackedTag, tid)
        assert tag is not None
        seen = tag.last_scored_seen_at
        log.append({"tag": tid, "seen": seen.isoformat() if seen else None, "base": tag.positives_at_full})
        tag.last_scored_seen_at = newest
        tag.positives_at_full = max(tag.positives_at_full or 0, tag.positive_count)

    s.execute(update(Suggestion).where(*scope).values(status="expired", mirrored=False))

    for tid, ids in mirrored.items():
        # Photos deleted or handed over since would make the writer refuse them all.
        owners, me = writer.owner_lookup(list(ids)), get_setting(s, "tag_owner_id")
        own = [a for a in ids if owners.get(a) == me]
        if own:
            tag = s.get(TrackedTag, tid)
            ws = writer.request(s, "tag_remove", writer.suggested_tag_id(s, tag), own, hold=True)
            writes += ws
            log += [{"pending_write_id": w.id, "kind": w.kind, "immich_tag_id": w.immich_tag_id,
                     "asset_id": w.asset_id, "suggestion_id": ids[w.asset_id]} for w in ws]

    action = new_action(s, "clear", [r[0] for r in rows])
    for w in writes:
        w.action_id = action.id
    action.writes_performed = log
    writer.send(s, writes)
    return {"cleared": len(rows)}


def _unclear(s: Session, ids: list[int]) -> int:
    n = 0
    for i in range(0, len(ids), 5000):  # SQLite limits the values in one query
        n += s.execute(update(Suggestion).where(Suggestion.id.in_(ids[i : i + 5000]), Suggestion.status == "expired")
                       .values(status="pending")).rowcount
    return n


def undo(s: Session, writer: Writer, action_id: int | None = None) -> dict:
    """Undo the most recent action, only within UNDO_WINDOW of it. action_id:
    only if that is still the most recent one."""
    with writer.exclusive(s):  # a send that is going on finishes first
        return _undo(s, writer, action_id)


def _undo(s: Session, writer: Writer, action_id: int | None) -> dict:
    action = s.scalar(select(ActionLog).order_by(ActionLog.id.desc()).limit(1))
    if action is None or action_id not in (None, action.id) or action.undone or utcnow() - action.created_at > UNDO_WINDOW:
        raise UndoUnavailable("nothing to undo (only the last action, within 30 s)")
    if s.scalar(select(PendingWrite.id).where(PendingWrite.action_id == action.id, PendingWrite.status == "sending").limit(1)):
        raise UndoUnavailable("the app was interrupted during this action and is still checking what Immich has done")

    undone, reverted, inverse = take_back(s, writer, action)
    entry = new_action(s, "undo")
    entry.undone = True  # an undo isn't undone, and nor is what came before it
    log_writes(entry, inverse, [{"undoes": action.id}])
    writer.send(s, inverse)  # adds go first: a changed tag is put back before its replacement goes
    return {"undone": undone, "writes_reverted": reverted}


def take_back(s: Session, writer: Writer, action: ActionLog, leave: Collection[int] = ()) -> tuple[int, int, list[PendingWrite]]:
    """Make an action undone. leave: pending_write ids not to touch, nor what was
    decided about those photos. Returns (suggestions put back, writes reverted or
    dropped, the writes that do so), which the caller logs and sends."""
    mirrors = set(s.scalars(select(TrackedTag.suggested_tag_id)))  # the app's own tags decide nothing
    still = {w.asset_id for w in s.scalars(select(PendingWrite).where(PendingWrite.action_id == action.id))
             if w.id in leave and w.immich_tag_id not in mirrors}
    if action.decision == "clear":
        undone, sugg = _unclear(s, action.suggestion_ids), []
    else:
        sugg = [sg for sg in s.scalars(select(Suggestion).where(Suggestion.id.in_(action.suggestion_ids))) if sg.asset_id not in still]
        undone = len(sugg)
    for sg in sugg:
        s.execute(
            delete(Decision).where(
                Decision.tracked_tag_id == sg.tracked_tag_id,
                Decision.asset_id == sg.asset_id,
                Decision.source == "review",
            )
        )
        active = s.get_one(TrackedTag, sg.tracked_tag_id).status == "active"
        sg.status, sg.decided_at = "pending" if active else "expired", None
    s.execute(delete(SortAnswer).where(SortAnswer.action_id == action.id, SortAnswer.asset_id.not_in(still)))
    s.execute(delete(TagKeep).where(TagKeep.action_id == action.id))
    s.execute(delete(SimilarOk).where(SimilarOk.action_id == action.id))

    reverted = 0
    inverse: list[PendingWrite] = []
    for w in reversed(action.writes_performed):
        if "none" in w:  # Sort: the "none fits" answer this action replaced
            if s.scalar(select(SortAnswer.id).where(SortAnswer.asset_id == w["asset_id"], SortAnswer.category_id == w["none"])) is None:
                s.add(SortAnswer(asset_id=w["asset_id"], category_id=w["none"], action_id=w["action_id"]))
            continue
        if "seen" in w:  # Clear: which photos the tag had looked at
            tag = s.get(TrackedTag, w["tag"])
            if tag:
                tag.last_scored_seen_at = datetime.fromisoformat(w["seen"]) if w["seen"] else None
                tag.positives_at_full = w["base"]
            continue
        pw = s.get(PendingWrite, w["pending_write_id"])
        if pw is None or pw.id in leave:
            continue
        if pw.status in UNSENT:
            pw.status = "discarded"  # never sent, just drop it
            reverted += 1
        elif pw.status == "applied" and (pw.error_text or "").startswith("noop"):
            pass  # we changed nothing in Immich, so there's nothing to revert
        elif pw.status == "applied":
            # Inverse write. Removing a real tag is allowed here because this
            # action added it.
            kind = "tag_remove" if pw.kind == "tag_add" else "tag_add"
            inverse += writer.request(s, kind, pw.immich_tag_id, [pw.asset_id], allow_real_remove=kind == "tag_remove", hold=True)
            reverted += 1
        # failed: nothing reached Immich, nothing to revert
        if pw.kind == "tag_remove":
            # We removed the /suggested mirror; it's back (or queued back) now.
            if "suggestion_id" in w:
                s.execute(update(Suggestion).where(Suggestion.id == w["suggestion_id"]).values(mirrored=True))
            for sg in sugg:
                if sg.asset_id == pw.asset_id:
                    sg.mirrored = True
    action.undone = True
    return undone, reverted, inverse
