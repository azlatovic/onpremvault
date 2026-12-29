"""The tables of the history file."""

import sqlite3
from pathlib import Path

FILE_NAME = "history.sqlite"
SCHEMA_VERSION = 1

# attempts  every start of 'opv backup'; imported ones are runs from before this file existed
#           outcome: NULL while running, ok, problem, failed, busy (another one was running)
#                    or stopped
#           mailboxes, sites: off, skipped, incomplete (some were not found) or complete
# results   one mailbox or site in one attempt; the numbers of the archive are NULL until the end
# messages  what the run detail shows
# samples   free space, archive size, certificate and permissions; NULL if not known then
# Times are UTC in ISO format, so that they sort as text.
SCHEMA = f"""
CREATE TABLE attempts (
    id INTEGER PRIMARY KEY, started TEXT NOT NULL, finished TEXT, trigger TEXT NOT NULL,
    pid INTEGER, process TEXT, exit_code INTEGER, outcome TEXT, message TEXT, run TEXT,
    mailboxes TEXT, sites TEXT, items INTEGER, size INTEGER,
    added INTEGER, changed INTEGER, deleted INTEGER, errors INTEGER);
CREATE INDEX attempts_started ON attempts (started);
CREATE INDEX attempts_run ON attempts (run);
CREATE TABLE results (
    attempt INTEGER NOT NULL REFERENCES attempts (id), kind TEXT NOT NULL, key TEXT NOT NULL,
    name TEXT NOT NULL, state TEXT NOT NULL, complete INTEGER NOT NULL DEFAULT 0,
    stored INTEGER NOT NULL DEFAULT 0, stored_size INTEGER NOT NULL DEFAULT 0,
    items INTEGER, size INTEGER, added INTEGER, changed INTEGER, deleted INTEGER,
    unverified INTEGER, unhashed INTEGER, placeholders INTEGER, errors INTEGER,
    PRIMARY KEY (attempt, kind, key));
CREATE INDEX results_part ON results (kind, key, attempt);
CREATE TABLE messages (attempt INTEGER NOT NULL, level TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX messages_attempt ON messages (attempt);
CREATE TABLE samples (
    time TEXT NOT NULL, source TEXT NOT NULL, free INTEGER, archive_size INTEGER,
    disk TEXT, certificate_expires TEXT, permissions TEXT);
CREATE INDEX samples_time ON samples (time);
PRAGMA user_version = {SCHEMA_VERSION};
"""


def lacks_unhashed(db: sqlite3.Connection) -> bool:
    """Tell whether the file is older than the column ``unhashed`` of the results."""
    columns = {row[1] for row in db.execute("PRAGMA main.table_info(results)")}
    return "unhashed" not in columns


def history_file(folder: Path) -> Path:
    return folder / FILE_NAME
