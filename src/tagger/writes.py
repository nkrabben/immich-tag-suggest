"""The single gateway for changes to Immich (spec §3 "Dry-run write queue", §9 Safety).

Every intended write becomes a pending_write row, which doubles as the write
audit log:
- dry run: status=queued, nothing is sent; Apply/Discard decides later
- live: sent immediately; status=applied or failed (with error_text)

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
from collections.abc import Callable, Sequence
from itertools import groupby

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import Config
from .immich_api import ImmichAPI, ImmichError
from .state import PendingWrite, TrackedTag, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)

# Placeholder tag id for a {Tag}/suggested tag that doesn't exist in Immich
# yet (dry run never creates tags). Resolved on Apply.
PLACEHOLDER_PREFIX = "@suggested:"
# Likewise for a new tag made while sorting: "@new:<parent tag id>:<name>".
NEW_TAG_PREFIX = "@new:"
APPLY_BATCH = 100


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


class Writer:
    def __init__(
        self,
        cfg: Config,
        api: ImmichAPI,
        owner_lookup: Callable[[Sequence[str]], dict[str, str | None]],
    ):
        """owner_lookup(asset_ids) -> {asset_id: owner_id} read from Immich's DB."""
        self.cfg = cfg
        self.api = api
        self.owner_lookup = owner_lookup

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
    ) -> list[PendingWrite]:
        if kind not in ("tag_add", "tag_remove"):
            raise ValueError(kind)
        if not asset_ids:
            return []
        self._check_assets_owned(s, asset_ids)
        if kind == "tag_remove" and not allow_real_remove and not self._is_suggested_tag(s, immich_tag_id):
            raise SafetyError(f"refusing to remove real tag {immich_tag_id} outside undo")

        refs = decision_ref if isinstance(decision_ref, dict) else dict.fromkeys(asset_ids, decision_ref)
        rows = [
            PendingWrite(kind=kind, immich_tag_id=immich_tag_id, asset_id=a, decision_ref=refs.get(a))
            for a in asset_ids
        ]
        s.add_all(rows)
        s.flush()
        if self.dry_run(s):
            for r in rows:
                log.info("dry run: would %s asset=%s tag=%s", kind, r.asset_id, immich_tag_id)
        else:
            self._send(s, rows)
        return rows

    # ---- queue ----------------------------------------------------------------

    def queued(self, s: Session) -> list[PendingWrite]:
        return list(s.scalars(select(PendingWrite).where(PendingWrite.status == "queued").order_by(PendingWrite.id)))

    def apply_queue(self, s: Session) -> dict[str, int]:
        """Send exactly the queued writes, in order. Called with dry run already off."""
        if self.dry_run(s):
            raise SafetyError("dry run is on; turn it off before applying")
        rows = self.queued(s)
        self._resolve_placeholders(s, rows)
        self._send(s, rows)
        return {
            "applied": sum(r.status == "applied" for r in rows),
            "failed": sum(r.status == "failed" for r in rows),
        }

    def discard_queue(self, s: Session) -> int:
        rows = self.queued(s)
        for r in rows:
            r.status = "discarded"
        return len(rows)

    # ---- internals ------------------------------------------------------------

    def _send(self, s: Session, rows: list[PendingWrite]) -> None:
        # Re-check ownership right before sending: Apply may run long after queueing.
        self._check_assets_owned(s, [r.asset_id for r in rows])
        # Batch consecutive rows with the same (kind, tag) so order is kept.
        for (kind, tag_id), grp in groupby(rows, key=lambda r: (r.kind, r.immich_tag_id)):
            grp = [r for r in grp if self._may_send(s, r)]
            for i in range(0, len(grp), APPLY_BATCH):
                chunk = grp[i : i + APPLY_BATCH]
                ids = [r.asset_id for r in chunk]
                try:
                    fn = self.api.tag_assets if kind == "tag_add" else self.api.untag_assets
                    results = {w.asset_id: w for w in fn(tag_id, ids)}
                except ImmichError as e:
                    results = {}
                    err = str(e)
                    for r in chunk:
                        r.status, r.error_text = "failed", err
                    log.error("immich write failed: %s tag=%s: %s", kind, tag_id, err)
                    continue
                now = utcnow()
                for r in chunk:
                    w = results.get(r.asset_id)
                    if w and w.ok:
                        # error_text "noop" marks writes that changed nothing, so
                        # undo never reverts a tag this app didn't actually add.
                        r.status, r.applied_at = "applied", now
                        r.error_text = "noop: already in that state" if w.noop else None
                    else:
                        # Failed writes stay failed: no retry loop (spec §3 locked-folder caveat).
                        r.status, r.error_text = "failed", (w.error if w else "no result from Immich")
                        log.warning("immich write failed: %s asset=%s tag=%s: %s", kind, r.asset_id, tag_id, r.error_text)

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
