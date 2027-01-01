"""The admin's copy of a worker's history, and what else is known about that worker."""

import contextlib
import fcntl
import json
import logging
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from onpremvault.admin.answers import Portion, Status, read_status
from onpremvault.history import Cursor
from onpremvault.history.reader import PART_FIELDS, SAMPLE_FIELDS, SIGN_IN_FIELDS
from onpremvault.history.recorder import open_history
from onpremvault.history.schema import history_file
from onpremvault.local import write_private

log = logging.getLogger(__name__)

CONTACT_FILE = "contact.json"
MAX_PAGES = 1 << 19  # 2 GB: a hostile worker must not fill the disk of the admin
LOCK_SECONDS = 10.0

_ATTEMPT = (
    *("id", "started", "finished", "trigger", "exit_code", "outcome", "message", "run"),
    *(
        "mailboxes",
        "sites",
        "onedrives",
        "items",
        "size",
        "added",
        "changed",
        "deleted",
        "errors",
        "cause",
    ),
)


@dataclass(frozen=True)
class Contact:
    """How the last contact went. ``problem`` is empty if it worked."""

    last: datetime | None = None  # the last one that worked
    failing_since: datetime | None = None
    problem: str = ""
    history_ok: bool = True
    status: Status | None = None


class Copy:
    """The files of one worker in ``workers/<archive id>/`` of the state folder."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    @contextmanager
    def updating(self) -> Iterator[bool]:
        """Let one process update the copy; yield False if another one still does it."""
        self.folder.mkdir(0o700, parents=True, exist_ok=True)
        descriptor = os.open(self.folder / "update.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            end = time.monotonic() + LOCK_SECONDS
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > end:
                        yield False
                        return
                    time.sleep(0.05)
            yield True
        finally:
            os.close(descriptor)

    # --- the history

    def cursor(self) -> tuple[str | None, Cursor]:
        """Return which history was copied last, and how far. A damaged copy is put aside."""
        try:
            with self._db() as db:
                row = db.execute("SELECT history, change, sample, sign_in FROM source").fetchone()
        except (sqlite3.Error, ValueError) as error:
            log.warning("the copy of a history is damaged and is made again: %s", error)
            self.start_again()
            return None, Cursor()
        return (row[0], Cursor(*row[1:])) if row else (None, Cursor())

    def start_again(self) -> None:
        """Begin a new copy and keep the old file."""
        path = history_file(self.folder)
        with contextlib.suppress(sqlite3.Error), closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for ending in ("-wal", "-shm"):
            path.with_name(path.name + ending).unlink(missing_ok=True)
        if path.exists():
            path.rename(path.with_name(f"history-{datetime.now(UTC):%Y%m%dT%H%M%S%f}.sqlite"))

    def apply(self, portion: Portion) -> Cursor:
        """Store a portion completely or not at all; return how far the copy is now."""
        with self._db() as db, db:
            for row in portion.attempts:
                self._store_attempt(db, row)
            for table, names, found in (
                ("samples", SAMPLE_FIELDS, portion.samples),
                ("sign_ins", SIGN_IN_FIELDS, portion.sign_ins),
            ):
                _insert(db, table, ("rowid", *names), [r | {"rowid": r["row"]} for r in found])
            if not portion.more:
                db.executemany(
                    "UPDATE attempts SET outcome = ? WHERE id = ?"
                    " AND outcome IN ('running', 'interrupted')",
                    portion.unfinished,
                )
            row = db.execute("SELECT change, sample, sign_in FROM source").fetchone() or (0, 0, 0)
            cursor = Cursor(
                max([row[0], *(attempt["number"] for attempt in portion.attempts)]),
                max([row[1], *(sample["row"] for sample in portion.samples)]),
                max([row[2], *(sign_in["row"] for sign_in in portion.sign_ins)]),
            )
            db.execute("DELETE FROM source")
            db.execute(
                "INSERT INTO source VALUES (?, ?, ?, ?)",
                (portion.history, cursor.change, cursor.sample, cursor.sign_in),
            )
        return cursor

    @staticmethod
    def _store_attempt(db: sqlite3.Connection, row: dict[str, Any]) -> None:
        for table, column in (("attempts", "id"), ("results", "attempt"), ("messages", "attempt")):
            db.execute(f"DELETE FROM {table} WHERE {column} = ?", (row["id"],))
        # Without process: whether it runs is what the worker says, not what is true here.
        _insert(db, "attempts", _ATTEMPT, [row])
        parts = [part | {"attempt": row["id"]} for part in row["parts"]]
        _insert(db, "results", ("attempt", *PART_FIELDS), parts)
        db.executemany(
            "INSERT INTO messages VALUES (?, ?, ?)",
            [(row["id"], *message) for message in row["messages"]],
        )

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with closing(open_history(self.folder)) as db:
            db.execute(f"PRAGMA max_page_count = {MAX_PAGES}")
            db.execute(
                "CREATE TABLE IF NOT EXISTS source (history TEXT NOT NULL, change INTEGER NOT NULL,"
                " sample INTEGER NOT NULL, sign_in INTEGER NOT NULL)"
            )
            yield db

    # --- the contact

    def contact(self) -> Contact:
        """Return what is known; a damaged file is like none."""
        try:
            data = json.loads((self.folder / CONTACT_FILE).read_bytes())
            return Contact(
                _time(data["last"]),
                _time(data["failing_since"]),
                str(data["problem"]),
                bool(data["history_ok"]),
                read_status(data["status"]) if data["status"] else None,
            )
        except (OSError, ValueError, KeyError, TypeError):
            return Contact()

    def reached(self, now: datetime, status: Status, *, history_ok: bool) -> None:
        self._save(Contact(now, None, "", history_ok, status))

    def not_reached(self, now: datetime, problem: str) -> None:
        old = self.contact()
        since = old.failing_since or now
        self._save(Contact(old.last, since, problem, old.history_ok, old.status))

    def _save(self, contact: Contact) -> None:
        write_private(
            self.folder / CONTACT_FILE,
            {
                "last": _text(contact.last),
                "failing_since": _text(contact.failing_since),
                "problem": contact.problem,
                "history_ok": contact.history_ok,
                "status": _status_data(contact.status) if contact.status else None,
            },
        )


def _insert(
    db: sqlite3.Connection, table: str, names: tuple[str, ...], found: list[dict[str, Any]]
) -> None:
    places = ", ".join("?" for _ in names)
    db.executemany(
        f"INSERT OR REPLACE INTO {table} ({', '.join(names)}) VALUES ({places})",
        [tuple(row[name] for name in names) for row in found],
    )


def _status_data(status: Status) -> dict[str, Any]:
    """Write a status like the API does, without the running backup: that is old in a moment."""
    disk = None
    if status.free is not None:
        disk = {"free": status.free, "warn": status.free_warn, "min": status.free_min}
    return {
        "backup": {"active": status.active, "running": None},
        "disk": disk,
        "certificate_expires": _text(status.certificate_expires),
        "settings_locked": status.settings_locked,
        "waiting": status.waiting,
        "settings_changed": _text(status.settings_changed),
        "exports": status.exports,
    }


def _text(when: datetime | None) -> str | None:
    return when.isoformat() if when else None


def _time(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None
