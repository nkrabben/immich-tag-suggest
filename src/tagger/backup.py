"""Snapshots of the app's own database: the only place that holds rejections,
"none fits" answers and the change history.

A snapshot is a complete SQLite file, checked after writing, with its SHA-256
next to it (`sha256sum --check` reads it). It holds the API key and database
passwords too, so it is only readable by the app's user and never downloadable.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

log = logging.getLogger(__name__)
NAME = re.compile(r"tagger-\d{4}-\d{2}-\d{2}\.db")


class BackupError(RuntimeError):
    pass


def sidecar(p: Path) -> Path:
    return p.with_name(p.name + ".sha256")


def _sha256(p: Path) -> str:
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def snapshot(db: Path, target: Path) -> Path:
    """Copy the live database to target. Takes its name only once it is known to
    be good, so a full disk or a crash never leaves a broken one behind."""
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    part.unlink(missing_ok=True)
    os.close(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))  # VACUUM INTO accepts an empty file
    try:
        with closing(sqlite3.connect(db, timeout=30)) as c:
            c.execute("VACUUM INTO ?", (str(part),))
        with closing(sqlite3.connect(part)) as c:
            found = c.execute("PRAGMA integrity_check").fetchone()[0]
        if found != "ok":
            raise BackupError(f"the snapshot is damaged: {found}")
        digest = _sha256(part)
        part.replace(target)
        sidecar(target).write_text(f"{digest}  {target.name}\n")
    except (sqlite3.Error, OSError) as e:
        raise BackupError(f"couldn't write a snapshot: {e}") from e
    finally:
        part.unlink(missing_ok=True)
    return target


def listing(folder: Path) -> list[Path]:
    """Daily snapshots, newest first."""
    return sorted((p for p in folder.glob("tagger-*.db") if NAME.fullmatch(p.name)), reverse=True)


def daily(db: Path, folder: Path, keep: int, today: date | None = None, again: bool = False) -> Path | None:
    """Today's snapshot, unless there is one (again: replace it). Older ones past
    `keep` go, but only after a new one is in place. keep=0 turns this off."""
    target = folder / f"tagger-{(today or date.today()).isoformat()}.db"
    if not again and (keep < 1 or target.exists()):
        return None
    snapshot(db, target)
    log.info("snapshot written: %s", target)
    if keep > 0:
        for old in listing(folder)[keep:]:
            old.unlink()
            sidecar(old).unlink(missing_ok=True)
    return target
