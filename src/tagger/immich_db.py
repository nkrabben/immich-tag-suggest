"""Read-only access to Immich's Postgres. ALL SQL against Immich lives here.

The connection is read-only twice over: the role has default_transaction_
read_only=on, and config.db_conninfo sets it again per session. Nothing in
this module issues INSERT/UPDATE/DELETE.

Eligibility (spec §3 "Visibility rules"), applied to every asset read:
- not trashed (deletedAt IS NULL)
- not hidden (visibility <> 'hidden', or legacy isVisible = true)
- owner not deleted
Archive and locked are deliberately included.

Tag reads are always filtered to the tag owner's userId: other users' tags
are never read (spec §3 "Tag owner and other users").
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field

import numpy as np
import psycopg
from pgvector.psycopg import register_vector
from psycopg import sql

log = logging.getLogger(__name__)

SUGGESTED_SUFFIX = "/suggested"
BATCH = 10_000


class SchemaError(RuntimeError):
    """Immich's schema doesn't match what this app knows how to read."""


# Logical table → candidate physical names, newest first. Immich moved from
# plural to singular table names in 1.13x.
TABLE_CANDIDATES = {
    "asset": ["asset", "assets"],
    "user": ["user", "users"],
    "tag": ["tag", "tags"],
    "tag_asset": ["tag_asset", "tags_assets"],
    "tag_closure": ["tag_closure", "tags_closure"],
    "smart_search": ["smart_search"],
    "asset_file": ["asset_file", "asset_files"],
    "system_metadata": ["system_metadata"],
    "asset_exif": ["asset_exif"],
    "asset_job_status": ["asset_job_status"],
}

# Logical column → candidate physical names. First match wins.
COLUMN_CANDIDATES = {
    "asset": {
        "id": ["id"],
        "owner_id": ["ownerId"],
        "created_at": ["createdAt"],
        "file_created_at": ["fileCreatedAt"],
        # When it was taken, by the clock where it was taken.
        "taken_at": ["localDateTime", "fileCreatedAt"],
        "deleted_at": ["deletedAt"],
        "original_path": ["originalPath"],
        "checksum": ["checksum"],
        "library_id": ["libraryId"],
        "type": ["type"],
    },
    "user": {"id": ["id"], "name": ["name"], "email": ["email"], "deleted_at": ["deletedAt"]},
    "tag": {"id": ["id"], "user_id": ["userId"], "value": ["value"], "parent_id": ["parentId"]},
    "tag_asset": {"asset_id": ["assetsId", "assetId"], "tag_id": ["tagsId", "tagId"]},
    "tag_closure": {"ancestor": ["id_ancestor"], "descendant": ["id_descendant"]},
    "smart_search": {"asset_id": ["assetId"], "embedding": ["embedding"]},
    "asset_file": {"asset_id": ["assetId"], "type": ["type"], "path": ["path"]},
    "system_metadata": {"key": ["key"], "value": ["value"]},
    "asset_exif": {"asset_id": ["assetId"], "locked": ["lockedProperties"]},
    "asset_job_status": {"asset_id": ["assetId"], "read_at": ["metadataExtractedAt"]},
}
OPTIONAL_TABLES = {"tag_closure", "system_metadata", "asset_exif", "asset_job_status"}
# Only used to check that two servers run the same CLIP model; type: to know videos.
OPTIONAL_COLUMNS = {("asset", "checksum"), ("asset", "library_id"), ("asset", "type"),
                    ("system_metadata", "key"), ("system_metadata", "value"),
                    # To see when a tag change has settled (settle.py).
                    ("asset_exif", "asset_id"), ("asset_exif", "locked"),
                    ("asset_job_status", "asset_id"), ("asset_job_status", "read_at")}


@dataclass
class Schema:
    tables: dict[str, str]
    cols: dict[str, dict[str, str]]
    visibility_mode: str  # "enum" (visibility column) or "legacy" (isVisible/isArchived)
    dim: int
    warnings: list[str] = field(default_factory=list)

    def t(self, logical: str) -> sql.Identifier:
        return sql.Identifier(self.tables[logical])

    def c(self, logical_table: str, logical_col: str, alias: str | None = None) -> sql.Composable:
        col = sql.Identifier(self.cols[logical_table][logical_col])
        return sql.SQL("{}.{}").format(sql.Identifier(alias), col) if alias else col


@dataclass
class ImmichUser:
    id: str
    name: str
    email: str


@dataclass
class ImmichTag:
    id: str
    value: str  # full path, e.g. "Animals/Dog"
    parent_id: str | None
    photo_count: int


def _np(v) -> np.ndarray:
    """pgvector >= 0.4 loads Vector objects; older versions load ndarrays."""
    return v.to_numpy() if hasattr(v, "to_numpy") else np.asarray(v, dtype=np.float32)


def connect(conninfo: str) -> psycopg.Connection:
    conn = psycopg.connect(conninfo, autocommit=True)
    register_vector(conn)
    return conn


def discover_schema(conn: psycopg.Connection) -> Schema:
    """Map logical tables/columns to what this Immich version calls them."""
    rows = conn.execute(
        """SELECT table_name, column_name FROM information_schema.columns
           WHERE table_schema = current_schema()"""
    ).fetchall()
    have: dict[str, set[str]] = {}
    for t, c in rows:
        have.setdefault(t, set()).add(c)

    missing: list[str] = []
    tables: dict[str, str] = {}
    cols: dict[str, dict[str, str]] = {}
    for logical, candidates in TABLE_CANDIDATES.items():
        found = next((t for t in candidates if t in have), None)
        if not found:
            if logical not in OPTIONAL_TABLES:
                missing.append(f"table {logical!r} (looked for {', '.join(candidates)})")
            continue
        tables[logical] = found
        cols[logical] = {}
        for lc, cands in COLUMN_CANDIDATES[logical].items():
            pc = next((c for c in cands if c in have[found]), None)
            if pc is None and (logical, lc) in OPTIONAL_COLUMNS:
                continue
            if pc is None:
                missing.append(f"column {found}.{'/'.join(cands)}")
            else:
                cols[logical][lc] = pc

    warnings: list[str] = []
    asset_cols = have.get(tables.get("asset", ""), set())
    if "visibility" in asset_cols:
        mode = "enum"
    elif "isVisible" in asset_cols:
        mode = "legacy"
        warnings.append("legacy asset schema (isVisible/isArchived); no locked folder")
    else:
        mode = ""
        if "asset" in tables:
            missing.append(f"column {tables['asset']}.visibility (or legacy isVisible)")
    if "tag_closure" not in tables and "tag" in tables:
        warnings.append("no tag closure table; using parentId recursion for descendants")

    if missing:
        raise SchemaError("Immich schema not recognised. Missing: " + "; ".join(missing))

    dim = _embedding_dim(conn, tables["smart_search"], cols["smart_search"]["embedding"])
    return Schema(tables, cols, mode, dim, warnings)


def _embedding_dim(conn: psycopg.Connection, table: str, col: str) -> int:
    # For pgvector, atttypmod holds the declared dimension.
    row = conn.execute(
        """SELECT a.atttypmod FROM pg_attribute a
           JOIN pg_class c ON c.oid = a.attrelid
           WHERE c.relname = %s AND a.attname = %s
             AND c.relnamespace = current_schema()::regnamespace""",
        (table, col),
    ).fetchone()
    if row and row[0] and row[0] > 0:
        return int(row[0])
    q = sql.SQL("SELECT {} FROM {} LIMIT 1").format(sql.Identifier(col), sql.Identifier(table))
    r = conn.execute(q).fetchone()
    if r is None:
        return 0
    return len(r[0])


class ImmichDB:
    def __init__(self, conn: psycopg.Connection, schema: Schema):
        self.conn = conn
        self.s = schema

    # ---- shared SQL fragments -------------------------------------------------

    def _eligible(self, a: str = "a", u: str = "u") -> sql.Composable:
        """WHERE-clause fragment for eligible assets; needs asset a JOIN user u."""
        s = self.s
        if s.visibility_mode == "enum":
            vis = sql.SQL("{}.visibility::text <> 'hidden'").format(sql.Identifier(a))
        else:
            vis = sql.SQL('{}."isVisible" = true').format(sql.Identifier(a))
        return sql.SQL("{} IS NULL AND {} IS NULL AND {}").format(
            s.c("asset", "deleted_at", a), s.c("user", "deleted_at", u), vis
        )

    def _asset_join_user(self, a: str = "a", u: str = "u") -> sql.Composable:
        s = self.s
        return sql.SQL("{} {} JOIN {} {} ON {} = {}").format(
            s.t("asset"), sql.Identifier(a), s.t("user"), sql.Identifier(u),
            s.c("user", "id", u), s.c("asset", "owner_id", a),
        )

    # ---- users & tags ---------------------------------------------------------

    def users(self) -> list[ImmichUser]:
        s = self.s
        q = sql.SQL("SELECT {id}::text, {name}, {email} FROM {t} WHERE {deleted} IS NULL ORDER BY {name}").format(
            id=s.c("user", "id"), name=s.c("user", "name"), email=s.c("user", "email"),
            t=s.t("user"), deleted=s.c("user", "deleted_at"),
        )
        return [ImmichUser(*r) for r in self.conn.execute(q)]

    def owner_tags(self, owner_id: str) -> list[ImmichTag]:
        """The tag owner's tags (never other users'), minus */suggested, with
        a count of eligible photos directly tagged."""
        s = self.s
        q = sql.SQL(
            """SELECT t.{tid}::text, t.{val}, t.{par}::text,
                      (SELECT count(*) FROM {ta} ta
                         JOIN {asset_user} ON {a_id} = ta.{ta_asset}
                        WHERE ta.{ta_tag} = t.{tid} AND {elig}) AS n
                 FROM {tag} t
                WHERE t.{uid} = %(owner)s AND t.{val} NOT LIKE %(suffix)s
                ORDER BY t.{val}"""
        ).format(
            tid=sql.Identifier(s.cols["tag"]["id"]), val=sql.Identifier(s.cols["tag"]["value"]),
            par=sql.Identifier(s.cols["tag"]["parent_id"]), uid=sql.Identifier(s.cols["tag"]["user_id"]),
            tag=s.t("tag"), ta=s.t("tag_asset"),
            ta_asset=sql.Identifier(s.cols["tag_asset"]["asset_id"]),
            ta_tag=sql.Identifier(s.cols["tag_asset"]["tag_id"]),
            asset_user=self._asset_join_user(), a_id=s.c("asset", "id", "a"), elig=self._eligible(),
        )
        rows = self.conn.execute(q, {"owner": owner_id, "suffix": "%" + SUGGESTED_SUFFIX}).fetchall()
        return [ImmichTag(*r) for r in rows]

    def all_tags(self, owner_id: str) -> list[tuple[str, str, str | None]]:
        """(id, full name, parent) of every tag of the owner's, */suggested included."""
        s = self.s
        q = sql.SQL("SELECT {id}::text, {val}, {par}::text FROM {t} WHERE {uid} = %(owner)s").format(
            id=s.c("tag", "id"), val=s.c("tag", "value"), par=s.c("tag", "parent_id"), t=s.t("tag"), uid=s.c("tag", "user_id"))
        return self.conn.execute(q, {"owner": owner_id}).fetchall()

    def all_links(self, tag_ids: Sequence[str]) -> list[tuple[str, str]]:
        """(tag_id, asset_id) for every photo with these tags, trashed and hidden ones too."""
        s = self.s
        q = sql.SQL("SELECT {tag}::text, {asset}::text FROM {ta} WHERE {tag} = ANY(%(tags)s)").format(
            tag=s.c("tag_asset", "tag_id"), asset=s.c("tag_asset", "asset_id"), ta=s.t("tag_asset"))
        return self.conn.execute(q, {"tags": [uuid.UUID(t) for t in tag_ids]}).fetchall()

    @property
    def can_settle(self) -> bool:
        """Whether this Immich shows when it is done with a photo's file."""
        c = self.s.cols
        return len(c.get("asset_exif", ())) == 2 and len(c.get("asset_job_status", ())) == 2

    def settle_state(self, asset_ids: Iterable[str]) -> dict[str, tuple[str | None, bool]]:
        """asset -> (when Immich last read its file, whether a tag change still has to be written to it)."""
        s = self.s
        q = sql.SQL("""SELECT a.{id}::text, j.{read}::text, COALESCE('tags' = ANY(e.{locked}::text[]), false)
                         FROM {asset} a LEFT JOIN {j} j ON j.{jid} = a.{id} LEFT JOIN {e} e ON e.{eid} = a.{id}
                        WHERE a.{id} = ANY(%(ids)s)""").format(
            id=s.c("asset", "id"), asset=s.t("asset"), j=s.t("asset_job_status"), e=s.t("asset_exif"),
            read=s.c("asset_job_status", "read_at"), jid=s.c("asset_job_status", "asset_id"),
            locked=s.c("asset_exif", "locked"), eid=s.c("asset_exif", "asset_id"))
        return {a: (at, busy) for a, at, busy in self.conn.execute(q, {"ids": [uuid.UUID(a) for a in asset_ids]})}

    def links_among(self, tag_ids: Iterable[str], asset_ids: Iterable[str]) -> set[tuple[str, str]]:
        """Which of these (tag, asset) pairs exist, whatever state the photo is in."""
        s = self.s
        q = sql.SQL("SELECT {tag}::text, {asset}::text FROM {ta} WHERE {tag} = ANY(%(t)s) AND {asset} = ANY(%(a)s)").format(
            tag=s.c("tag_asset", "tag_id"), asset=s.c("tag_asset", "asset_id"), ta=s.t("tag_asset"))
        return set(self.conn.execute(q, {"t": [uuid.UUID(t) for t in tag_ids], "a": [uuid.UUID(a) for a in asset_ids]}))

    def unused_tags(self, owner_id: str) -> set[str]:
        """The owner's tags that are on no photo at all, and have none inside
        that are. Unlike photo_count this looks at everything: trashed and hidden
        photos, and */suggested tags. Deleting a tag in Immich deletes the ones inside."""
        s = self.s
        q = sql.SQL(
            """SELECT t.{tid}::text, t.{par}::text, EXISTS (SELECT 1 FROM {ta} ta WHERE ta.{ta_tag} = t.{tid})
                 FROM {tag} t WHERE t.{uid} = %(owner)s"""
        ).format(
            tid=sql.Identifier(s.cols["tag"]["id"]), par=sql.Identifier(s.cols["tag"]["parent_id"]),
            uid=sql.Identifier(s.cols["tag"]["user_id"]), tag=s.t("tag"), ta=s.t("tag_asset"),
            ta_tag=sql.Identifier(s.cols["tag_asset"]["tag_id"]),
        )
        rows = self.conn.execute(q, {"owner": owner_id}).fetchall()
        parent = {t: p for t, p, _ in rows}
        used: set[str] = set()
        for t, _, on_photo in rows:
            cur: str | None = t if on_photo else None
            while cur in parent and cur not in used:
                used.add(cur)
                cur = parent[cur]
        return parent.keys() - used

    def tag_asset_ids(self, owner_id: str, tag_id: str, include_descendants: bool) -> set[str]:
        """Eligible assets (any owner) carrying the tag owner's tag, or any of
        its descendants. Tags named */suggested are never followed."""
        s = self.s
        ta_asset = sql.Identifier(s.cols["tag_asset"]["asset_id"])
        ta_tag = sql.Identifier(s.cols["tag_asset"]["tag_id"])
        tid = sql.Identifier(s.cols["tag"]["id"])
        val = sql.Identifier(s.cols["tag"]["value"])
        uid = sql.Identifier(s.cols["tag"]["user_id"])
        par = sql.Identifier(s.cols["tag"]["parent_id"])

        if not include_descendants:
            tags_cte = sql.SQL("SELECT t.{tid} AS id FROM {tag} t WHERE t.{tid} = %(tag)s").format(
                tid=tid, tag=s.t("tag")
            )
        elif "tag_closure" in s.tables:
            tags_cte = sql.SQL(
                "SELECT c.{desc} AS id FROM {clo} c WHERE c.{anc} = %(tag)s"
            ).format(
                desc=sql.Identifier(s.cols["tag_closure"]["descendant"]),
                anc=sql.Identifier(s.cols["tag_closure"]["ancestor"]),
                clo=s.t("tag_closure"),
            )
        else:
            tags_cte = sql.SQL(
                """WITH RECURSIVE d(id) AS (
                     SELECT t.{tid} FROM {tag} t WHERE t.{tid} = %(tag)s
                     UNION SELECT t.{tid} FROM {tag} t JOIN d ON t.{par} = d.id)
                   SELECT id FROM d"""
            ).format(tid=tid, tag=s.t("tag"), par=par)

        q = sql.SQL(
            """WITH wanted AS ({tags_cte})
               SELECT DISTINCT {a_id}::text
                 FROM wanted w
                 JOIN {tag} t ON t.{tid} = w.id
                 JOIN {ta} ta ON ta.{ta_tag} = t.{tid}
                 JOIN {asset_user} ON {a_id} = ta.{ta_asset}
                WHERE t.{uid} = %(owner)s
                  AND t.{val} NOT LIKE %(suffix)s
                  AND {elig}"""
        ).format(
            tags_cte=tags_cte, tag=s.t("tag"), tid=tid, ta=s.t("tag_asset"), ta_tag=ta_tag,
            ta_asset=ta_asset, asset_user=self._asset_join_user(), a_id=s.c("asset", "id", "a"),
            uid=uid, val=val, elig=self._eligible(),
        )
        rows = self.conn.execute(
            q, {"tag": tag_id, "owner": owner_id, "suffix": "%" + SUGGESTED_SUFFIX}
        ).fetchall()
        return {r[0] for r in rows}

    def tag_links(self, owner_id: str, tag_ids: Sequence[str]) -> list[tuple[str, str]]:
        """(tag_id, asset_id) for eligible assets directly carrying these tags of the owner's."""
        if not tag_ids:
            return []
        s = self.s
        q = sql.SQL(
            """SELECT t.{tid}::text, {a_id}::text
                 FROM {tag} t JOIN {ta} ta ON ta.{ta_tag} = t.{tid}
                 JOIN {asset_user} ON {a_id} = ta.{ta_asset}
                WHERE t.{tid} = ANY(%(tags)s) AND t.{uid} = %(owner)s AND {elig}"""
        ).format(
            tid=sql.Identifier(s.cols["tag"]["id"]), uid=sql.Identifier(s.cols["tag"]["user_id"]),
            tag=s.t("tag"), ta=s.t("tag_asset"),
            ta_tag=sql.Identifier(s.cols["tag_asset"]["tag_id"]),
            ta_asset=sql.Identifier(s.cols["tag_asset"]["asset_id"]),
            asset_user=self._asset_join_user(), a_id=s.c("asset", "id", "a"), elig=self._eligible(),
        )
        return self.conn.execute(q, {"tags": [uuid.UUID(t) for t in tag_ids], "owner": owner_id}).fetchall()

    def locked_assets(self) -> set[str]:
        """Eligible assets in anyone's locked folder; none on versions without one."""
        if self.s.visibility_mode != "enum":
            return set()
        q = sql.SQL("SELECT {a_id}::text FROM {asset_user} WHERE a.visibility::text = 'locked' AND {elig}").format(
            a_id=self.s.c("asset", "id", "a"), asset_user=self._asset_join_user(), elig=self._eligible())
        return {r[0] for r in self.conn.execute(q)}

    def videos(self, asset_ids: Iterable[str] | None = None) -> set[str]:
        """Eligible videos, of everyone's or among these. Immich embeds only their
        preview image, so what they look like says little about their tags."""
        if "type" not in self.s.cols["asset"]:
            return set()
        q = sql.SQL("SELECT {a_id}::text FROM {asset_user} WHERE {type}::text = 'VIDEO' AND {elig}").format(
            a_id=self.s.c("asset", "id", "a"), type=self.s.c("asset", "type", "a"), asset_user=self._asset_join_user(), elig=self._eligible())
        params = {}
        if asset_ids is not None:
            params["ids"] = [uuid.UUID(a) for a in asset_ids]
            q = sql.SQL("{} AND {} = ANY(%(ids)s)").format(q, self.s.c("asset", "id", "a"))
        return {a for (a,) in self.conn.execute(q, params)}

    def taken_at(self, owner_id: str, asset_ids: Iterable[str] | None = None) -> dict[str, str]:
        """{asset_id: when it was taken (sortable text)} for this owner's
        eligible assets; asset_ids=None means all of them."""
        s = self.s
        q = sql.SQL(
            """SELECT {a_id}::text, to_char({taken} AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US')
                 FROM {asset_user} WHERE {a_owner} = %(owner)s AND {elig}"""
        ).format(a_id=s.c("asset", "id", "a"), taken=s.c("asset", "taken_at", "a"), asset_user=self._asset_join_user(),
                 a_owner=s.c("asset", "owner_id", "a"), elig=self._eligible())
        params: dict = {"owner": owner_id}
        if asset_ids is not None:
            params["ids"] = [uuid.UUID(a) for a in asset_ids]
            if not params["ids"]:
                return {}
            q = sql.SQL("{} AND {} = ANY(%(ids)s)").format(q, s.c("asset", "id", "a"))
        with self.conn.cursor() as cur:
            cur.execute(q, params)
            return dict(cur.fetchall())

    # ---- assets & embeddings --------------------------------------------------

    def eligible_embedded_assets(self) -> dict[str, str]:
        """{asset_id: owner_id} for every eligible asset that has an embedding."""
        s = self.s
        q = sql.SQL(
            """SELECT {a_id}::text, {a_owner}::text
                 FROM {asset_user} JOIN {ss} ss ON ss.{ss_asset} = {a_id}
                WHERE {elig}"""
        ).format(
            a_id=s.c("asset", "id", "a"), a_owner=s.c("asset", "owner_id", "a"),
            asset_user=self._asset_join_user(), ss=s.t("smart_search"),
            ss_asset=sql.Identifier(s.cols["smart_search"]["asset_id"]), elig=self._eligible(),
        )
        with self.conn.cursor() as cur:
            cur.execute(q)
            return dict(cur.fetchall())

    def embeddings(self, asset_ids: Iterable[str] | None = None) -> tuple[list[str], np.ndarray]:
        """Load L2-normalized float32 embeddings for eligible assets.

        asset_ids=None loads every eligible asset. Reads in BATCH-row chunks
        through a binary server-side cursor so pgvector hands us raw floats
        instead of text we'd have to parse.
        """
        s = self.s
        base = sql.SQL(
            """SELECT {a_id}, ss.{emb}
                 FROM {asset_user} JOIN {ss} ss ON ss.{ss_asset} = {a_id}
                WHERE {elig}"""
        ).format(
            a_id=s.c("asset", "id", "a"), emb=sql.Identifier(s.cols["smart_search"]["embedding"]),
            asset_user=self._asset_join_user(), ss=s.t("smart_search"),
            ss_asset=sql.Identifier(s.cols["smart_search"]["asset_id"]), elig=self._eligible(),
        )
        if asset_ids is None:
            chunks: Iterator[tuple[sql.Composable, dict]] = iter([(base, {})])
        else:
            ids = list(asset_ids)
            if not ids:
                return [], np.zeros((0, self.s.dim), dtype=np.float32)
            q = sql.SQL("{} AND {} = ANY(%(ids)s)").format(base, s.c("asset", "id", "a"))
            chunks = ((q, {"ids": [uuid.UUID(i) for i in ids[i : i + BATCH]]}) for i in range(0, len(ids), BATCH))

        out_ids: list[str] = []
        parts: list[np.ndarray] = []
        for q, params in chunks:
            # Named (server-side) cursors need a transaction.
            with self.conn.transaction(), self.conn.cursor(name="emb", binary=True) as cur:
                cur.itersize = BATCH
                cur.execute(q, params)
                while rows := cur.fetchmany(BATCH):
                    out_ids.extend(str(r[0]) for r in rows)
                    parts.append(np.stack([_np(r[1]) for r in rows]).astype(np.float32, copy=False))
        if not parts:
            return [], np.zeros((0, self.s.dim), dtype=np.float32)
        mat = np.concatenate(parts)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        mat /= norms
        return out_ids, mat

    def raw_embeddings(self, asset_ids: Sequence[str]) -> dict[str, np.ndarray]:
        """Unnormalized embeddings for fingerprinting (no eligibility filter:
        fingerprints only care whether the model output changed)."""
        if not asset_ids:
            return {}
        s = self.s
        q = sql.SQL("SELECT {a}, {e} FROM {ss} WHERE {a} = ANY(%(ids)s)").format(
            a=sql.Identifier(s.cols["smart_search"]["asset_id"]),
            e=sql.Identifier(s.cols["smart_search"]["embedding"]), ss=s.t("smart_search"),
        )
        with self.conn.cursor(binary=True) as cur:
            cur.execute(q, {"ids": [uuid.UUID(i) for i in asset_ids]})
            return {str(a): _np(e).astype(np.float32, copy=False) for a, e in cur.fetchall()}

    def pick_fingerprint_assets(self, n: int = 5) -> list[str]:
        s = self.s
        # Oldest embedded assets: least likely to be deleted soon.
        q = sql.SQL(
            """SELECT {a_id}::text FROM {asset_user} JOIN {ss} ss ON ss.{ss_asset} = {a_id}
                WHERE {elig} ORDER BY {created}, {a_id} LIMIT %(n)s"""
        ).format(
            a_id=s.c("asset", "id", "a"), asset_user=self._asset_join_user(), ss=s.t("smart_search"),
            ss_asset=sql.Identifier(s.cols["smart_search"]["asset_id"]), elig=self._eligible(),
            created=s.c("asset", "created_at", "a"),
        )
        return [r[0] for r in self.conn.execute(q, {"n": n})]

    def asset_file_path(self, asset_id: str, size: str) -> str | None:
        """DB path of an eligible asset's thumbnail/preview file, else None."""
        s = self.s
        q = sql.SQL(
            """SELECT f.{path} FROM {af} f JOIN {asset_user} ON {a_id} = f.{f_asset}
                WHERE {a_id} = %(id)s AND f.{type}::text = %(size)s AND {elig}
                LIMIT 1"""
        ).format(
            path=sql.Identifier(s.cols["asset_file"]["path"]), af=s.t("asset_file"),
            asset_user=self._asset_join_user(), a_id=s.c("asset", "id", "a"),
            f_asset=sql.Identifier(s.cols["asset_file"]["asset_id"]),
            type=sql.Identifier(s.cols["asset_file"]["type"]), elig=self._eligible(),
        )
        r = self.conn.execute(q, {"id": asset_id, "size": size}).fetchone()
        return r[0] if r else None

    def asset_is_eligible(self, asset_id: str) -> tuple[bool, str | None]:
        """(eligible, owner_id)."""
        s = self.s
        q = sql.SQL("SELECT {owner}::text, ({elig}) FROM {asset_user} WHERE {a_id} = %(id)s").format(
            owner=s.c("asset", "owner_id", "a"), elig=self._eligible(),
            asset_user=self._asset_join_user(), a_id=s.c("asset", "id", "a"),
        )
        r = self.conn.execute(q, {"id": asset_id}).fetchone()
        return (bool(r[1]), r[0]) if r else (False, None)

    def owners(self, asset_ids: Sequence[str]) -> dict[str, str]:
        """{asset_id: owner_id} for assets that exist (any state)."""
        if not asset_ids:
            return {}
        s = self.s
        q = sql.SQL("SELECT {id}::text, {o}::text FROM {t} WHERE {id} = ANY(%(ids)s)").format(
            id=s.c("asset", "id"), o=s.c("asset", "owner_id"), t=s.t("asset")
        )
        return dict(self.conn.execute(q, {"ids": [uuid.UUID(i) for i in asset_ids]}).fetchall())

    # ---- comparing servers ----------------------------------------------------

    def checksums(self) -> dict[bytes, str]:
        """{file checksum: asset_id} for eligible, embedded uploads. External
        library photos are left out: Immich hashes their path, not the file."""
        s = self.s
        if "checksum" not in s.cols["asset"]:
            return {}
        own = sql.SQL("")
        if "library_id" in s.cols["asset"]:
            own = sql.SQL(" AND {} IS NULL").format(s.c("asset", "library_id", "a"))
        q = sql.SQL(
            """SELECT {sum}, {a_id}::text
                 FROM {asset_user} JOIN {ss} ss ON ss.{ss_asset} = {a_id}
                WHERE {elig} AND {sum} IS NOT NULL{own}"""
        ).format(
            sum=s.c("asset", "checksum", "a"), a_id=s.c("asset", "id", "a"),
            asset_user=self._asset_join_user(), ss=s.t("smart_search"),
            ss_asset=sql.Identifier(s.cols["smart_search"]["asset_id"]), elig=self._eligible(), own=own,
        )
        with self.conn.cursor() as cur:
            cur.execute(q)
            return {bytes(c): a for c, a in cur.fetchall()}

    def clip_model(self) -> str | None:
        """The CLIP model named in Immich's admin settings. None = not stored
        there: Immich's default model, or a server set up by config file."""
        s = self.s
        if len(s.cols.get("system_metadata", {})) < 2:
            return None
        q = sql.SQL("SELECT {} FROM {} WHERE {} = 'system-config'").format(
            s.c("system_metadata", "value"), s.t("system_metadata"), s.c("system_metadata", "key"))
        r = self.conn.execute(q).fetchone()
        v = json.loads(r[0]) if r and isinstance(r[0], str) else r[0] if r else None
        for k in ("machineLearning", "clip", "modelName"):
            v = v.get(k) if isinstance(v, dict) else None
        return v if isinstance(v, str) and v else None

    def embedded_count(self) -> int:
        r = self.conn.execute(sql.SQL("SELECT count(*) FROM {}").format(self.s.t("smart_search"))).fetchone()
        return r[0] if r else 0

    def original_paths(self, asset_ids: Sequence[str]) -> dict[str, str]:
        if not asset_ids:
            return {}
        s = self.s
        q = sql.SQL("SELECT {id}::text, {p} FROM {t} WHERE {id} = ANY(%(ids)s)").format(
            id=s.c("asset", "id"), p=s.c("asset", "original_path"), t=s.t("asset")
        )
        return dict(self.conn.execute(q, {"ids": [uuid.UUID(i) for i in asset_ids]}).fetchall())


