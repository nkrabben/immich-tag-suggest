"""The single gateway for changes to Immich (spec §3 "Dry-run write queue", §9 Safety).

Every intended write becomes a pending_write row, which doubles as the write
audit log:
- dry run: status=queued, nothing is sent; Apply/Discard decides later
- live: saved as status=sending, then sent; then applied or failed (with error_text)

How a change is sent, so that the log never misses what Immich was told:
1. The caller requests its writes (swap, or request with hold) and records
   everything else that belongs to the action: answers, the undo log.
2. send() commits all that, and only then talks to Immich. SQLite is never
   locked during a request to Immich, so a slow Immich can't block other pages.
3. Each result is committed as it comes in. What is still "sending" after a
   crash is compared with Immich's database by recover().
One lock makes sure only one action at a time is sending or changing what was
sent. It is taken with no SQLite transaction open (exclusive() commits first):
the other way round, two threads could wait for each other.

Safety rules enforced here, not left to callers:
- writes only ever touch the tag owner's assets (owner checked against
  Immich's DB at write time, not just trusted from our own rows)
- a real (non-/suggested) tag is only removed when allow_real_remove=True.
  These pass it: undo, for a tag the app itself added; "Change to" in
  Review → Mistakes, for the one photo and tag the user tapped; and Sort, for
  the tag being sorted, on photos that are done, and for a tag that was already
  set and that the user changed there; and Copy tags, for a tag shown as being
  replaced on that photo; and moving a tag (tagmove.py), after the new one is on
- tags themselves are only renamed or deleted for a move the user confirmed, and
  never in dry run
- a removal that depends on added tags (decision_ref) is sent only once all of
  them were added, so a failure never leaves the photo with less than it had
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import timedelta
from itertools import groupby

import psycopg
from sqlalchemy import delete, select, tuple_
from sqlalchemy.orm import Session

from .config import Config
from .immich_api import ImmichAPI, ImmichAuthError, ImmichError, WriteResult
from .immich_db import ImmichDB, SchemaError
from .state import ActionLog, PendingWrite, TrackedTag, WriteCheck, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)

# Placeholder tag id for a {Tag}/suggested tag that doesn't exist in Immich
# yet (dry run never creates tags). Resolved on Apply.
PLACEHOLDER_PREFIX = "@suggested:"
# Likewise for a new tag made while sorting: "@new:<parent tag id>:<name>".
NEW_TAG_PREFIX = "@new:"
APPLY_BATCH = 100
# How long a removal is held back for an earlier change to the photo (settle.py).
HOLD = timedelta(seconds=60)


class SafetyError(RuntimeError):
    pass


def placeholder(tracked_tag_id: int) -> str:
    return f"{PLACEHOLDER_PREFIX}{tracked_tag_id}"


def new_tag(parent_id: str, name: str) -> str:
    return f"{NEW_TAG_PREFIX}{parent_id}:{name}"


def split_new_tag(tag_id: str) -> tuple[str, str] | None:
    """(parent id, name) of a tag that is still to be created, else None."""
    if not tag_id.startswith(NEW_TAG_PREFIX):
        return None
    parent, _, name = tag_id.removeprefix(NEW_TAG_PREFIX).partition(":")
    return parent, name


def new_action(s: Session, decision: str, suggestion_ids: Sequence[int] = ()) -> ActionLog:
    action = ActionLog(suggestion_ids=list(suggestion_ids), decision=decision, writes_performed=[])
    s.add(action)
    s.flush()
    return action


def log_writes(action: ActionLog, writes: Sequence[PendingWrite], extra: Sequence[dict] = ()) -> None:
    """What undo needs to take the action back. Call it before sending: what Immich
    was told must be on record. extra: see review.undo."""
    for w in writes:
        w.action_id = action.id
    action.writes_performed = [{"pending_write_id": w.id, "kind": w.kind, "immich_tag_id": w.immich_tag_id,
                                "asset_id": w.asset_id} for w in writes] + list(extra)


class Writer:
    def __init__(
        self,
        cfg: Config,
        api: ImmichAPI,
        owner_lookup: Callable[[Sequence[str]], dict[str, str | None]],
        library: Callable[[], AbstractContextManager[ImmichDB]] | None = None,
    ):
        """owner_lookup(asset_ids) -> {asset_id: owner_id} read from Immich's DB.
        library: that DB, to follow up on what was sent (settle.py)."""
        self.library = library
        self.cfg = cfg
        self.api = api
        self.owner_lookup = owner_lookup
        self._lock = threading.RLock()
        self._inflight: set[int] = set()  # pending_write ids a thread of this process is taking care of

    @contextmanager
    def exclusive(self, s: Session) -> Iterator[None]:
        """Nobody else sends, or changes what was sent, in here. Commits what s has
        so far, and at the end. Read what you decide on inside, not before."""
        s.commit()
        with self._lock:
            try:
                yield
                s.commit()
            except BaseException:
                s.rollback()
                raise

    # ---- mode -----------------------------------------------------------------

    def dry_run(self, s: Session) -> bool:
        return self.cfg.dry_run_forced or bool(get_setting(s, "dry_run"))

    # ---- requesting writes ----------------------------------------------------

    def suggested_tag_id(self, s: Session, tag: TrackedTag) -> str:
        """The /suggested child's Immich id, creating it when live."""
        if tag.suggested_tag_id:
            return tag.suggested_tag_id
        if self.dry_run(s):
            return placeholder(tag.id)
        self._check_owner_known(s)
        s.commit()  # don't keep SQLite locked while Immich answers
        created = self.api.create_tag("suggested", parent_id=tag.immich_tag_id)
        tag.suggested_tag_id = created["id"]
        return tag.suggested_tag_id

    def child_tag_id(self, s: Session, parent_id: str, name: str) -> str:
        """The Immich id of parent/name, creating the tag when live."""
        if self.dry_run(s):
            return new_tag(parent_id, name)
        self._check_owner_known(s)
        return self._find_or_create(parent_id, name)

    # ---- tags themselves (tagmove.py). Not queued: dry run only previews these ----

    def _live(self, s: Session) -> None:
        self._check_owner_known(s)
        if self.dry_run(s):
            raise SafetyError("dry run is on")

    def tag_colors(self) -> dict[str, str]:
        return {t["id"]: t["color"] for t in self.api.list_tags() if t.get("color")}

    def create_tag(self, s: Session, name: str, parent_id: str | None, color: str | None) -> str:
        self._live(s)
        return self.api.create_tag(name, parent_id, color)["id"]

    def rename_tag(self, s: Session, tag_id: str, name: str, expect: str) -> None:
        self._live(s)
        got = self.api.rename_tag(tag_id, name).get("value")
        if got != expect:
            raise SafetyError(f"This version of Immich didn't rename the tag; it is still called {got}")

    def delete_tag(self, s: Session, tag_id: str) -> None:
        """The caller has checked that it is empty."""
        self._live(s)
        self.api.delete_tag(tag_id)

    def _find_or_create(self, parent_id: str, name: str) -> str:
        # Look first: it may have been made in Immich since, or by an earlier queued photo.
        for t in self.api.list_tags():
            if t.get("parentId") == parent_id and t.get("name", "").lower() == name.lower():
                return t["id"]
        return self.api.create_tag(name, parent_id=parent_id)["id"]

    def request(
        self,
        s: Session,
        kind: str,
        immich_tag_id: str,
        asset_ids: Sequence[str],
        decision_ref: int | dict[str, int] | None = None,  # one, or one per asset
        allow_real_remove: bool = False,
        hold: bool = False,
    ) -> list[PendingWrite]:
        """hold: the caller sends these with send(), after recording what they belong to."""
        if kind not in ("tag_add", "tag_remove"):
            raise ValueError(kind)
        if not asset_ids:
            return []
        self._check_assets_owned(s, asset_ids)
        if kind == "tag_remove" and not allow_real_remove and not self._is_suggested_tag(s, immich_tag_id):
            raise SafetyError(f"refusing to remove real tag {immich_tag_id} outside undo")

        refs = decision_ref if isinstance(decision_ref, dict) else dict.fromkeys(asset_ids, decision_ref)
        dry = self.dry_run(s)
        rows = [
            PendingWrite(kind=kind, immich_tag_id=immich_tag_id, asset_id=a, decision_ref=refs.get(a),
                         status="queued" if dry else "sending")
            for a in asset_ids
        ]
        s.add_all(rows)
        s.flush()
        if dry:
            for r in rows:
                log.info("dry run: would %s asset=%s tag=%s", kind, r.asset_id, immich_tag_id)
        elif not hold:
            self.send(s, rows)
        return rows

    def swap(self, s: Session, add: Mapping[str, Sequence[str]], remove: Mapping[str, Sequence[str]]) -> list[PendingWrite]:
        """Put tags on photos and take others off (tag -> photos). A removal is sent
        only once every tag added to that photo here is on. Real tags: the caller
        answers for the user having agreed. Not sent yet: log, then send()."""
        rows: list[PendingWrite] = []
        last: dict[str, int] = {}  # each added tag points to the one before, so a removal waits for all
        for tag, on in add.items():
            ws = self.request(s, "tag_add", tag, on, decision_ref=dict(last), hold=True)
            rows += ws
            last.update({w.asset_id: w.id for w in ws})
        for tag, on in sorted(remove.items()):
            rows += self.request(s, "tag_remove", tag, on, decision_ref=dict(last), allow_real_remove=True, hold=True)
        return rows

    def send(self, s: Session, rows: list[PendingWrite]) -> None:
        """What was requested with hold=True. Added tags go first, a photo's all at
        once. Commits s: everything that belongs to these writes must be in it."""
        rows = sorted((r for r in rows if r.status == "sending"), key=lambda r: r.kind)
        if rows:
            self._send(s, rows)

    # ---- queue ----------------------------------------------------------------

    def queued(self, s: Session) -> list[PendingWrite]:
        return list(s.scalars(select(PendingWrite).where(PendingWrite.status == "queued").order_by(PendingWrite.id)))

    def apply_queue(self, s: Session) -> dict[str, int]:
        """Send exactly the queued writes, in order. Called with dry run already off."""
        if self.dry_run(s):
            raise SafetyError("dry run is on; turn it off before applying")
        # Before anything is committed: a refusal must leave it all as it was.
        self._check_assets_owned(s, [r.asset_id for r in self.queued(s)])
        with self.exclusive(s):
            rows = self.queued(s)
            self._resolve_placeholders(s, rows)
            for r in rows:
                r.status = "sending"
            self._send(s, rows)
        return {
            "applied": sum(r.status in ("applied", "waiting") for r in rows),
            "failed": sum(r.status == "failed" for r in rows),
        }

    def discard_queue(self, s: Session) -> int:
        with self.exclusive(s):
            rows = self.queued(s)
            for r in rows:
                r.status = "discarded"
        return len(rows)

    def recover(self, s: Session) -> None:
        """Writes still "sending" that nobody is sending: the app stopped halfway.
        Immich's database says what became of them."""
        if self.library is None or s.scalar(select(PendingWrite.id).where(PendingWrite.status == "sending").limit(1)) is None:
            return
        with self.exclusive(s):
            rows = [r for r in s.scalars(select(PendingWrite).where(PendingWrite.status == "sending"))
                    if r.id not in self._inflight]
            if not rows:
                return
            with self.library() as db:
                on = db.links_among({r.immich_tag_id for r in rows}, [r.asset_id for r in rows])
            for r in rows:
                if ((r.immich_tag_id, r.asset_id) in on) == (r.kind == "tag_add"):
                    r.status, r.applied_at = "applied", utcnow()
                else:
                    r.status, r.error_text = "failed", "The app stopped before Immich had confirmed this"
                log.warning("left over from an interruption, now %s: %s asset=%s tag=%s", r.status, r.kind, r.asset_id, r.immich_tag_id)

    # ---- internals ------------------------------------------------------------

    def _send(self, s: Session, rows: list[PendingWrite]) -> None:
        """rows: status "sending"."""
        # Re-check ownership right before sending: Apply may run long after queueing.
        self._check_assets_owned(s, [r.asset_id for r in rows])
        ids = {r.id for r in rows}
        self._inflight.update(ids)  # before the commit that shows them to recover()
        try:
            with self.exclusive(s):
                try:
                    self._send_in_order(s, rows)
                except (psycopg.Error, SchemaError) as e:
                    log.error("Immich's database went away while sending: %s", e)
                    for r in rows:
                        if r.status == "sending":
                            r.status, r.error_text = "failed", "Immich's database couldn't be reached, so this may not have been done"
        finally:
            self._inflight.difference_update(ids)

    def _send_in_order(self, s: Session, rows: list[PendingWrite]) -> None:
        follow = self._follows()
        if follow:
            self._supersede(s, rows)
        # Consecutive rows of a kind go together, so order is kept.
        for kind, grp in groupby(rows, key=lambda r: r.kind):
            run = list(grp)
            if follow and kind == "tag_add":
                run = self._send_together(s, run)
            for tag_id, same in groupby(run, key=lambda r: r.immich_tag_id):
                part = [r for r in same if self._may_send(s, r)]
                if follow and kind == "tag_remove":
                    part = self._hold_back(s, part)
                for i in range(0, len(part), APPLY_BATCH):
                    self._send_one_tag(s, kind, tag_id, part[i : i + APPLY_BATCH], follow)

    def _send_one_tag(self, s: Session, kind: str, tag_id: str, chunk: list[PendingWrite], follow: bool) -> None:
        ids = [r.asset_id for r in chunk]
        s.commit()
        before = self._baseline(ids) if follow else {}
        try:
            results = self._call(kind, tag_id, ids)
        except ImmichError as e:
            for r in chunk:
                r.status, r.error_text = "failed", str(e)
            log.error("immich write failed: %s tag=%s: %s", kind, tag_id, e)
            return
        for r in chunk:
            w = results.get(r.asset_id)
            if w and w.ok:
                self._applied(s, r, w.noop, before.get(r.asset_id) if follow else None, follow)
            else:
                # Refused writes stay failed: no retry loop (spec §3 locked-folder caveat).
                r.status, r.error_text = "failed", (w.error if w else "no result from Immich")
                log.warning("immich write failed: %s asset=%s tag=%s: %s", kind, r.asset_id, tag_id, r.error_text)

    def _call(self, kind: str, tag_id: str, ids: list[str]) -> dict[str, WriteResult]:
        fn = self.api.tag_assets if kind == "tag_add" else self.api.untag_assets
        return {w.asset_id: w for w in fn(tag_id, ids)}

    @staticmethod
    def _applied(s: Session, r: PendingWrite, noop: bool, baseline: str | None, follow: bool) -> None:
        # error_text "noop" marks writes that changed nothing, so
        # undo never reverts a tag this app didn't actually add.
        r.status, r.applied_at = "applied", utcnow()
        r.error_text = "noop: already in that state" if noop else None
        if follow and not noop:
            s.add(WriteCheck(write_id=r.id, kind=r.kind, immich_tag_id=r.immich_tag_id, asset_id=r.asset_id, baseline=baseline))

    # ---- so that Immich doesn't lose changes (settle.py) ------------------------

    def _follows(self) -> bool:
        if self.library is None:
            return False
        with self.library() as db:
            return db.can_settle

    def _baseline(self, assets: list[str]) -> dict[str, str | None]:
        assert self.library
        with self.library() as db:
            return {a: at for a, (at, _) in db.settle_state(assets).items()}

    @staticmethod
    def _supersede(s: Session, rows: list[PendingWrite]) -> None:
        """The newest decision about a tag on a photo is the one that counts."""
        s.flush()
        new = {r.id for r in rows}
        pairs = sorted({(r.immich_tag_id, r.asset_id) for r in rows})
        for i in range(0, len(pairs), APPLY_BATCH):
            part = pairs[i : i + APPLY_BATCH]
            for r in s.scalars(select(PendingWrite).where(
                    PendingWrite.status == "waiting", tuple_(PendingWrite.immich_tag_id, PendingWrite.asset_id).in_(part))):
                if r.id not in new:
                    r.status = "discarded"
            s.execute(delete(WriteCheck).where(tuple_(WriteCheck.immich_tag_id, WriteCheck.asset_id).in_(part)))

    def _hold_back(self, s: Session, rows: list[PendingWrite]) -> list[PendingWrite]:
        """Removals from photos that just had another change wait for release()."""
        s.flush()
        busy = set(s.scalars(select(WriteCheck.asset_id).where(
            WriteCheck.asset_id.in_([r.asset_id for r in rows]), WriteCheck.sent_at > utcnow() - HOLD)))
        for r in rows:
            r.status = "waiting" if r.asset_id in busy else r.status
        return [r for r in rows if r.asset_id not in busy]

    def _send_together(self, s: Session, rows: list[PendingWrite]) -> list[PendingWrite]:
        """Photos that get several tags get them as one change. Returns the rows
        still to be sent tag by tag: single ones, and those that didn't come
        through, as only that way Immich says why."""
        assert self.library
        by_asset: dict[str, list[PendingWrite]] = {}
        for r in rows:
            by_asset.setdefault(r.asset_id, []).append(r)
        alike: dict[tuple[str, ...], list[str]] = {}
        for a, rs in by_asset.items():
            alike.setdefault(tuple(sorted({r.immich_tag_id for r in rs})), []).append(a)
        for tags, assets in alike.items():
            if len(tags) < 2:
                continue
            for i in range(0, len(assets), APPLY_BATCH):
                part = assets[i : i + APPLY_BATCH]
                s.commit()
                with self.library() as db:
                    had = db.links_among(tags, part)
                before = self._baseline(part)
                try:
                    self.api.add_tags(list(tags), part)
                except ImmichAuthError:
                    continue  # tag by tag gives the reason for each photo
                except ImmichError as e:
                    for a in part:
                        for r in by_asset[a]:
                            r.status, r.error_text = "failed", str(e)
                    log.error("immich write failed: tags=%s: %s", tags, e)
                    continue
                with self.library() as db:
                    have = db.links_among(tags, part)
                for a in part:
                    for r in by_asset[a]:
                        if (r.immich_tag_id, a) in have:
                            self._applied(s, r, (r.immich_tag_id, a) in had, before.get(a), True)
        return sorted((r for r in rows if r.status == "sending"), key=lambda r: r.immich_tag_id)

    def release(self, s: Session, rows: list[PendingWrite]) -> None:
        """Removals that waited long enough. Of several on one photo the first goes,
        and the others wait for that one. The caller is in exclusive()."""
        for r in rows:
            r.status = "sending"
        if rows:
            self._send(s, rows)

    def resend(self, s: Session, checks: list[WriteCheck], most: int) -> None:
        """Changes Immich has lost."""
        ready = []
        for c in checks:
            if c.tries < most:
                ready.append(c)
                continue
            w = s.get(PendingWrite, c.write_id)
            assert w is not None
            w.status, w.error_text = "failed", f"Immich accepted this, but it was gone again afterwards, {most + 1} times"
            log.warning("immich keeps losing: %s asset=%s tag=%s", c.kind, c.asset_id, c.immich_tag_id)
            s.delete(c)
        ready.sort(key=lambda c: (c.kind, c.immich_tag_id))
        for (kind, tag_id), grp in groupby(ready, key=lambda c: (c.kind, c.immich_tag_id)):
            part = list(grp)
            s.commit()
            before = self._baseline([c.asset_id for c in part])
            try:
                results, err = self._call(kind, tag_id, [c.asset_id for c in part]), ""
            except ImmichError as e:
                results, err = {}, str(e)
            for c in part:
                r = results.get(c.asset_id)
                log.info("immich lost a change, sent again: %s asset=%s tag=%s", kind, c.asset_id, tag_id)
                c.tries, c.baseline, c.sent_at = c.tries + 1, before.get(c.asset_id), utcnow()
                if not (r and r.ok):
                    w = s.get(PendingWrite, c.write_id)
                    assert w is not None
                    w.status, w.error_text = "failed", "Immich lost this change, and then refused it: " + ((r and r.error) or err)
                    s.delete(c)
        s.commit()

    @staticmethod
    def _may_send(s: Session, r: PendingWrite) -> bool:
        if r.kind != "tag_remove" or r.decision_ref is None:
            return True
        # Added tags are linked to the one before, so this covers them all.
        ref: int | None = r.decision_ref
        while ref is not None and (add := s.get(PendingWrite, ref)) is not None and add.status == "applied":
            ref = add.decision_ref
        if ref is None:
            return True
        r.status, r.error_text = "failed", "kept: a new tag wasn't added"
        return False

    def _resolve_placeholders(self, s: Session, rows: list[PendingWrite]) -> None:
        made: dict[str, str] = {}
        failed: dict[str, str] = {}
        s.commit()
        for r in rows:
            if new := split_new_tag(r.immich_tag_id):
                key = r.immich_tag_id
                if key not in made and key not in failed:
                    try:
                        made[key] = self._find_or_create(*new)
                    except ImmichError as e:
                        failed[key] = f"couldn't create the tag: {e}"
                if key in made:
                    r.immich_tag_id = made[key]
                else:
                    r.status, r.error_text = "failed", failed[key]
            elif r.immich_tag_id.startswith(PLACEHOLDER_PREFIX):
                tag = s.get(TrackedTag, int(r.immich_tag_id.removeprefix(PLACEHOLDER_PREFIX)))
                if tag is None or tag.status != "active":
                    r.status, r.error_text = "failed", "tracked tag no longer exists"
                    continue
                r.immich_tag_id = self.suggested_tag_id(s, tag)
        rows[:] = [r for r in rows if r.status == "queued"]

    def _is_suggested_tag(self, s: Session, immich_tag_id: str) -> bool:
        if immich_tag_id.startswith(PLACEHOLDER_PREFIX):
            return True
        return s.scalar(select(TrackedTag.id).where(TrackedTag.suggested_tag_id == immich_tag_id)) is not None

    def _check_owner_known(self, s: Session) -> str:
        owner = get_setting(s, "tag_owner_id")
        if not owner:
            raise SafetyError("tag owner not resolved yet; run once first")
        return owner

    def _check_assets_owned(self, s: Session, asset_ids: Sequence[str]) -> None:
        owner = self._check_owner_known(s)
        owners = self.owner_lookup(list(asset_ids))
        bad = [a for a in asset_ids if owners.get(a) != owner]
        if bad:
            raise SafetyError(f"refusing to write to {len(bad)} asset(s) not owned by the tag owner: {bad[:3]}")


def remember_owner(s: Session, owner_id: str) -> None:
    set_setting(s, "tag_owner_id", owner_id)
