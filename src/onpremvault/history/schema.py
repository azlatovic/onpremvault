"""The tables of the history file."""

import sqlite3
from pathlib import Path
from uuid import uuid4

FILE_NAME = "history.sqlite"
SCHEMA_VERSION = 1

# A part r of an attempt a that was backed up without a problem.
SUCCESS = "r.state = 'done' AND r.complete AND r.errors = 0 AND a.outcome IN ('ok', 'problem')"

# attempts  every start of 'opv backup'; imported ones are runs from before this file existed
#           outcome: NULL while running, ok, problem, failed, busy (another one was running)
#                    or stopped
#           cause: the kind of problem, see causes.py; NULL if there was none
#           mailboxes, sites, onedrives: off, skipped, incomplete (some were not found) or complete
# results   one mailbox, site or OneDrive in one attempt; numbers of the archive are NULL until
#           the end; cause: "locked" if Microsoft 365 refused it for that reason,
#           "departed" if it no longer exists there, or NULL
# messages  what the run detail shows
# sign_ins  every sign-in of 'opv backup' and 'opv check'; cause: NULL if everything was fine,
#           "permission" if the sign-in worked but a permission is missing
# identity  a random ID of this file; a restored copy gets a new one
# changes   the newest change of each attempt; the numbers only rise, so whoever knows the last
#           one can ask for everything after it. Triggers write it, also for an older opv.
# samples   free space, archive size, certificate and permissions; NULL if not known then
# Times are UTC in ISO format, so that they sort as text.
# An earlier version must still be able to write to the file after a rollback. So the version stays
# 1, columns are only added to tables into which every version inserts by name (not messages and
# samples), and everything else gets a new table.
SIGN_INS = """
CREATE TABLE IF NOT EXISTS sign_ins (time TEXT NOT NULL, source TEXT NOT NULL, cause TEXT);
"""
_NUMBER = """
    INSERT INTO changes
        SELECT {attempt}, (SELECT coalesce(max(number), 0) + 1 FROM changes) WHERE true
        ON CONFLICT (attempt) DO UPDATE SET number = excluded.number;
"""
CHANGES = (
    "CREATE TABLE IF NOT EXISTS identity (id TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS changes (attempt INTEGER PRIMARY KEY, number INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS changes_number ON changes (number)",
    *(
        f"CREATE TRIGGER IF NOT EXISTS {table}_{action} AFTER {action} ON {table}"
        f" BEGIN {_NUMBER.format(attempt=attempt)} END"
        for table, action, attempt in (
            ("attempts", "insert", "NEW.id"),
            ("attempts", "update", "NEW.id"),
            ("results", "insert", "NEW.attempt"),
            ("results", "update", "NEW.attempt"),
            ("results", "delete", "OLD.attempt"),
            ("messages", "insert", "NEW.attempt"),
        )
    ),
)
LATER_COLUMNS = (
    ("results", "unhashed", "INTEGER"),
    ("results", "cause", "TEXT"),
    ("attempts", "cause", "TEXT"),
    ("attempts", "onedrives", "TEXT"),
)

SCHEMA = f"""
CREATE TABLE attempts (
    id INTEGER PRIMARY KEY, started TEXT NOT NULL, finished TEXT, trigger TEXT NOT NULL,
    pid INTEGER, process TEXT, exit_code INTEGER, outcome TEXT, message TEXT, run TEXT,
    mailboxes TEXT, sites TEXT, items INTEGER, size INTEGER,
    added INTEGER, changed INTEGER, deleted INTEGER, errors INTEGER, cause TEXT,
    onedrives TEXT);
CREATE INDEX attempts_started ON attempts (started);
CREATE INDEX attempts_run ON attempts (run);
CREATE TABLE results (
    attempt INTEGER NOT NULL REFERENCES attempts (id), kind TEXT NOT NULL, key TEXT NOT NULL,
    name TEXT NOT NULL, state TEXT NOT NULL, complete INTEGER NOT NULL DEFAULT 0,
    stored INTEGER NOT NULL DEFAULT 0, stored_size INTEGER NOT NULL DEFAULT 0,
    items INTEGER, size INTEGER, added INTEGER, changed INTEGER, deleted INTEGER,
    unverified INTEGER, unhashed INTEGER, placeholders INTEGER, errors INTEGER,
    cause TEXT,
    PRIMARY KEY (attempt, kind, key));
CREATE INDEX results_part ON results (kind, key, attempt);
CREATE TABLE messages (attempt INTEGER NOT NULL, level TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX messages_attempt ON messages (attempt);
CREATE TABLE samples (
    time TEXT NOT NULL, source TEXT NOT NULL, free INTEGER, archive_size INTEGER,
    disk TEXT, certificate_expires TEXT, permissions TEXT);
CREATE INDEX samples_time ON samples (time);
{SIGN_INS}
PRAGMA user_version = {SCHEMA_VERSION};
"""


def missing_columns(db: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """Return table, name and type of the columns that the file is too old for."""
    return [
        (table, name, kind)
        for table, name, kind in LATER_COLUMNS
        if name not in {row[1] for row in db.execute(f"PRAGMA main.table_info({table})")}
    ]


def lacks_sign_ins(db: sqlite3.Connection) -> bool:
    return not db.execute("SELECT 1 FROM main.sqlite_master WHERE name = 'sign_ins'").fetchone()


def lacks_changes(db: sqlite3.Connection) -> bool:
    return not db.execute("SELECT 1 FROM main.sqlite_master WHERE name = 'changes'").fetchone()


def add_changes(db: sqlite3.Connection) -> None:
    """Add the numbers of changes to a file that has none, in the transaction of the caller."""
    new = lacks_changes(db)
    for statement in CHANGES:
        db.execute(statement)
    if new:
        db.execute("INSERT INTO changes SELECT id, row_number() OVER (ORDER BY id) FROM attempts")
        set_identity(db)


def set_identity(db: sqlite3.Connection) -> None:
    db.execute("DELETE FROM identity")
    db.execute("INSERT INTO identity VALUES (?)", (str(uuid4()),))


def history_file(folder: Path) -> Path:
    return folder / FILE_NAME
