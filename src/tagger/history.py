"""The change history: what was done, and taking an action back later than the
30 seconds of undo."""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .immich_db import ImmichDB, Provider
from .review import UndoUnavailable, take_back
from .state import (
    UNDERWAY,
    ActionLog,
    Decision,
    DiscoveredTag,
    PendingWrite,
    SortAnswer,
    Suggestion,
    TagKeep,
    TrackedTag,
    get_setting,
    utcnow,
)
from .writes import Writer, log_writes, new_action, split_new_tag

# "clear" is left out: by now the runs since have moved on from it.
REVERTIBLE = {"accept", "reject", "sort", "change", "keep", "copy", "similar", "untag", "restore"}
THUMBS = 12


def tag_names(s: Session, db: ImmichDB | None) -> dict[str, str]:
    """Immich tag id -> name, as well as can be told. db None: it can't be reached."""
    out = dict(s.execute(select(DiscoveredTag.immich_tag_id, DiscoveredTag.name)).all())
    for i, suggested, name in s.execute(select(TrackedTag.immich_tag_id, TrackedTag.suggested_tag_id, TrackedTag.name)):
        out[i] = name
        if suggested:
            out[suggested] = f"{name}/suggested"
    if db and (owner := get_setting(s, "tag_owner_id")):
        out.update({i: value for i, value, _ in db.all_tags(owner)})
    return out


def name_of(names: dict[str, str], tag: str) -> str | None:
    if new := split_new_tag(tag):
        return f"{names.get(new[0], '?')}/{new[1]}"
    return names.get(tag)


def listing(s: Session, names: dict[str, str], tag: str | None = None, asset: str | None = None,
            before: int | None = None, limit: int = 30) -> dict:
    """Actions, newest first; only those about one tag and/or one photo."""
    q = select(ActionLog).order_by(ActionLog.id.desc()).limit(limit + 1)
    if before:
        q = q.where(ActionLog.id < before)
    # Accepting or rejecting another user's photo writes nothing, so look at the suggestions too.
    about = """SELECT a.id FROM action_log a, json_each(a.suggestion_ids) j JOIN suggestion g ON g.id = j.value
               JOIN tracked_tag t ON t.id = g.tracked_tag_id WHERE """
    if tag:
        q = q.where(ActionLog.id.in_(select(PendingWrite.action_id).where(PendingWrite.immich_tag_id == tag))
                    | ActionLog.id.in_(text(about + "t.immich_tag_id = :tag").bindparams(tag=tag)))
    if asset:
        q = q.where(ActionLog.id.in_(select(PendingWrite.action_id).where(PendingWrite.asset_id == asset))
                    | ActionLog.id.in_(text(about + "g.asset_id = :asset").bindparams(asset=asset)))
    actions = list(s.scalars(q))
    more, actions = len(actions) > limit, actions[:limit]
    writes: dict[int, list[PendingWrite]] = {}
    for w in s.scalars(select(PendingWrite).where(PendingWrite.action_id.in_([a.id for a in actions])).order_by(PendingWrite.id)):
        writes.setdefault(w.action_id or 0, []).append(w)
    return {"items": [_describe(s, a, writes.get(a.id, []), names) for a in actions], "next": actions[-1].id if more else None}


def _describe(s: Session, a: ActionLog, writes: list[PendingWrite], names: dict[str, str]) -> dict:
    changes: dict[tuple[str, str], dict] = {}
    for w in writes:
        c = changes.setdefault((w.kind, w.immich_tag_id), {
            "add": w.kind == "tag_add", "tag_id": w.immich_tag_id, "tag": name_of(names, w.immich_tag_id),
            "photos": 0, "failed": 0, "waiting": 0, "error": None})
        c["photos"] += 1
        c["failed"] += w.status == "failed"
        c["waiting"] += w.status in UNDERWAY
        c["error"] = c["error"] or (w.error_text if w.status == "failed" else None)
    extra = {k: v for w in a.writes_performed for k, v in w.items() if k in ("undoes", "moved", "to")}
    photos = list(dict.fromkeys(w.asset_id for w in writes))
    tags: list[str] = []
    if a.suggestion_ids and a.decision != "clear":  # a clear can be of tens of thousands
        for asset, name in s.execute(select(Suggestion.asset_id, TrackedTag.name).join(
                TrackedTag, TrackedTag.id == Suggestion.tracked_tag_id).where(Suggestion.id.in_(a.suggestion_ids))):
            photos.append(asset)
            tags.append(name)
        photos = list(dict.fromkeys(photos))
    return {"id": a.id, "at": a.created_at.isoformat() + "Z", "action": a.decision,
            "undone": a.undone and a.decision in REVERTIBLE | {"clear"}, "can_revert": a.decision in REVERTIBLE and not a.undone,
            "undoes": extra.get("undoes"), "moved": [extra["moved"], extra["to"]] if "moved" in extra else None,
            "tags": sorted(set(tags)), "changes": list(changes.values()),
            "photos": len(photos) or len(a.suggestion_ids), "assets": photos[:THUMBS]}


