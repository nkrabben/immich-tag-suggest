"""App state in SQLite (spec §4). Immich's own database is never written."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    select,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from . import migrate


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)  # stored naive, always UTC


class Base(DeclarativeBase):
    pass


class TrackedTag(Base):
    __tablename__ = "tracked_tag"
    id: Mapped[int] = mapped_column(primary_key=True)
    immich_tag_id: Mapped[str] = mapped_column(String, unique=True)
    suggested_tag_id: Mapped[str | None] = mapped_column(String, nullable=True)
    name: Mapped[str] = mapped_column(String)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    method: Mapped[str] = mapped_column(String, default="auto")  # auto|centroid|logreg
    threshold: Mapped[float | None] = mapped_column(Float, nullable=True)  # None = auto
    max_suggestions_per_run: Mapped[int] = mapped_column(Integer, default=200)
    # Off by default: a parent tag learns only from its own photos (user's choice, 2026-12-20).
    include_descendants: Mapped[bool] = mapped_column(Boolean, default=False)
    # Included in scheduled (nightly) runs. Off: runs only when the user starts one.
    scheduled: Mapped[bool] = mapped_column(Boolean, default=False)
    last_scored_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Positives at the last full pass. Once the tag has grown 25% past this, the
    # next run re-checks old photos too (the model improved; earlier misses may pass now).
    positives_at_full: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_trained_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    positive_count: Mapped[int] = mapped_column(Integer, default=0)
    negative_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String, default="active")  # active|missing_in_immich|untracked (row kept for its decisions)


class EmbeddedAsset(Base):
    __tablename__ = "embedded_asset"
    asset_id: Mapped[str] = mapped_column(String, primary_key=True)
    owner_id: Mapped[str] = mapped_column(String)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class RemoteVideo(Base):
    """Videos on the other servers as of the last run, so Review can mark them
    without connecting there. The main server is asked directly."""

    __tablename__ = "remote_video"
    asset_id: Mapped[str] = mapped_column(String, primary_key=True)


class DiscoveredTag(Base):
    __tablename__ = "discovered_tag"
    immich_tag_id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    photo_count: Mapped[int] = mapped_column(Integer, default=0)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String, default="new")  # new|tracked|ignored


class Suggestion(Base):
    __tablename__ = "suggestion"
    __table_args__ = (
        UniqueConstraint("tracked_tag_id", "asset_id"),
        Index("ix_suggestion_tag_status_score", "tracked_tag_id", "status", "score"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    tracked_tag_id: Mapped[int] = mapped_column(ForeignKey("tracked_tag.id"))
    asset_id: Mapped[str] = mapped_column(String)
    owner_id: Mapped[str] = mapped_column(String)
    writable: Mapped[bool] = mapped_column(Boolean)  # owner_id == tag owner
    score: Mapped[float] = mapped_column(Float)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id"), nullable=True)
    status: Mapped[str] = mapped_column(String, default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # True once a {Tag}/suggested write was requested for this asset, so we
    # know to remove it on accept/reject/expiry.
    mirrored: Mapped[bool] = mapped_column(Boolean, default=False)


class Decision(Base):
    __tablename__ = "decision"
    __table_args__ = (UniqueConstraint("tracked_tag_id", "asset_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    tracked_tag_id: Mapped[int] = mapped_column(ForeignKey("tracked_tag.id"))
    asset_id: Mapped[str] = mapped_column(String)
    label: Mapped[str] = mapped_column(String)  # positive|negative
    source: Mapped[str] = mapped_column(String)  # review|immich_tag
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PendingWrite(Base):
    __tablename__ = "pending_write"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String)  # tag_add|tag_remove
    immich_tag_id: Mapped[str] = mapped_column(String)
    asset_id: Mapped[str] = mapped_column(String, index=True)  # always a tag owner's asset
    action_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)  # action_log.id; None = not by the user
    # For a tag_remove that waits for added tags: the last tag_add it depends on.
    # For that tag_add: the one before it, and so on. Set only by Sort, Mistakes and Copy tags.
    decision_ref: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # queued (dry run)|sending (now; writes.py)|waiting (a removal, until earlier changes to the photo have
    # settled: settle.py)|applied|failed|discarded
    status: Mapped[str] = mapped_column(String, default="queued", index=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error_text: Mapped[str | None] = mapped_column(Text, nullable=True)


UNSENT = ("queued", "waiting")  # decided, but Immich doesn't know yet
UNDERWAY = (*UNSENT, "sending")  # decided, and Immich's database may not show it yet


class WriteCheck(Base):
    """A change Immich accepted, until it is known to have lasted (settle.py)."""

    __tablename__ = "write_check"
    write_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)  # pending_write.id
    kind: Mapped[str] = mapped_column(String)
    immich_tag_id: Mapped[str] = mapped_column(String)
    asset_id: Mapped[str] = mapped_column(String, index=True)
    # When Immich had last read the photo's file, just before this was sent.
    baseline: Mapped[str | None] = mapped_column(String, nullable=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    tries: Mapped[int] = mapped_column(Integer, default=0)  # times sent again


class LostOk(Base):
    """Lost tags: the user says this tag is meant to be gone."""

    __tablename__ = "lost_ok"
    __table_args__ = (UniqueConstraint("asset_id", "immich_tag_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[str] = mapped_column(String)
    immich_tag_id: Mapped[str] = mapped_column(String)


class ActionLog(Base):
    __tablename__ = "action_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    suggestion_ids: Mapped[list] = mapped_column(JSON)
    decision: Mapped[str] = mapped_column(String)
    # writes.log_writes, plus what review.take_back and history.listing read from it
    writes_performed: Mapped[list] = mapped_column(JSON, default=list)
    undone: Mapped[bool] = mapped_column(Boolean, default=False)


class SortAnswer(Base):
    """Sort (sorting.py): what the user chose for a photo in one category."""

    __tablename__ = "sort_answer"
    __table_args__ = (UniqueConstraint("asset_id", "category_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[str] = mapped_column(String)
    category_id: Mapped[str] = mapped_column(String)  # the parent tag's Immich id
    # None = none fits. Of several chosen tags, the first: only "none fits" is ever
    # read back, as Immich and the queue know the tags.
    immich_tag_id: Mapped[str | None] = mapped_column(String, nullable=True)
    write_id: Mapped[int | None] = mapped_column(ForeignKey("pending_write.id"), nullable=True)
    action_id: Mapped[int] = mapped_column(ForeignKey("action_log.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TagKeep(Base):
    """Review → Mistakes: the user says this tag is right, so don't ask again."""

    __tablename__ = "tag_keep"
    __table_args__ = (UniqueConstraint("asset_id", "immich_tag_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[str] = mapped_column(String)
    immich_tag_id: Mapped[str] = mapped_column(String)
    action_id: Mapped[int] = mapped_column(ForeignKey("action_log.id"))


class SimilarOk(Base):
    """Copy tags → Similar shots: these photos may differ in their tags."""

    __tablename__ = "similar_ok"
    id: Mapped[int] = mapped_column(primary_key=True)
    # Hash of the photos and their tags, so a later change of either asks again.
    key: Mapped[str] = mapped_column(String, index=True)
    action_id: Mapped[int] = mapped_column(ForeignKey("action_log.id"))


class Run(Base):
    __tablename__ = "run"
    id: Mapped[int] = mapped_column(primary_key=True)
    trigger: Mapped[str] = mapped_column(String)  # schedule|manual
    full: Mapped[bool] = mapped_column(Boolean, default=False)
    # Tags this run scores; None = all enabled tags.
    tag_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String, default="running")
    assets_scanned: Mapped[int] = mapped_column(Integer, default=0)
    suggestions_created: Mapped[int] = mapped_column(Integer, default=0)
    error_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    clip_dim: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model_fingerprint: Mapped[str | None] = mapped_column(String, nullable=True)
    immich_version: Mapped[str | None] = mapped_column(String, nullable=True)


class RunTagStat(Base):
    __tablename__ = "run_tag_stat"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id"), index=True)
    tracked_tag_id: Mapped[int] = mapped_column(ForeignKey("tracked_tag.id"))
    method: Mapped[str | None] = mapped_column(String, nullable=True)
    positives: Mapped[int] = mapped_column(Integer, default=0)
    negatives: Mapped[int] = mapped_column(Integer, default=0)
    scored: Mapped[int] = mapped_column(Integer, default=0)
    suggested: Mapped[int] = mapped_column(Integer, default=0)
    threshold_used: Mapped[float | None] = mapped_column(Float, nullable=True)
    cv_recall: Mapped[float | None] = mapped_column(Float, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    full_pass: Mapped[bool] = mapped_column(Boolean, default=False)  # re-checked old photos too
    capped: Mapped[bool] = mapped_column(Boolean, default=False)  # hit max_suggestions_per_run
    error_text: Mapped[str | None] = mapped_column(Text, nullable=True)


class Server(Base):
    """Another Immich server whose photos are searched too (read-only). The main
    server, with the tags, is not in this table: it's Settings → Connection."""

    __tablename__ = "server"
    # Ids prefix this server's asset ids everywhere (servers.py), so a deleted
    # server's id must never be handed out again.
    __table_args__ = {"sqlite_autoincrement": True}
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String, unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    db_host: Mapped[str] = mapped_column(String)
    db_port: Mapped[int] = mapped_column(Integer, default=5432)
    db_name: Mapped[str] = mapped_column(String, default="immich")
    db_user: Mapped[str] = mapped_column(String, default="tag_suggester")
    db_password: Mapped[str] = mapped_column(String, default="")
    # Optional: "open in Immich" links, and thumbnails through the API when
    # that server's thumbs folder isn't mounted here.
    public_url: Mapped[str] = mapped_column(String, default="")
    immich_url: Mapped[str] = mapped_column(String, default="")
    api_key: Mapped[str] = mapped_column(String, default="")
    media_path: Mapped[str] = mapped_column(String, default="")
    # The user vouches for the CLIP model when it can't be checked.
    model_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    last_check: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # servers.Check as a dict
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Setting(Base):
    __tablename__ = "setting"
    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(Text)  # JSON-encoded


DEFAULT_SETTINGS: dict[str, Any] = {
    "schedule_cron": "0 3 * * *",
    "timezone": None,  # None = the container's TZ
    "connection": {},  # overrides for config.EDITABLE; holds secrets, never in a response
    "password_hash": None,  # login password set in the app
    # Immich writes tags to XMP sidecars, so /suggested would leak into
    # sidecars and exports. Off unless the user turns it on (spec §3).
    "show_suggested_in_immich": False,
    "auto_track_min_photos": None,  # None = off
    # Photos with any of these tags (or their child tags) are skipped: not
    # suggested, not sorted, not counted in coverage or mistakes.
    # [{"id": immich_tag_id, "name": ...}]; names refreshed each run.
    "exclude_tags": [],
    "skip_locked": False,  # likewise for photos in the locked folder
    # Sort: photos with tag_id get a tag from each category (a parent tag), or
    # several from those in multi_ids. untag: then tag_id itself is removed.
    "sort": {"tag_id": None, "category_ids": [], "multi_ids": [], "untag": True},
    "mistakes": None,  # {category: possible mistakes when last checked}, for Home
    "similar": None,  # similar shots tagged differently, when last checked, for Home
    "without_videos": [],  # tracked tags that have had a full pass since videos stopped being examples
    "backup_keep": 14,  # daily snapshots of this database (backup.py); 0 = none
    "backup_error": None,  # why the last one failed
    "dry_run": True,
    "model_fingerprint": None,
    "fingerprint_asset_ids": [],
    "banner_model_changed_at": None,
}


def make_engine(path: Path | str) -> Engine:
    url = "sqlite://" if str(path) == ":memory:" else f"sqlite:///{path}"
    kw: dict[str, Any] = {"connect_args": {"check_same_thread": False}}
    if str(path) == ":memory:":
        from sqlalchemy.pool import StaticPool

        kw["poolclass"] = StaticPool
    engine = create_engine(url, **kw)

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")  # UI reads while a run writes
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    existed = str(path) != ":memory:" and migrate.upgrade(Path(path))
    Base.metadata.create_all(engine)
    if not existed:
        with engine.begin() as c:
            c.exec_driver_sql(f"PRAGMA user_version = {len(migrate.STEPS)}")
    if str(path) != ":memory:":
        Path(path).chmod(0o600)  # may hold an API key and DB passwords
    return engine


def close_interrupted_runs(s: Session) -> int:
    """At startup nothing can be running: the app stopped in the middle of these."""
    return s.execute(update(Run).where(Run.status == "running").values(
        status="failed", finished_at=utcnow(), error_text="Interrupted: the app stopped during this run.")).rowcount


class Sessions(sessionmaker[Session]):
    @contextmanager
    def begin(self) -> Iterator[Session]:  # type: ignore[override]
        """Commits at the end, rolls back on an error. Unlike SQLAlchemy's own, it
        lets Writer commit in between: what is sent to Immich must be on record first."""
        with self() as s:
            try:
                yield s
                s.commit()
            except BaseException:
                s.rollback()
                raise


def session_factory(engine: Engine) -> Sessions:
    return Sessions(engine, expire_on_commit=False)


def get_setting(s: Session, key: str) -> Any:
    row = s.get(Setting, key)
    return json.loads(row.value) if row else DEFAULT_SETTINGS.get(key)


def set_setting(s: Session, key: str, value: Any) -> None:
    row = s.get(Setting, key)
    if row:
        row.value = json.dumps(value)
    else:
        s.add(Setting(key=key, value=json.dumps(value)))


def all_settings(s: Session) -> dict[str, Any]:
    out = dict(DEFAULT_SETTINGS)
    for row in s.scalars(select(Setting)):
        out[row.key] = json.loads(row.value)
    return out
