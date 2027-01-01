"""The app's own database: upgrades, snapshots, and what a crash leaves behind."""

import sqlite3
import stat
import subprocess
from contextlib import closing
from datetime import date

import pytest
from sqlalchemy import inspect, select

from tagger import backup, migrate, state
from tagger.state import PendingWrite, Run

# pending_write and the tables around it, as the last version without steps made them.
OLD = """
CREATE TABLE setting (key VARCHAR NOT NULL PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE pending_write (id INTEGER NOT NULL PRIMARY KEY, kind VARCHAR NOT NULL, immich_tag_id VARCHAR NOT NULL,
  asset_id VARCHAR NOT NULL, decision_ref INTEGER, created_at DATETIME NOT NULL, status VARCHAR NOT NULL,
  applied_at DATETIME, error_text TEXT);
CREATE TABLE action_log (id INTEGER NOT NULL PRIMARY KEY, created_at DATETIME NOT NULL, suggestion_ids JSON NOT NULL,
  decision VARCHAR NOT NULL, writes_performed JSON NOT NULL, undone BOOLEAN NOT NULL);
INSERT INTO setting VALUES ('x', '1');
INSERT INTO pending_write VALUES (1, 'tag_add', 't', 'a', NULL, '2026-12-25 10:00:00.000000', 'applied', NULL, NULL);
INSERT INTO pending_write VALUES (2, 'tag_add', 't', 'b', NULL, '2026-12-25 10:00:00.000000', 'applied', NULL, NULL);
INSERT INTO action_log VALUES (7, '2026-12-25 10:00:00.000000', '[]', 'sort',
  '[{"none": "c", "asset_id": "a", "action_id": 3}, {"pending_write_id": 2, "kind": "tag_add"}]', 0);
"""


@pytest.fixture
def old(tmp_path):
    p = tmp_path / "tagger.db"
    with closing(sqlite3.connect(p)) as c:
        c.executescript(OLD)
    return p


def test_old_database_is_upgraded_and_kept(old):
    for _ in range(2):  # the second start has nothing to do
        engine = state.make_engine(old)
        with state.session_factory(engine)() as s:
            assert {w.id: w.action_id for w in s.scalars(select(PendingWrite))} == {1: None, 2: 7}
    with closing(sqlite3.connect(old.parent / "backups/before-step-1.db")) as c:
        assert "action_id" not in [r[1] for r in c.execute("PRAGMA table_info(pending_write)")]


def test_upgraded_and_new_databases_are_alike(old, tmp_path):
    def shape(path):
        i = inspect(state.make_engine(path))
        return {t: ({c["name"] for c in i.get_columns(t)}, {x["name"] for x in i.get_indexes(t)}) for t in i.get_table_names()}
    assert shape(old) == shape(tmp_path / "new.db")


def test_failed_upgrade_changes_nothing(old, monkeypatch):
    def broken(c):
        raise sqlite3.OperationalError("no")
    monkeypatch.setattr(migrate, "STEPS", [*migrate.STEPS, broken])
    with pytest.raises(sqlite3.OperationalError):
        state.make_engine(old)
    with closing(sqlite3.connect(old)) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 0
        assert "action_id" not in [r[1] for r in c.execute("PRAGMA table_info(pending_write)")]


def test_database_of_a_newer_version_is_refused(old):
    with closing(sqlite3.connect(old)) as c:
        c.execute("PRAGMA user_version = 99")
    with pytest.raises(RuntimeError, match="newer version"):
        state.make_engine(old)


def test_interrupted_run_is_closed(sessions):
    with sessions.begin() as s:
        s.add(Run(trigger="manual"))
    with sessions.begin() as s:
        assert state.close_interrupted_runs(s) == 1
    with sessions() as s:
        r = s.scalar(select(Run))
        assert r.status == "failed" and r.finished_at and "Interrupted" in r.error_text


def test_daily_snapshots(old, tmp_path):
    folder = tmp_path / "backups"
    for d in range(1, 5):
        assert backup.daily(old, folder, 3, date(2027, 1, d))
    assert backup.daily(old, folder, 3, date(2027, 1, 4)) is None  # once a day
    assert [p.name for p in backup.listing(folder)] == [f"tagger-2027-01-0{d}.db" for d in (4, 3, 2)]
    assert len(list(folder.iterdir())) == 6  # each with its checksum, nothing else
    newest = backup.listing(folder)[0]
    assert stat.S_IMODE(newest.stat().st_mode) == 0o600
    subprocess.run(["sha256sum", "--check", "--status", newest.name + ".sha256"], cwd=folder, check=True)
    assert backup.daily(old, folder, 0, date(2027, 1, 9)) is None  # off


def test_failed_snapshot_keeps_the_old_ones(old, tmp_path, monkeypatch):
    folder = tmp_path / "backups"
    backup.daily(old, folder, 1, date(2027, 1, 1))
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database, whatever the name says" * 50)
    with pytest.raises(backup.BackupError):
        backup.daily(bad, folder, 1, date(2027, 1, 2))
    assert [p.name for p in backup.listing(folder)] == ["tagger-2027-01-01.db"] and not list(folder.glob("*.part"))
