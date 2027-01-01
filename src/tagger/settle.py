"""Changes Immich accepts and then loses.

After every tag change Immich (2.5 and later) writes the photo's tags to its
sidecar file, reads the file back and replaces the photo's tags with what it
read. A second change made in between is wiped, although Immich said yes to it.
So for every change sent (writes.py) there is a WriteCheck, and here:
- a removal waits until the changes before it on that photo have settled
- once settled, a change that is gone is sent again, at most RESENDS times
- lost() finds tags the app added at any time that are no longer on the photo
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, sessionmaker

from .categories import links, own_photos
from .immich_db import ImmichDB, Provider
from .state import UNDERWAY, LostOk, PendingWrite, WriteCheck, get_setting, utcnow
from .writes import HOLD, Writer

log = logging.getLogger(__name__)

EVERY = 5  # seconds between looks
RESENDS = 2
BATCH = 50  # photos per transaction, so pages aren't kept waiting
# When Immich never gets to the file (its queue is paused, or the folder is
# read-only) there is no sign of having settled. Then this look is the last one.
GIVE_UP = timedelta(minutes=15)
WAIT_MAX = 20 * 60  # seconds a move waits for its removals


class Follower:
    def __init__(self, sessions: sessionmaker[Session], provider: Provider, writer: Writer):
        self.sessions, self.provider, self.writer = sessions, provider, writer
        self._lock = threading.Lock()  # the scheduler and a waiting move can both come here

    def tick(self) -> None:
        with self._lock:
            with self.sessions() as s:
                self.writer.recover(s)
                assets = sorted({*s.scalars(select(WriteCheck.asset_id)),
                                 *s.scalars(select(PendingWrite.asset_id).where(PendingWrite.status == "waiting"))})
                if not assets:
                    return
                dry = self.writer.dry_run(s)
            if dry:
                # Turned on meanwhile: nothing may be sent, so the rest joins the queue.
                with self.sessions.begin() as s:
                    s.execute(update(PendingWrite).where(PendingWrite.status == "waiting").values(status="queued"))
                    s.execute(delete(WriteCheck))
                return
            for i in range(0, len(assets), BATCH):
                with self.sessions.begin() as s:
                    self._look(s, assets[i : i + BATCH])

    def fire(self) -> None:
        try:
            self.tick()
        except Exception as e:  # Immich or its database is away: the next look is in seconds
            log.warning("checking earlier changes failed: %s", e)

    def _look(self, s: Session, assets: list[str]) -> None:
        with self.writer.exclusive(s):  # an undo mustn't come in between
            self._follow_up(s, assets)

    def _follow_up(self, s: Session, assets: list[str]) -> None:
        checks = list(s.scalars(select(WriteCheck).where(WriteCheck.asset_id.in_(assets)).order_by(WriteCheck.write_id)))
        owner, now = get_setting(s, "tag_owner_id"), utcnow()
        with self.provider.db() as db:
            seen = db.settle_state(assets)
            on = db.links_among({c.immich_tag_id for c in checks}, assets)
            live = {i for i, _, _ in db.all_tags(owner)}
        owners = self.writer.owner_lookup(assets)

        def settled(c: WriteCheck) -> bool:
            stamp, busy = seen.get(c.asset_id, (None, False))
            return (stamp != c.baseline and not busy) or now - c.sent_at > GIVE_UP

        again: list[WriteCheck] = []
        for c in checks:
            if owners.get(c.asset_id) != owner or c.immich_tag_id not in live:
                s.delete(c)  # the photo or the tag is gone; nothing to hold on to
            elif settled(c):
                if ((c.immich_tag_id, c.asset_id) in on) == (c.kind == "tag_add"):
                    s.delete(c)
                else:
                    again.append(c)
        s.flush()
        if again:
            self.writer.resend(s, again, RESENDS)

        held = set(s.scalars(select(WriteCheck.asset_id).where(
            WriteCheck.asset_id.in_(assets), WriteCheck.sent_at > now - HOLD)))
        rows = list(s.scalars(select(PendingWrite).where(PendingWrite.status == "waiting", PendingWrite.asset_id.in_(assets))
                              .order_by(PendingWrite.immich_tag_id, PendingWrite.id)))
        for r in rows:
            if owners.get(r.asset_id) != owner:
                r.status, r.error_text = "failed", "the photo is gone"
        self.writer.release(s, [r for r in rows if r.status == "waiting" and r.asset_id not in held])

    def wait(self, stop: Callable[[], bool] = lambda: False) -> None:
        """Until no removal is waiting any more, or WAIT_MAX."""
        end = time.monotonic() + WAIT_MAX
        while time.monotonic() < end and not stop():
            with self.sessions() as s:
                if s.scalar(select(PendingWrite.id).where(PendingWrite.status == "waiting").limit(1)) is None:
                    return
            self.fire()
            time.sleep(1)


def lost(s: Session, db: ImmichDB, owner: str) -> dict[str, list[tuple[str, str]]]:
    """tag -> (photo, taken) the app added it to, and that don't have it now.
    Taken off by the user or lost by Immich: that can't be told apart."""
    last: dict[tuple[str, str], PendingWrite] = {}
    for w in s.scalars(select(PendingWrite).where(PendingWrite.status.in_(("applied", *UNDERWAY))).order_by(PendingWrite.id)):
        # A "noop" add found the tag already there, so it wasn't the app's. It doesn't
        # say anything about an earlier one either.
        if not (w.error_text or "").startswith("noop"):
            last[w.immich_tag_id, w.asset_id] = w
    tags = {t.id for t in db.owner_tags(owner)}
    added = {k for k, w in last.items() if w.kind == "tag_add" and w.status == "applied" and k[0] in tags}
    added -= links(s, db, owner, {t for t, _ in added})
    added -= {(t, a) for t, a in s.execute(select(WriteCheck.immich_tag_id, WriteCheck.asset_id))}  # still being looked after
    added -= {(t, a) for t, a in s.execute(select(LostOk.immich_tag_id, LostOk.asset_id))}
    photos = own_photos(s, db, owner)
    out: dict[str, list[tuple[str, str]]] = {}
    for tag, asset in added:
        if asset in photos:
            out.setdefault(tag, []).append((asset, photos[asset]))
    return {t: sorted(on, key=lambda p: (p[1], p[0]), reverse=True) for t, on in out.items()}
