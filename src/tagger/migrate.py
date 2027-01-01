"""Changes to the app's own database between versions.

create_all() makes missing tables, but never touches one that exists. Anything
else (a new column or index, moved data) is a step here. PRAGMA user_version
counts the steps a database has had.

To change the schema: change state.py, and append a function to STEPS that
brings an existing database to the same point. Never edit or remove a step.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from .backup import snapshot

log = logging.getLogger(__name__)


def _history(c: sqlite3.Connection) -> None:
    """Each change knows the action it belongs to, for the change history."""
    c.execute("ALTER TABLE pending_write ADD COLUMN action_id INTEGER")
    # Through a table with a key: looking each write up in the JSON takes forever in a long history.
    c.execute("CREATE TEMP TABLE of_action (write_id INTEGER PRIMARY KEY, action_id INTEGER)")
    c.execute("""INSERT OR REPLACE INTO of_action
                 SELECT json_extract(w.value, '$.pending_write_id'), a.id FROM action_log a, json_each(a.writes_performed) w
                  WHERE json_extract(w.value, '$.pending_write_id') IS NOT NULL ORDER BY a.id""")
    c.execute("""UPDATE pending_write SET action_id = (SELECT action_id FROM of_action WHERE write_id = pending_write.id)
                  WHERE id IN (SELECT write_id FROM of_action)""")
    c.execute("DROP TABLE of_action")
    c.execute("CREATE INDEX ix_pending_write_status ON pending_write (status)")
    c.execute("CREATE INDEX ix_pending_write_asset_id ON pending_write (asset_id)")
    c.execute("CREATE INDEX ix_pending_write_action_id ON pending_write (action_id)")


STEPS: list[Callable[[sqlite3.Connection], None]] = [_history]


def upgrade(path: Path) -> bool:
    """Bring an existing database up to date, all steps or none. False: there is
    no database yet; create_all() makes one that needs no steps."""
    if not path.exists():
        return False
    with closing(sqlite3.connect(path, timeout=30, isolation_level=None)) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'setting'").fetchone():
            return False
        at = c.execute("PRAGMA user_version").fetchone()[0]
        if at > len(STEPS):
            raise RuntimeError(f"{path} was made by a newer version of this app (step {at}, this one knows {len(STEPS)}). "
                               "Update the app, or put back the snapshot from before the upgrade.")
        if at == len(STEPS):
            return True
        before = path.parent / "backups" / f"before-step-{at + 1}.db"
        if not before.exists():
            snapshot(path, before)
        log.info("upgrading %s from step %d to %d; the old one is kept as %s", path, at, len(STEPS), before)
        c.execute("BEGIN IMMEDIATE")
        try:
            for step in STEPS[at:]:
                step(c)
            c.execute(f"PRAGMA user_version = {len(STEPS)}")
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    return True
