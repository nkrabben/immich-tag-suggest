"""Accept/reject and undo (spec §7 /api/suggestions/decide and /undo)."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .state import UNSENT, ActionLog, Decision, PendingWrite, SimilarOk, SortAnswer, Suggestion, TagKeep, TrackedTag, utcnow
from .writes import Writer

UNDO_WINDOW = timedelta(seconds=30)


class UndoUnavailable(RuntimeError):
    pass


def decide(s: Session, writer: Writer, ids: list[int], decision: str) -> dict:
    if decision not in ("accept", "reject"):
        raise ValueError(decision)
    sugg = list(s.scalars(select(Suggestion).where(Suggestion.id.in_(ids), Suggestion.status == "pending")))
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
            writes += writer.request(s, "tag_add", tag.immich_tag_id, [sg.asset_id for sg in own])
        mirrored = [sg for sg in own if sg.mirrored]
        if mirrored:
            writes += writer.request(s, "tag_remove", writer.suggested_tag_id(s, tag), [sg.asset_id for sg in mirrored])
            for sg in mirrored:
                sg.mirrored = False

    action = ActionLog(
        suggestion_ids=[sg.id for sg in sugg],
        decision=decision,
        writes_performed=[
            {"pending_write_id": w.id, "kind": w.kind, "immich_tag_id": w.immich_tag_id, "asset_id": w.asset_id}
            for w in writes
        ],
    )
    s.add(action)
    s.flush()
    failed = [w for w in writes if w.status == "failed"]
    return {
        "action_id": action.id,
        "decided": len(sugg),
        "queued": sum(w.status == "queued" for w in writes),
        "applied": sum(w.status in ("applied", "waiting") for w in writes),
        "failed": [{"asset_id": w.asset_id, "error": w.error_text} for w in failed],
    }


def undo(s: Session, writer: Writer, action_id: int | None = None) -> dict:
    """Undo the most recent action, only within UNDO_WINDOW of it. action_id:
    only if that is still the most recent one."""
    action = s.scalar(select(ActionLog).order_by(ActionLog.id.desc()).limit(1))
    if action is None or action_id not in (None, action.id) or action.undone or utcnow() - action.created_at > UNDO_WINDOW:
        raise UndoUnavailable("nothing to undo (only the last action, within 30 s)")

    sugg = list(s.scalars(select(Suggestion).where(Suggestion.id.in_(action.suggestion_ids))))
    for sg in sugg:
        s.execute(
            delete(Decision).where(
                Decision.tracked_tag_id == sg.tracked_tag_id,
                Decision.asset_id == sg.asset_id,
                Decision.source == "review",
            )
        )
        sg.status, sg.decided_at = "pending", None
    s.execute(delete(SortAnswer).where(SortAnswer.action_id == action.id))
    s.execute(delete(TagKeep).where(TagKeep.action_id == action.id))
    s.execute(delete(SimilarOk).where(SimilarOk.action_id == action.id))

    reverted = 0
    # Last first: a changed tag is put back before its replacement goes.
    for w in reversed(action.writes_performed):
        if "none" in w:  # Sort: the "none fits" answer this action replaced
            s.add(SortAnswer(asset_id=w["asset_id"], category_id=w["none"], action_id=w["action_id"]))
            continue
        pw = s.get(PendingWrite, w["pending_write_id"])
        if pw is None:
            continue
        if pw.status in UNSENT:
            pw.status = "discarded"  # never sent, just drop it
            reverted += 1
        elif pw.status == "applied" and (pw.error_text or "").startswith("noop"):
            pass  # we changed nothing in Immich, so there's nothing to revert
        elif pw.status == "applied":
            # Inverse write. Removing a real tag is allowed here because this
            # action added it.
            inverse = "tag_remove" if pw.kind == "tag_add" else "tag_add"
            writer.request(s, inverse, pw.immich_tag_id, [pw.asset_id], allow_real_remove=inverse == "tag_remove")
            reverted += 1
        # failed: nothing reached Immich, nothing to revert
        if pw.kind == "tag_remove":
            # We removed the /suggested mirror; it's back (or queued back) now.
            for sg in sugg:
                if sg.asset_id == pw.asset_id:
                    sg.mirrored = True
    action.undone = True
    return {"undone": len(sugg), "writes_reverted": reverted}