def revert(s: Session, provider: Provider, writer: Writer, action_id: int) -> dict:
    """Take an action back, however long ago. What was changed again since, or
    concerns a tag or photo that is gone, stays as it is."""
    with writer.exclusive(s):
        action = s.get(ActionLog, action_id)
        if action is None or action.undone or action.decision not in REVERTIBLE:
            raise UndoUnavailable("This can't be taken back, or already has been. Reload the page.")
        rows = list(s.scalars(select(PendingWrite).where(PendingWrite.action_id == action_id)))
        if any(w.status == "sending" for w in rows):
            raise UndoUnavailable("The app was interrupted during this action and is still checking what Immich has done.")
        with provider.db() as db:
            live = {i for i, _, _ in db.all_tags(get_setting(s, "tag_owner_id"))}
        owners, me = writer.owner_lookup(list({w.asset_id for w in rows})), get_setting(s, "tag_owner_id")
        newest: dict[tuple[str, str], int] = {}
        assets = sorted({w.asset_id for w in rows})
        for i in range(0, len(assets), 500):
            for w in s.scalars(select(PendingWrite).where(PendingWrite.asset_id.in_(assets[i : i + 500]),
                                                          PendingWrite.status.in_(("applied", *UNDERWAY))).order_by(PendingWrite.id)):
                if not (w.error_text or "").startswith("noop"):
                    newest[w.immich_tag_id, w.asset_id] = w.id
        leave = {w.id for w in rows if w.status == "applied" and not (w.error_text or "").startswith("noop")
                 and (w.immich_tag_id not in live or owners.get(w.asset_id) != me
                      or newest.get((w.immich_tag_id, w.asset_id)) != w.id)}
        undone, reverted, writes = take_back(s, writer, action, leave)
        entry = new_action(s, "revert")
        entry.undone = True  # closes the 30 s undo of what came before
        log_writes(entry, writes, [{"undoes": action.id}])
        writer.send(s, writes)
        bad = [w for w in writes if w.status == "failed"]
        return {"undone": undone, "writes_reverted": reverted - len(bad), "left": len(leave), "failed": len(bad),
                "error": bad[0].error_text if bad else None}


# ---- export -------------------------------------------------------------------

CHANGES = ("change_id", "action_id", "action", "decided_at", "sent_at", "change", "tag", "tag_id", "photo_id", "original_path",
           "status", "note", "action_undone")
DECISIONS = ("decision", "decided_at", "tag", "tag_id", "photo_key", "original_path", "score")


def _time(t) -> str | None:
    return t.isoformat() + "Z" if t else None


def changes(s: Session, names: dict[str, str]) -> Iterator[dict]:
    """Every change to a tag on a photo, also those queued, refused or dropped."""
    acts = {i: (d, u) for i, d, u in s.execute(select(ActionLog.id, ActionLog.decision, ActionLog.undone))}
    for w in s.scalars(select(PendingWrite).order_by(PendingWrite.id)):
        what, undone = acts.get(w.action_id or 0, (None, False))
        yield {"change_id": w.id, "action_id": w.action_id, "action": what, "decided_at": _time(w.created_at),
               "sent_at": _time(w.applied_at), "change": "add" if w.kind == "tag_add" else "remove",
               "tag": name_of(names, w.immich_tag_id), "tag_id": w.immich_tag_id, "photo_id": w.asset_id,
               "status": w.status, "note": w.error_text, "action_undone": undone and what in REVERTIBLE}


def decisions(s: Session, names: dict[str, str]) -> Iterator[dict]:
    """What the user decided that Immich doesn't know: it only exists in this app."""
    score = {(t, a): x for t, a, x in s.execute(select(Suggestion.tracked_tag_id, Suggestion.asset_id, Suggestion.score))}
    tracked = {t.id: t for t in s.scalars(select(TrackedTag))}
    for d in s.scalars(select(Decision).order_by(Decision.id)):
        t = tracked[d.tracked_tag_id]
        yield {"decision": "belongs to tag" if d.label == "positive" else "does not belong to tag", "decided_at": _time(d.created_at),
               "tag": t.name, "tag_id": t.immich_tag_id, "photo_key": d.asset_id, "score": score.get((d.tracked_tag_id, d.asset_id))}
    for a in s.scalars(select(SortAnswer).where(SortAnswer.immich_tag_id.is_(None)).order_by(SortAnswer.id)):
        yield {"decision": "no tag of category fits", "decided_at": _time(a.created_at), "tag": name_of(names, a.category_id),
               "tag_id": a.category_id, "photo_key": a.asset_id}
    at = dict(s.execute(select(ActionLog.id, ActionLog.created_at)).all())
    for k in s.scalars(select(TagKeep).order_by(TagKeep.id)):
        yield {"decision": "tag is right", "decided_at": _time(at.get(k.action_id)), "tag": name_of(names, k.immich_tag_id),
               "tag_id": k.immich_tag_id, "photo_key": k.asset_id}


def made_at() -> str:
    return _time(utcnow()) or ""
