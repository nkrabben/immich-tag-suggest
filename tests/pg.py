"""Throwaway Postgres + a synthetic Immich-shaped library (spec §11).

The build box has no Docker and no real Immich, so tests start their own
cluster (initdb in a temp dir, unix socket only, no TCP) and create
databases shaped like Immich's: the current singular schema with a
visibility enum and a closure table, or the legacy plural one with
isVisible/isArchived and no closure table.

The app connects as a role that only has pg_read_all_data, as in
production, so any accidental write fails loudly.
"""

from __future__ import annotations

import os
import random
import shutil
import socket
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import psycopg
from pgvector.psycopg import register_vector
from psycopg import sql

READONLY_ROLE = "tag_suggester"


def pg_bindir() -> Path | None:
    try:
        out = subprocess.run(["pg_config", "--bindir"], capture_output=True, text=True, check=True).stdout.strip()
        if (Path(out) / "initdb").exists():
            return Path(out)
    except (OSError, subprocess.CalledProcessError):
        pass
    found = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"))
    return found[-1].parent if found else None


def _free_port() -> int:
    # Only names the socket file (.s.PGSQL.<port>); nothing listens on TCP.
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class PgServer:
    def __init__(self, bindir: Path):
        self.bindir = bindir
        # Short path: unix socket paths are limited to ~107 bytes.
        self.root = Path(tempfile.mkdtemp(prefix="tagger-pg-"))
        self.data = self.root / "data"
        self.sock = self.root
        self.port = _free_port()
        self.user = os.environ.get("USER") or "postgres"

    def start(self) -> None:
        subprocess.run(
            [self.bindir / "initdb", "-D", self.data, "-U", self.user, "--auth=trust", "-E", "UTF8", "--no-sync"],
            check=True, capture_output=True,
        )
        opts = f"-k {self.sock} -p {self.port} -c listen_addresses='' -c fsync=off"
        subprocess.run(
            [self.bindir / "pg_ctl", "-D", self.data, "-o", opts, "-l", self.root / "log", "-w", "start"],
            check=True, capture_output=True,
        )
        with self.connect("postgres") as c:
            c.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(READONLY_ROLE)))
            c.execute(sql.SQL("GRANT pg_read_all_data TO {}").format(sql.Identifier(READONLY_ROLE)))

    def stop(self) -> None:
        subprocess.run([self.bindir / "pg_ctl", "-D", self.data, "-m", "immediate", "stop"], capture_output=True)
        shutil.rmtree(self.root, ignore_errors=True)

    def connect(self, dbname: str) -> psycopg.Connection:
        """Superuser connection (fixture setup only)."""
        return psycopg.connect(host=str(self.sock), port=self.port, user=self.user, dbname=dbname, autocommit=True)

    def env(self, dbname: str) -> dict[str, str]:
        """config.load() env for the app's read-only role."""
        return {"DB_HOST": str(self.sock), "DB_PORT": str(self.port), "DB_NAME": dbname,
                "DB_USER": READONLY_ROLE, "DB_PASSWORD": ""}

    def create_db(self, name: str) -> None:
        with self.connect("postgres") as c:
            c.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))
            c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


# ---- schema -------------------------------------------------------------------

