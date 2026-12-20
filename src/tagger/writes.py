"""The single gateway for changes to Immich (spec §3 "Dry-run write queue", §9 Safety).

Every intended write becomes a pending_write row, which doubles as the write
audit log:
- dry run: status=queued, nothing is sent; Apply/Discard decides later
- live: sent immediately; status=applied or failed (with error_text)

Safety rules enforced here, not left to callers:
- writes only ever touch the tag owner's assets (owner checked against
  Immich's DB at write time, not just trusted from our own rows)
- a real (non-/suggested) tag is only removed when allow_real_remove=True,
  which only undo of the app's own accept passes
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
APPLY_BATCH = 100


class SafetyError(RuntimeError):
    pass


def placeholder(tracked_tag_id: int) -> str:
    return f"{PLACEHOLDER_PREFIX}{tracked_tag_id}"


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

    def request(
        self,
        s: Session,
        kind: str,
        immich_tag_id: str,
        asset_ids: Sequence[str],
        decision_ref: int | None = None,
        allow_real_remove: bool = False,
    ) -> list[PendingWrite]:
        if kind not in ("tag_add", "tag_remove"):
            raise ValueError(kind)
        if not asset_ids:
            return []
        self._check_assets_owned(s, asset_ids)
        if kind == "tag_remove" and not allow_real_remove and not self._is_suggested_tag(s, immich_tag_id):
            raise SafetyError(f"refusing to remove real tag {immich_tag_id} outside undo")

        rows = [
            PendingWrite(kind=kind, immich_tag_id=immich_tag_id, asset_id=a, decision_ref=decision_ref)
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
            grp = list(grp)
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

    def _resolve_placeholders(self, s: Session, rows: list[PendingWrite]) -> None:
        for r in rows:
            if r.immich_tag_id.startswith(PLACEHOLDER_PREFIX):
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
