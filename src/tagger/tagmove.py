"""Rename or move a tag, with every tag inside it. A tag already at the new
place is combined with.

Immich can rename (the tag keeps its id), but has no move: there the tags are made
again at the new place, the photos go over, and the old tags stay behind, empty,
unless the user asked to delete them. Stopping half way loses nothing: every photo has
the old tag, the new one, or both, and doing the same again finishes it.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .immich_db import ImmichDB, Provider
from .runner import Runner
from .settle import Follower
from .state import (
    DiscoveredTag,
    SortAnswer,
    TagKeep,
    TrackedTag,
    get_setting,
    set_setting,
)
from .writes import SafetyError, Writer, new_action

log = logging.getLogger(__name__)
BATCH = 50  # photos per transaction, so other pages aren't kept waiting


class MoveError(RuntimeError):
    """Something the user can fix; the message says how."""


@dataclass
class Step:
    old: str
    old_value: str
    new_value: str
    new: str | None  # the tag already there, else None until it is made
    combine: bool = False


@dataclass
class Plan:
    tag: str
    to: str  # full name
    name: str
    rename: bool  # Immich does it in place
    steps: list[Step]  # the tag, then those inside it, parents first
    parent: str | None
    photos: int = 0
    locked: int = 0  # of those; Immich won't let the app change them
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        # The app's own */suggested tags go along, but would only confuse here.
        shown = [x for x in self.steps if not _is_suggested(x.old_value)]
        return {"to": self.to, "kind": "rename" if self.rename else "combine" if self.steps[0].combine else "move",
                "tags": [{"from": x.old_value, "to": x.new_value, "combine": x.combine} for x in shown],
                "photos": self.photos, "locked": 0 if self.rename else self.locked, "notes": self.notes}


def _is_suggested(value: str) -> bool:
    return value.rsplit("/", 1)[-1] == "suggested"


def plan(s: Session, db: ImmichDB, owner: str, tag: str, parent: str | None, name: str) -> Plan:
    rows = {i: (value, up) for i, value, up in db.all_tags(owner)}
    if tag not in rows or _is_suggested(rows[tag][0]):
        raise MoveError("This tag no longer exists in Immich. Reload the page.")
    name = " ".join(name.split())
    if not name or len(name) > 100 or "/" in name:
        raise MoveError("A tag name needs 1 to 100 characters, without a slash")
    if name.lower() == "suggested":
        raise MoveError("“suggested” is used by this app for its own tags")
    kids: dict[str | None, list[str]] = {}
    for i, (_, up) in sorted(rows.items(), key=lambda r: r[1][0]):
        kids.setdefault(up, []).append(i)
    inside = [tag]
    for i in inside:  # grows while walking: parents first
        inside += kids.get(i, [])
    if parent is not None and (parent not in rows or _is_suggested(rows[parent][0])):
        raise MoveError("The new parent no longer exists in Immich. Reload the page.")
    if parent in inside:
        raise MoveError("A tag can't go inside itself")
    value, up = rows[tag]
    to = f"{rows[parent][0]}/{name}" if parent else name
    if to == value:
        raise MoveError("That is where it is now")

    def there(under: str | None, leaf: str) -> str | None:
        # Ignoring case: "dog" next to "Dog" is hardly ever meant.
        return next((k for k in kids.get(under, []) if k not in inside and rows[k][0].rsplit("/", 1)[-1].lower() == leaf.lower()), None)

    top = there(parent, name)
    p = Plan(tag, to, name, up == parent and top is None, [], parent)
    if p.rename:
        p.steps = [Step(i, rows[i][0], to + rows[i][0][len(value):], i) for i in inside]
    else:
        at: dict[str, Step] = {}
        for i in inside:
            if i == tag:
                found, new = top, rows[top][0] if top else to
            else:
                leaf, above = rows[i][0].rsplit("/", 1)[-1], at[rows[i][1]]
                found = there(above.new, leaf) if above.new else None
                new = rows[found][0] if found else f"{above.new_value}/{leaf}"
            at[i] = Step(i, rows[i][0], new, found, combine=found is not None)
        p.steps = list(at.values())
        if {x.new_value for x in p.steps} & {rows[i][0] for i in inside}:
            raise MoveError("The new names overlap the old ones. Rename the tag first, then move it.")
        p.to = p.steps[0].new_value
    photos = {a for _, a in db.all_links(inside)}
    p.photos = len(photos)
    p.locked = len(photos & db.locked_assets())
    if not p.rename:
        skip = {t["id"] for t in get_setting(s, "exclude_tags") or []}
        for x in p.steps:
            if x.combine and x.old in skip and x.new not in skip:
                p.notes.append(f"Photos with {x.old_value} are skipped now. {x.new_value} isn't on that list, so they won't be any more.")
    return p


# ---- doing it -----------------------------------------------------------------


class Mover:
    """One move at a time, in a thread: thousands of photos take minutes."""

    def __init__(self, sessions: sessionmaker[Session], provider: Provider, writer: Writer, runner: Runner, follower: Follower):
        self.sessions, self.provider, self.writer, self.runner, self.follower = sessions, provider, writer, runner, follower
        self.status: dict = {"state": "idle"}

    def start(self, owner: str, tag: str, parent: str | None, name: str, delete_old: bool, combine: list[str]) -> None:
        """combine: the tags the user was told are already there."""
        # A run reads tags all the way through; they mustn't change under it.
        if not self.runner.lock.acquire(blocking=False):
            raise MoveError("A run or another move is in progress. Try again when it's done.")
        try:
            with self.sessions() as s, self.provider.db() as db:
                if self.writer.dry_run(s):
                    raise SafetyError("Dry run is on, so this only shows what would happen. Turn it off in Settings → Safety.")
                if self.writer.queued(s):
                    raise MoveError("Changes are still queued. Apply or discard them in Settings → Safety first.")
                p = plan(s, db, owner, tag, parent, name)
            if sorted(x.new_value for x in p.steps if x.combine and not _is_suggested(x.old_value)) != sorted(combine):
                raise MoveError("The tags changed in Immich meanwhile. Check what will happen again.")
            self.status = {"state": "running", "tag": tag, "to": p.to, "done": 0, "total": 0}
            threading.Thread(target=self._run, args=(owner, p, delete_old), daemon=True, name="move-tag").start()
        except BaseException:
            self.runner.lock.release()
            raise

    def _run(self, owner: str, p: Plan, delete_old: bool) -> None:
        try:
            done = self._rename(p) if p.rename else self._move(owner, p, delete_old)
            self.status = {**self.status, "state": "done", **done}
        except Exception as e:
            log.exception("moving tag %s failed", p.steps[0].old_value)
            self.status = {**self.status, "state": "failed", "error": str(e)}
        finally:
            self.runner.lock.release()

    @staticmethod
    def _close_undo(s: Session, p: Plan) -> int:
        """Undoing an earlier action now could bring back a tag that has gone.
        Returns the move's own entry in the history."""
        a = new_action(s, "move")
        a.undone, a.writes_performed = True, [{"moved": p.steps[0].old_value, "to": p.to}]
        return a.id

    def _rename(self, p: Plan) -> dict:
        with self.sessions.begin() as s:
            self.writer.rename_tag(s, p.tag, p.name, p.to)
            self._close_undo(s, p)
            self._names(s, {x.old: x.new_value for x in p.steps})
        return {"new_id": p.tag, "moved": 0, "kept": [], "deleted": 0}

    @staticmethod
    def _names(s: Session, name: dict[str, str]) -> None:
        for t in s.scalars(select(TrackedTag).where(TrackedTag.immich_tag_id.in_(name))):
            t.name = name[t.immich_tag_id]
        ex = get_setting(s, "exclude_tags") or []
        set_setting(s, "exclude_tags", [{**t, "name": name.get(t["id"], t["name"])} for t in ex])

    def _move(self, owner: str, p: Plan, delete_old: bool) -> dict:
        self.follower.wait()  # removals decided earlier may be about these tags
        with self.sessions.begin() as s:
            entry = self._close_undo(s, p)
            s.commit()  # don't keep SQLite locked while Immich makes the tags
            made = {p.tag: p.parent}
            colors = self.writer.tag_colors()
            parents = self._parents(owner)
            for x in p.steps:
                under = p.parent if x.old == p.tag else made[parents[x.old]]
                if x.new is None:
                    x.new = self.writer.create_tag(s, x.new_value.rsplit("/", 1)[-1], under, colors.get(x.old))
                made[x.old] = x.new
        with self.provider.db() as db:
            links = sorted(db.all_links([x.old for x in p.steps]))
            locked = db.locked_assets()
        todo: dict[str, list[str]] = {}
        for tag, asset in links:
            if asset not in locked:  # Immich refuses those to an API key
                todo.setdefault(tag, []).append(asset)
        self.status = {**self.status, "total": sum(map(len, todo.values()))}
        moved, failed = 0, 0
        went: set[str] = set()  # a photo can have several of the tags
        for x in p.steps:
            photos = todo.get(x.old, [])
            for i in range(0, len(photos), BATCH):
                part = photos[i : i + BATCH]
                with self.sessions.begin() as s:
                    assert x.new
                    writes = self.writer.swap(s, {x.new: part}, {x.old: part})
                    for w in writes:
                        w.action_id = entry
                    self.writer.send(s, writes)
                    adds = [w for w in writes if w.kind == "tag_add"]
                    bad = [w.error_text for w in adds if w.status == "failed"]
                if len(bad) == len(part):  # not about single photos: no use going on
                    raise MoveError(f"Stopped after {moved} photos, nothing lost: {bad[0]}. Doing the same again goes on from here.")
                moved += len(part) - len(bad)
                went |= {w.asset_id for w in adds if w.status != "failed"}
                failed += len(bad)
                self.status = {**self.status, "done": self.status["done"] + len(part)}
        self.follower.wait()  # until the old tags are really off
        with self.sessions.begin() as s:
            self._hand_over(s, p)
        gone, error = self._delete(owner, p) if delete_old else (set(), None)
        with self.provider.db() as db:
            left = {t for t, _ in db.all_links([x.old for x in p.steps if x.old not in gone])}
        return {"new_id": p.steps[0].new, "moved": moved, "photos": len(went), "failed": failed, "deleted": len(gone), "delete_error": error,
                # Old tags with photos still on them: locked ones, or refused.
                "kept": [x.old_value for x in p.steps if x.old in left]}

    def _parents(self, owner: str) -> dict[str, str | None]:
        with self.provider.db() as db:
            return {i: up for i, _, up in db.all_tags(owner)}

    def _hand_over(self, s: Session, p: Plan) -> None:
        """What this app remembers about the old tags now goes for the new ones."""
        new = {x.old: x.new for x in p.steps}
        fresh = {x.old: x.new for x in p.steps if not x.combine}
        swap = lambda ids: list(dict.fromkeys(new.get(i, i) for i in ids))  # noqa: E731
        conf = get_setting(s, "sort") or {}
        if conf:
            set_setting(s, "sort", {**conf, "tag_id": new.get(conf.get("tag_id"), conf.get("tag_id")),
                                    "category_ids": swap(conf.get("category_ids", [])), "multi_ids": swap(conf.get("multi_ids", []))})
        # Combining doesn't make the other tag's photos skipped as well.
        set_setting(s, "exclude_tags", [{**t, "id": fresh.get(t["id"], t["id"])} for t in get_setting(s, "exclude_tags") or []])
        if (m := get_setting(s, "mistakes")) is not None:
            set_setting(s, "mistakes", {new.get(c, c): n for c, n in m.items()})

        tracked = {t.immich_tag_id: t for t in s.scalars(select(TrackedTag))}
        for t in list(tracked.values()):
            if t.suggested_tag_id in new:
                t.suggested_tag_id = new[t.suggested_tag_id]
            to = new.get(t.immich_tag_id)
            if to and to not in tracked:  # both tracked: the one that stays keeps its own history
                t.immich_tag_id = to
        s.flush()
        for old, to in new.items():
            d = s.get(DiscoveredTag, old)
            if d and not s.get(DiscoveredTag, to):
                s.add(DiscoveredTag(immich_tag_id=to, name=d.name, photo_count=d.photo_count, status=d.status))
        for a in list(s.scalars(select(SortAnswer).where(SortAnswer.immich_tag_id.in_(new)))):
            a.immich_tag_id = new[a.immich_tag_id]
        for a in list(s.scalars(select(SortAnswer).where(SortAnswer.category_id.in_(new)))):
            to = new[a.category_id]
            if s.scalar(select(SortAnswer.id).where(SortAnswer.asset_id == a.asset_id, SortAnswer.category_id == to)) is None:
                a.category_id = to
        for k in list(s.scalars(select(TagKeep).where(TagKeep.immich_tag_id.in_(new)))):
            to = new[k.immich_tag_id]
            if s.scalar(select(TagKeep.id).where(TagKeep.asset_id == k.asset_id, TagKeep.immich_tag_id == to)) is None:
                k.immich_tag_id = to
        self._names(s, {x.new: x.new_value for x in p.steps})

    def _delete(self, owner: str, p: Plan) -> tuple[set[str], str | None]:
        """Innermost first, each only when Immich's database shows it on no photo
        at all (trashed and hidden included) and with no tag left inside: Immich
        deletes those along with it."""
        gone: set[str] = set()
        for x in reversed(p.steps):
            with self.provider.db() as db:
                if db.all_links([x.old]) or any(up == x.old and i not in gone for i, _, up in db.all_tags(owner)):
                    continue
            try:
                with self.sessions.begin() as s:
                    self.writer.delete_tag(s, x.old)
            except Exception as e:
                return gone, str(e)
            gone.add(x.old)
        return gone, None