CURRENT_DDL = """
CREATE TYPE asset_visibility_enum AS ENUM ('archive', 'timeline', 'hidden', 'locked');
CREATE TABLE "user" (id uuid PRIMARY KEY, name varchar NOT NULL, email varchar NOT NULL,
                     "deletedAt" timestamptz);
CREATE TABLE asset (id uuid PRIMARY KEY, "ownerId" uuid NOT NULL REFERENCES "user"(id),
                    "createdAt" timestamptz NOT NULL, "fileCreatedAt" timestamptz NOT NULL,
                    "deletedAt" timestamptz, "originalPath" text NOT NULL,
                    checksum bytea, "libraryId" uuid,
                    visibility asset_visibility_enum NOT NULL DEFAULT 'timeline',
                    type varchar NOT NULL DEFAULT 'IMAGE');
CREATE TABLE tag (id uuid PRIMARY KEY, "userId" uuid NOT NULL REFERENCES "user"(id),
                  value varchar NOT NULL, "parentId" uuid REFERENCES tag(id));
CREATE TABLE tag_asset ("assetsId" uuid NOT NULL REFERENCES asset(id), "tagsId" uuid NOT NULL REFERENCES tag(id),
                        PRIMARY KEY ("assetsId", "tagsId"));
CREATE TABLE tag_closure (id_ancestor uuid NOT NULL, id_descendant uuid NOT NULL);
CREATE TABLE smart_search ("assetId" uuid PRIMARY KEY REFERENCES asset(id), embedding vector({dim}) NOT NULL);
CREATE TABLE asset_file (id uuid PRIMARY KEY, "assetId" uuid NOT NULL REFERENCES asset(id),
                         type varchar NOT NULL, path text NOT NULL);
CREATE TABLE system_metadata (key varchar PRIMARY KEY, value jsonb NOT NULL);
"""

LEGACY_DDL = """
CREATE TABLE users (id uuid PRIMARY KEY, name varchar NOT NULL, email varchar NOT NULL, "deletedAt" timestamptz);
CREATE TABLE assets (id uuid PRIMARY KEY, "ownerId" uuid NOT NULL REFERENCES users(id),
                     "createdAt" timestamptz NOT NULL, "fileCreatedAt" timestamptz NOT NULL,
                     "deletedAt" timestamptz, "originalPath" text NOT NULL,
                     "isVisible" boolean NOT NULL DEFAULT true, "isArchived" boolean NOT NULL DEFAULT false);
CREATE TABLE tags (id uuid PRIMARY KEY, "userId" uuid NOT NULL REFERENCES users(id),
                   value varchar NOT NULL, "parentId" uuid REFERENCES tags(id));
CREATE TABLE tags_assets ("assetsId" uuid NOT NULL REFERENCES assets(id), "tagsId" uuid NOT NULL REFERENCES tags(id),
                          PRIMARY KEY ("assetsId", "tagsId"));
CREATE TABLE smart_search ("assetId" uuid PRIMARY KEY REFERENCES assets(id), embedding vector({dim}) NOT NULL);
CREATE TABLE asset_files (id uuid PRIMARY KEY, "assetId" uuid NOT NULL REFERENCES assets(id),
                          type varchar NOT NULL, path text NOT NULL);
"""


# ---- library builder ------------------------------------------------------------

@dataclass
class Asset:
    id: str
    owner: str
    vec: np.ndarray | None  # None = no embedding yet
    visibility: str = "timeline"  # timeline|archive|locked|hidden
    trashed: bool = False
    video: bool = False
    created: datetime = field(default_factory=lambda: datetime(2024, 1, 1, tzinfo=UTC))


@dataclass
class Tag:
    id: str
    user: str
    value: str
    parent: str | None


