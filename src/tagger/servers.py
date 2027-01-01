"""Other Immich servers whose photos are searched alongside the main one's.

The main server has the tags and is the only one ever written to. The others
are read like other users' photos on the main server: scored, reviewed and
recorded here, never changed.

Ids: an asset (or user) on another server is stored as "<server id>:<uuid>",
one on the main server as the bare uuid. The rest of the app treats both as
opaque strings, so two servers holding the same uuid (one restored from the
other's backup) never collide.

Scores only mean something if both servers compute embeddings with the same
CLIP model, so a server is skipped until compare_models() is satisfied.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass

import httpx
import numpy as np
import psycopg
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from .config import db_conninfo
from .immich_api import ImmichAPI, ImmichError
from .immich_db import ImmichDB, Provider, SchemaError, connect, discover_schema
from .state import EmbeddedAsset, Server, Suggestion, utcnow

log = logging.getLogger(__name__)

SHARED_PHOTOS = 20  # identical files compared between two servers
# The same file through the same model lands at ~0.97-1.0 (preview settings can
# differ a little); through different models, near 0.
SAME_MODEL_COSINE = 0.9


def make_key(server_id: int, uid: str) -> str:
    return f"{server_id}:{uid}"


def split_key(key: str) -> tuple[int | None, str]:
    """(server id, uuid); server id None = the main server."""
    sid, sep, uid = key.partition(":")
    return (int(sid), uid) if sep and sid.isdigit() else (None, key)


@dataclass
class Check:
    ok: bool
    message: str
    photos: int = 0
    dim: int = 0
    needs_confirm: bool = False  # the user has to vouch for the model
    at: str = ""

    def as_dict(self) -> dict:
        return {**asdict(self), "at": self.at or utcnow().isoformat() + "Z"}


def compare_models(home: ImmichDB, other: ImmichDB, confirmed: bool = False) -> Check:
    """Do both servers use the same CLIP model? Strongest evidence first:
    dimensions, then embeddings of files both have, then the configured names."""
    n = other.embedded_count()
    base = {"photos": n, "dim": other.s.dim}
    if not n:
        return Check(False, "No photos with smart search data yet.", **base)
    if home.s.dim != other.s.dim:
        return Check(False, f"Different CLIP model: {other.s.dim} numbers per photo on this server, "
                            f"{home.s.dim} on your main server.", **base)

    mine, theirs = home.checksums(), other.checksums()
    shared = sorted(mine.keys() & theirs.keys())[:SHARED_PHOTOS]
    if shared:
        a = home.raw_embeddings([mine[c] for c in shared])
        b = other.raw_embeddings([theirs[c] for c in shared])
        cos = [float(np.dot(x, y) / ((np.linalg.norm(x) * np.linalg.norm(y)) or 1))
               for c in shared if (x := a.get(mine[c])) is not None and (y := b.get(theirs[c])) is not None]
        if cos:
            m = float(np.median(cos))
            what = f"{len(cos)} photo{'s' if len(cos) != 1 else ''} on both servers"
            if m >= SAME_MODEL_COSINE:
                return Check(True, f"Same CLIP model, checked on {what}.", **base)
            return Check(False, f"Different CLIP model: smart search data for {what} doesn't match "
                                f"(similarity {m:.2f}).", **base)

    ma, mb = home.clip_model(), other.clip_model()
    if ma and mb:
        if ma == mb:
            return Check(True, f"Same CLIP model: {ma}.", **base)
        return Check(False, f"Different CLIP model: {mb} on this server, {ma} on your main server.", **base)
    if confirmed:
        return Check(True, "Same CLIP model, confirmed by you.", **base)
    return Check(False, f"Can't verify the CLIP model: no photo is on both servers, and the settings name "
                        f"{mb or 'no model (Immich default)'} on this server and {ma or 'no model (Immich default)'} on your "
                        "main server. If Immich shows the same model on both, confirm it.",
                 needs_confirm=True, **base)


def conninfo(sv: Server) -> str:
    return db_conninfo(sv.db_host, sv.db_port, sv.db_name, sv.db_user, sv.db_password)


def short(e: Exception) -> str:
    """First line of a driver error: enough to act on, fits a banner."""
    return (str(e).strip().splitlines() or [type(e).__name__])[0][:300]


class MultiDB:
    """The main server's DB plus the others usable in this run, read as one.

    A server that drops out half way is left out from then on (see `failed`)
    instead of failing the run.
    """

    def __init__(self, home: ImmichDB, others: dict[int, ImmichDB] | None = None):
        self.home = home
        self.others = dict(others or {})
        self.failed: dict[int, str] = {}

    def _each(self, fn):
        for sid, db in list(self.others.items()):
            try:
                yield sid, fn(sid, db)
            except psycopg.Error as e:
                log.warning("server %s dropped out of the run: %s", sid, short(e))
                self.failed[sid] = short(e)
                del self.others[sid]

    def tag_asset_ids(self, owner_id: str, tag_id: str, include_descendants: bool) -> set[str]:
        return self.home.tag_asset_ids(owner_id, tag_id, include_descendants)  # tags: main server only

    def locked_assets(self) -> set[str]:
        out = self.home.locked_assets()
        for sid, got in self._each(lambda _, db: db.locked_assets()):
            out |= {make_key(sid, a) for a in got}
        return out

    def videos(self) -> set[str]:
        out = self.home.videos()
        for sid, got in self._each(lambda _, db: db.videos()):
            out |= {make_key(sid, a) for a in got}
        return out

    def users(self) -> dict[int, list[dict]]:
        return dict(self._each(lambda sid, db: [{"id": make_key(sid, u.id), "name": u.name} for u in db.users()]))

    def eligible_embedded_assets(self) -> dict[str, str]:
        out = self.home.eligible_embedded_assets()
        for sid, got in self._each(lambda _, db: db.eligible_embedded_assets()):
            out.update({make_key(sid, a): make_key(sid, o) for a, o in got.items()})
        return out

    def embeddings(self, asset_ids: Iterable[str] | None = None) -> tuple[list[str], np.ndarray]:
        want: dict[int | None, list[str]] = {}
        for k in asset_ids or ():
            sid, uid = split_key(k)
            want.setdefault(sid, []).append(uid)
        ids, mat = self.home.embeddings(None if asset_ids is None else want.get(None, []))
        parts = [mat]
        for sid, (got, m) in self._each(
                lambda sid, db: db.embeddings(None if asset_ids is None else want.get(sid, []))):
            ids += [make_key(sid, a) for a in got]
            parts.append(m)
        parts = [p for p in parts if len(p)] or parts[:1]
        return ids, parts[0] if len(parts) == 1 else np.concatenate(parts)


class Servers:
    """Connections to the other servers: one-off ones for runs and checks,
    small pools for thumbnails."""

    def __init__(self, client: httpx.Client | None = None):
        self._client = client or httpx.Client(timeout=8)
        self._pools: dict[int, Provider] = {}
        self._lock = threading.Lock()

    def provider(self, sv: Server) -> Provider:
        ci = conninfo(sv)
        with self._lock:
            p = self._pools.get(sv.id)
            if p is None or p.conninfo != ci:
                if p:
                    p.close()
                # min_size 0: no background reconnects to a server that's off.
                p = self._pools[sv.id] = Provider(ci, min_size=0, max_size=3, timeout=5)
            return p

    def api(self, sv: Server) -> ImmichAPI | None:
        if not (sv.immich_url and sv.api_key):
            return None
        return ImmichAPI(sv.immich_url, sv.api_key, client=self._client, retries=1)

    def check(self, sv: Server, home: ImmichDB) -> Check:
        try:
            conn = connect(conninfo(sv))
        except psycopg.Error as e:
            return Check(False, f"Can't connect to the database: {short(e)}")
        try:
            return compare_models(home, ImmichDB(conn, discover_schema(conn)), sv.model_confirmed)
        except (SchemaError, psycopg.Error) as e:
            return Check(False, short(e))
        finally:
            conn.close()

    @contextmanager
    def attach(self, s: Session, home: ImmichDB) -> Iterator[tuple[MultiDB, list[str]]]:
        """The main DB plus every enabled server that is reachable and uses the
        same model, and a message for each one left out."""
        conns: list[psycopg.Connection] = []
        others: dict[int, ImmichDB] = {}
        problems: list[str] = []
        try:
            for sv in s.scalars(select(Server).where(Server.enabled).order_by(Server.id)):
                try:
                    conn = connect(conninfo(sv))
                    conns.append(conn)
                    db = ImmichDB(conn, discover_schema(conn))
                    chk = compare_models(home, db, sv.model_confirmed)
                    if chk.ok and self._regenerating(sv):
                        chk.ok, chk.message = False, "Immich is regenerating smart search data there."
                except (SchemaError, psycopg.Error) as e:
                    chk = Check(False, f"Not reachable: {short(e)}")
                sv.last_check = chk.as_dict()
                if chk.ok:
                    others[sv.id] = db
                else:
                    log.warning("server %s skipped: %s", sv.name, chk.message)
                    problems.append(f"server {sv.name} skipped: {chk.message}")
            s.commit()
            yield MultiDB(home, others), problems
        finally:
            for c in conns:
                c.close()

    def _regenerating(self, sv: Server) -> bool:
        api = self.api(sv)
        if api is None:
            return False
        try:
            return bool(api.smart_search_running())
        except (ImmichError, httpx.HTTPError, ValueError):
            return False  # the key may lack job.read; the model check still applies

    def forget(self, server_id: int) -> None:
        with self._lock:
            if p := self._pools.pop(server_id, None):
                p.close()

    def close(self) -> None:
        for sid in list(self._pools):
            self.forget(sid)


def drop_embedded(s: Session, server_id: int) -> None:
    """Forget which of a server's photos were scored. They count as new when it
    comes back, so a tag that ran in the meantime doesn't skip them for good."""
    s.execute(delete(EmbeddedAsset).where(EmbeddedAsset.asset_id.like(f"{server_id}:%")))


def withdraw(s: Session, server_id: int) -> int:
    """Remove a server's pending suggestions (disabled or deleted). They come
    back if it is enabled again. Nothing to undo in Immich: never mirrored."""
    drop_embedded(s, server_id)
    return s.execute(update(Suggestion).where(
        Suggestion.status == "pending", Suggestion.asset_id.like(f"{server_id}:%")).values(status="expired")).rowcount