def is_valid_uuid(v: str) -> bool:
    try:
        uuid.UUID(v)
        return True
    except ValueError:
        return False


class Provider:
    """Connection pool + the most recently discovered schema.

    The run thread and API requests each check out their own connection;
    psycopg connections aren't safe to share across threads.
    """

    def __init__(self, conninfo: str, min_size: int = 1, max_size: int = 4, timeout: float = 30):
        self.sizes = (min_size, max_size, timeout)
        self._configure(conninfo)

    def _configure(self, conninfo: str) -> None:
        from psycopg_pool import ConnectionPool

        self.conninfo = conninfo
        self.pool = ConnectionPool(
            conninfo,
            min_size=self.sizes[0],
            max_size=self.sizes[1],
            timeout=self.sizes[2],
            kwargs={"autocommit": True},
            configure=register_vector,
            open=False,
        )
        self.schema: Schema | None = None
        self.schema_error: str | None = None
        self._opened = False

    def reconnect(self, conninfo: str) -> None:
        """Switch to another database (Settings → Connection)."""
        self.close()
        self._configure(conninfo)

    def _open(self) -> None:
        if not self._opened:
            self.pool.open(wait=False)
            self._opened = True

    def refresh_schema(self) -> Schema:
        # A plain connection, not the pool: a wrong address or password fails at
        # once with the driver's own message instead of after the pool's timeout.
        conn = connect(self.conninfo)
        try:
            self.schema = discover_schema(conn)
            self.schema_error = None
            self._open()
            return self.schema
        except SchemaError as e:
            self.schema, self.schema_error = None, str(e)
            raise
        finally:
            conn.close()

    @contextmanager
    def db(self) -> Iterator[ImmichDB]:
        if self.schema is None:
            self.refresh_schema()
        assert self.schema is not None
        with self.pool.connection() as conn:
            yield ImmichDB(conn, self.schema)

    def close(self) -> None:
        if self._opened:
            self.pool.close()