class Library:
    """In-memory description of an Immich library, loaded into a database."""

    def __init__(self, dim: int, seed: int = 0):
        self.dim = dim
        self._rnd = random.Random(seed)
        self.users: dict[str, tuple[str, bool]] = {}  # id -> (name, deleted)
        self.assets: dict[str, Asset] = {}
        self.tags: dict[str, Tag] = {}
        self.tag_assets: set[tuple[str, str]] = set()  # (asset, tag)

    def _uuid(self) -> str:
        return str(uuid.UUID(int=self._rnd.getrandbits(128), version=4))

    def user(self, name: str, deleted: bool = False, id: str | None = None) -> str:
        uid = id or self._uuid()
        self.users[uid] = (name, deleted)
        return uid

    def asset(self, owner: str, vec: np.ndarray | None, **kw) -> str:
        aid = self._uuid()
        self.assets[aid] = Asset(aid, owner, vec, **kw)
        return aid

    def tag(self, user: str, value: str, parent: str | None = None) -> str:
        tid = self._uuid()
        self.tags[tid] = Tag(tid, user, value, parent)
        return tid

    def tag_with(self, tag_id: str, asset_ids) -> None:
        for a in asset_ids:
            self.tag_assets.add((a, tag_id))

    def _closure(self) -> list[tuple[str, str]]:
        out = []
        for t in self.tags.values():
            cur: str | None = t.id
            while cur:  # every ancestor (incl. itself) → t
                out.append((cur, t.id))
                cur = self.tags[cur].parent
        return out

    def load(self, conn: psycopg.Connection, legacy: bool = False) -> None:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        register_vector(conn)
        conn.execute((LEGACY_DDL if legacy else CURRENT_DDL).format(dim=self.dim))
        T = (lambda cur, old: old) if legacy else (lambda cur, old: cur)
        with conn.cursor() as cur:
            cur.executemany(
                sql.SQL('INSERT INTO {} (id, name, email, "deletedAt") VALUES (%s, %s, %s, %s)').format(
                    sql.Identifier(T("user", "users"))),
                [(u, n, f"{n.lower()}@example.test", datetime(2025, 1, 1, tzinfo=UTC) if d else None)
                 for u, (n, d) in self.users.items()],
            )
            rows = []
            for a in self.assets.values():
                deleted = a.created + timedelta(days=1) if a.trashed else None
                path = f"/usr/src/app/upload/library/{a.owner}/{a.id}.jpg"
                if legacy:
                    rows.append((a.id, a.owner, a.created, a.created, deleted, path,
                                 a.visibility != "hidden", a.visibility == "archive"))
                else:
                    rows.append((a.id, a.owner, a.created, a.created, deleted, path, a.visibility))
            cols = '"isVisible", "isArchived"' if legacy else "visibility"
            ph = "%s, %s" if legacy else "%s"
            cur.executemany(
                sql.SQL('INSERT INTO {} (id, "ownerId", "createdAt", "fileCreatedAt", "deletedAt", "originalPath", '
                        + cols + ") VALUES (%s, %s, %s, %s, %s, %s, " + ph + ")").format(
                    sql.Identifier(T("asset", "assets"))),
                rows,
            )
            if not legacy:
                cur.execute("UPDATE asset SET type = 'VIDEO' WHERE id = ANY(%s::uuid[])", ([a.id for a in self.assets.values() if a.video],))
            # Parents before children so the parentId FK holds.
            ordered, done = [], set()
            while len(ordered) < len(self.tags):
                for t in self.tags.values():
                    if t.id not in done and (t.parent is None or t.parent in done):
                        ordered.append(t)
                        done.add(t.id)
            cur.executemany(
                sql.SQL('INSERT INTO {} (id, "userId", value, "parentId") VALUES (%s, %s, %s, %s)').format(
                    sql.Identifier(T("tag", "tags"))),
                [(t.id, t.user, t.value, t.parent) for t in ordered],
            )
            cur.executemany(
                sql.SQL('INSERT INTO {} ("assetsId", "tagsId") VALUES (%s, %s)').format(
                    sql.Identifier(T("tag_asset", "tags_assets"))),
                sorted(self.tag_assets),
            )
            if not legacy:
                cur.executemany("INSERT INTO tag_closure VALUES (%s, %s)", self._closure())
            cur.executemany(
                'INSERT INTO smart_search ("assetId", embedding) VALUES (%s, %s)',
                [(a.id, a.vec) for a in self.assets.values() if a.vec is not None],
            )
            files = []
            for a in self.assets.values():
                for kind in ("thumbnail", "preview"):
                    files.append((self._uuid(), a.id, kind,
                                  f"/usr/src/app/upload/thumbs/{a.owner}/{a.id[:2]}/{a.id}-{kind}.webp"))
            cur.executemany(
                sql.SQL('INSERT INTO {} (id, "assetId", type, path) VALUES (%s, %s, %s, %s)').format(
                    sql.Identifier(T("asset_file", "asset_files"))),
                files,
            )
