"""Reading the history, for the status page. Never writes."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from onpremvault.causes import DEPARTED, LOCKED, failure_text
from onpremvault.history.schema import (
    CHANGES,
    SCHEMA,
    SCHEMA_VERSION,
    SUCCESS,
    history_file,
    lacks_changes,
    lacks_sign_ins,
    missing_columns,
)
from onpremvault.processes import process_identity

FINISHED = ("ok", "problem")

# How much one portion contains; an attempt is never split.
PORTION = 200
PORTION_PARTS = 5000
PORTION_ROWS = 2000

# What a copy gets. Process IDs mean nothing on another computer.
SENT = (
    *("id", "trigger", "exit_code", "outcome", "message", "run", "items", "size", "added"),
    *("changed", "deleted", "errors", "cause"),
)
SAMPLE_FIELDS = (
    *("time", "source", "free", "archive_size", "disk", "certificate_expires", "permissions"),
)
SIGN_IN_FIELDS = ("time", "source", "cause")


@dataclass(frozen=True)
class Attempt:
    """One start of ``opv backup``. Numbers are None if they are not known."""

    id: int
    started: datetime
    finished: datetime | None
    trigger: str
    pid: int | None
    process: str | None
    exit_code: int | None
    outcome: str  # running, ok, problem, failed, busy, stopped or interrupted
    message: str
    run: str | None
    items: int | None
    size: int | None
    added: int | None
    changed: int | None
    deleted: int | None
    errors: int | None
    cause: str | None = None  # the kind of problem, see causes.py

    @property
    def duration(self) -> timedelta | None:
        return self.finished - self.started if self.finished else None


@dataclass(frozen=True)
class Part:
    """One mailbox or site in one attempt."""

    kind: str
    key: str
    name: str
    state: str  # waiting, running or done
    complete: bool
    stored: int
    stored_size: int
    items: int | None
    size: int | None
    added: int | None
    changed: int | None
    deleted: int | None
    unverified: int | None
    unhashed: int | None
    placeholders: int | None
    errors: int | None
    cause: str | None = None  # "locked", "departed" or None


@dataclass(frozen=True)
class PartStatus:
    """How well a mailbox or site is backed up now."""

    kind: str
    name: str
    level: str  # good, warning, critical or off
    text: str
    last: Attempt
    part: Part
    last_success: datetime | None


@dataclass(frozen=True)
class Message:
    level: str
    text: str


@dataclass(frozen=True)
class Permission:
    feature: str
    permission: str
    state: str  # granted, missing or not needed


@dataclass(frozen=True)
class SignIn:
    """The newest check of the connection. ``cause`` is None if everything was fine."""

    time: datetime
    cause: str | None


@dataclass(frozen=True)
class Sample:
    """The newest known value of everything, each with its own time."""

    values: dict[str, Any] = field(default_factory=dict)
    times: dict[str, datetime] = field(default_factory=dict)


@dataclass(frozen=True)
class Cursor:
    """How far a copy is: the last change, sample and sign-in that it has."""

    change: int = 0
    sample: int = 0
    sign_in: int = 0


class History:
    """Read access. A file that does not exist yet is an empty history."""

    def __init__(self, folder: Path) -> None:
        self._path = history_file(folder)

    def attempts(
        self, *, limit: int = -1, offset: int = 0, since: datetime | None = None
    ) -> list[Attempt]:
        """Return attempts, newest first."""
        with self._db() as db:
            rows = db.execute(
                f"SELECT {_ATTEMPT} FROM attempts a WHERE started >= ?"
                " ORDER BY started DESC, id DESC LIMIT ? OFFSET ?",
                (_text(since) if since else "", limit, offset),
            ).fetchall()
        return [_attempt(row) for row in rows]

    def count(self) -> int:
        with self._db() as db:
            return db.execute("SELECT count(*) FROM attempts").fetchone()[0]

    def attempt(self, id: int) -> Attempt | None:
        with self._db() as db:
            row = db.execute(f"SELECT {_ATTEMPT} FROM attempts a WHERE id = ?", (id,)).fetchone()
        return _attempt(row) if row else None

    def running(self) -> Attempt | None:
        """Return the attempt that is running now, if any."""
        with self._db() as db:
            rows = db.execute(
                f"SELECT {_ATTEMPT} FROM attempts a WHERE outcome IS NULL OR outcome = 'running'"
                " ORDER BY started DESC"
            ).fetchall()
        found = [attempt for attempt in map(_attempt, rows) if attempt.outcome == "running"]
        # Two can overlap for a moment until the second one finds the lock; the first one counts.
        return found[-1] if found else None

    def portion(self, cursor: "Cursor") -> dict[str, Any]:
        """Return what is new or changed since ``cursor``, for a copy on another computer.

        Attempts are complete, with their parts and messages, and in the order of their changes.
        ``more`` says that the portion is not the last one.
        """
        with self._db() as db:
            db.execute("BEGIN")  # one state for all queries
            identity = db.execute("SELECT id FROM identity").fetchone()
            rows = db.execute(
                f"SELECT c.number, a.mailboxes, a.sites, a.onedrives, {_ATTEMPT} FROM changes c"
                " JOIN attempts a ON a.id = c.attempt WHERE c.number > ? ORDER BY c.number LIMIT ?",
                (cursor.change, PORTION + 1),
            )
            attempts, count, more = [], 0, False
            for number, mailboxes, sites, onedrives, *row in rows:
                if len(attempts) == PORTION or count > PORTION_PARTS:
                    more = True
                    break
                attempt = _attempt(tuple(row))
                parts = db.execute(
                    f"SELECT {_PART} FROM results r WHERE attempt = ?", (attempt.id,)
                ).fetchall()
                messages = db.execute(
                    "SELECT level, text FROM messages WHERE attempt = ? ORDER BY rowid",
                    (attempt.id,),
                ).fetchall()
                count += len(parts) + len(messages)
                values = {name: getattr(attempt, name) for name in SENT}
                values |= {
                    "number": number,
                    "started": _text(attempt.started),
                    "finished": _text(attempt.finished) if attempt.finished else None,
                    "mailboxes": mailboxes,
                    "sites": sites,
                    "onedrives": onedrives,
                    "parts": [dict(zip(PART_FIELDS, part, strict=True)) for part in parts],
                    "messages": [list(message) for message in messages],
                }
                attempts.append(values)
            tables = {}
            for table, after, names in (
                ("samples", cursor.sample, SAMPLE_FIELDS),
                ("sign_ins", cursor.sign_in, SIGN_IN_FIELDS),
            ):
                found = db.execute(
                    f"SELECT rowid, {', '.join(names)} FROM {table} WHERE rowid > ?"
                    " ORDER BY rowid LIMIT ?",
                    (after, PORTION_ROWS + 1),
                ).fetchall()
                more = more or len(found) > PORTION_ROWS
                tables[table] = [
                    dict(zip(("row", *names), row, strict=True)) for row in found[:PORTION_ROWS]
                ]
            last = db.execute("SELECT coalesce(max(number), 0) FROM changes").fetchone()[0]
            # These end without a change if their process is killed.
            unfinished = [
                _attempt(row)
                for row in db.execute(
                    f"SELECT {_ATTEMPT} FROM attempts a WHERE outcome IS NULL"
                    " ORDER BY started DESC LIMIT 100"
                )
            ]
        return {
            "history": identity[0] if identity else "",
            "last": last,
            "more": more,
            "attempts": attempts,
            **tables,
            "unfinished": [[attempt.id, attempt.outcome] for attempt in unfinished],
        }

    def parts(self, attempt: int) -> list[Part]:
        with self._db() as db:
            rows = db.execute(
                f"SELECT {_PART} FROM results r WHERE attempt = ? ORDER BY kind, name", (attempt,)
            ).fetchall()
        return [_part(row) for row in rows]

    def messages(self, attempt: int) -> list[Message]:
        with self._db() as db:
            rows = db.execute(
                "SELECT level, text FROM messages WHERE attempt = ? ORDER BY rowid", (attempt,)
            ).fetchall()
        return [Message(*row) for row in rows]

    def last_success(self) -> datetime | None:
        """Return when a backup last ended without any problem."""
        with self._db() as db:
            row = db.execute("SELECT max(finished) FROM attempts WHERE outcome = 'ok'").fetchone()
        return _time(row[0])

    def is_first_backup(self) -> bool:
        """Tell whether a backup is running and none has ever finished. It can take days."""
        with self._db() as db:
            finished = db.execute(
                "SELECT 1 FROM attempts WHERE outcome IN ('ok', 'problem') LIMIT 1"
            ).fetchone()
        return finished is None and self.running() is not None

    def expected_since(self, added: datetime, settings_changed: datetime | None) -> datetime:
        """Return since when there should be a successful backup, if there never was one.

        That is when the worker was added, or got the settings it needs, or its first attempt.
        """
        with self._db() as db:
            first = _time(db.execute("SELECT min(started) FROM attempts").fetchone()[0])
        since = max(added, settings_changed or added)
        return min(since, first) if first else since

    def statuses(self, now: datetime, max_age: timedelta) -> list[PartStatus]:
        """Return every mailbox and site that was ever backed up, as of its last attempt."""
        first_backup = self.is_first_backup()
        with self._db() as db:
            rows = db.execute(
                f"""
                WITH parts AS (
                    SELECT r.kind, r.key, min(a.started) AS first, max(a.started) AS last,
                        max(CASE WHEN {SUCCESS} THEN a.finished END) AS success
                    FROM results r JOIN attempts a ON a.id = r.attempt
                    GROUP BY r.kind, r.key),
                covered AS (
                    SELECT 'mailbox' AS kind, max(started) AS time FROM attempts
                        WHERE mailboxes IN ('off', 'complete')
                    UNION ALL
                    SELECT 'site', max(started) FROM attempts WHERE sites IN ('off', 'complete')
                    UNION ALL
                    SELECT 'onedrive', max(started) FROM attempts
                        WHERE onedrives IN ('off', 'complete'))
                SELECT p.first, p.success, covered.time > p.last AS off,
                    (SELECT w.cause FROM results w JOIN attempts b ON b.id = w.attempt
                        WHERE w.kind = p.kind AND w.key = p.key
                        AND b.outcome IN ('ok', 'problem')
                        ORDER BY b.started DESC LIMIT 1) AS known_cause,
                    {_PART}, {_ATTEMPT}
                FROM parts p JOIN covered ON covered.kind = p.kind
                JOIN results r ON r.kind = p.kind AND r.key = p.key
                JOIN attempts a ON a.id = r.attempt AND a.started = p.last
                GROUP BY p.kind, p.key ORDER BY p.kind, r.name
                """
            ).fetchall()
        return [_status(row, now, max_age, first_backup) for row in rows]

    def sign_in(self) -> SignIn | None:
        """Return how the newest sign-in went, None if there is none yet."""
        with self._db() as db:
            row = db.execute(
                "SELECT time, cause FROM sign_ins ORDER BY time DESC, rowid DESC LIMIT 1"
            ).fetchone()
        return SignIn(datetime.fromisoformat(row[0]), row[1]) if row else None

    def system(self) -> Sample:
        """Return the newest known value of each column of the samples."""
        sample = Sample()
        with self._db() as db:
            for name in ("free", "archive_size", "disk", "certificate_expires", "permissions"):
                row = db.execute(
                    f"SELECT time, {name} FROM samples WHERE {name} IS NOT NULL"
                    " ORDER BY time DESC, rowid DESC LIMIT 1"
                ).fetchone()
                if row:
                    sample.times[name] = datetime.fromisoformat(row[0])
                    sample.values[name] = _READ.get(name, lambda value: value)(row[1])
        return sample

    def series(self, name: str, since: datetime) -> list[tuple[datetime, int | None]]:
        """Return a level over time, beginning with its last value before ``since``.

        ``items`` and ``size`` are those after each finished run, None if not known; ``free`` and
        ``archive_size`` were measured at any time.
        """
        if name in ("items", "size"):
            time, source = "started", "attempts WHERE outcome IN ('ok', 'problem')"
        else:
            assert name in ("free", "archive_size")
            time, source = "time", f"samples WHERE {name} IS NOT NULL"
        with self._db() as db:
            rows = db.execute(
                f"SELECT {time}, {name} FROM {source} AND {time} >= coalesce("
                f"(SELECT max({time}) FROM {source} AND {name} IS NOT NULL AND {time} < ?1), ?1)"
                f" ORDER BY {time}",
                (_text(since),),
            ).fetchall()
        return [(datetime.fromisoformat(when), value) for when, value in rows]

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        if self._path.exists():
            uri = f"{self._path.as_uri()}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == SCHEMA_VERSION:
                    missing: dict[str, list[str]] = {}
                    for table, name, _ in missing_columns(db):  # the next backup adds them
                        missing.setdefault(table, []).append(f"NULL AS {name}")
                    for table, names in missing.items():
                        columns = ", ".join(["*", *names])
                        db.execute(
                            f"CREATE TEMP VIEW {table} AS SELECT {columns} FROM main.{table}"
                        )
                    if lacks_sign_ins(db):
                        db.execute("CREATE TEMP TABLE sign_ins (time, source, cause)")
                    if lacks_changes(db):
                        db.execute("CREATE TEMP TABLE identity (id)")
                        db.execute("CREATE TEMP TABLE changes (attempt, number)")
                    yield db
                    return
            if version != 0:  # 0: the first backup is creating the file right now
                raise sqlite3.DatabaseError(f"it has version {version}, not {SCHEMA_VERSION}")
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(SCHEMA)
            db.executescript(";".join(CHANGES))
            yield db


_ATTEMPT = ", ".join(
    f"a.{name}"
    for name in (
        *("id", "started", "finished", "trigger", "pid", "process", "exit_code", "outcome"),
        *("message", "run", "items", "size", "added", "changed", "deleted", "errors", "cause"),
    )
)
_PART = ", ".join(f"r.{name}" for name in Part.__dataclass_fields__)
PART_FIELDS = tuple(Part.__dataclass_fields__)
_PARTS = len(Part.__dataclass_fields__)


def _attempt(row: tuple[Any, ...]) -> Attempt:
    id, started, finished, trigger, pid, process, exit_code, outcome, message, *rest = row
    if outcome is None:
        alive = process is not None and process_identity(pid) == process
        outcome = "running" if alive else "interrupted"
    message = message or ""
    if outcome == "failed":  # earlier versions recorded the full text, with IDs
        message = failure_text(rest[-1], message)
    start = datetime.fromisoformat(started)
    return Attempt(
        *(id, start, _time(finished), trigger, pid, process, exit_code, outcome, message),
        *rest,
    )


def _part(row: tuple[Any, ...]) -> Part:
    kind, key, name, state, complete, *rest = row
    return Part(kind, key, name, state, bool(complete), *rest)


def _status(
    row: tuple[Any, ...], now: datetime, max_age: timedelta, first_backup: bool
) -> PartStatus:
    first, success, off, cause, *rest = row
    part, attempt = _part(tuple(rest[:_PARTS])), _attempt(tuple(rest[_PARTS:]))
    last_success = _time(success)
    if off:
        level, text = "off", "Not selected"
    elif cause == DEPARTED or part.cause == DEPARTED:
        level, text = "off", "No longer in Microsoft 365"
    elif cause == LOCKED:  # as of the last finished run, so a running one changes nothing yet
        level, text = "warning", "Locked, errors" if part.errors else "Locked in Microsoft 365"
    elif not first_backup and now - (last_success or datetime.fromisoformat(first)) > max_age:
        level, text = "critical", "Overdue" if last_success else "Never succeeded"
    elif attempt.outcome == "running":
        level, text = "good" if last_success else "warning", "Running"
    elif attempt.outcome not in FINISHED:
        level, text = "warning", "Not finished"
    elif part.errors:
        level, text = "warning", "Errors"
    elif not part.complete:
        level, text = "warning", "Incomplete"
    else:
        level, text = "good", "OK"
    return PartStatus(part.kind, part.name, level, text, attempt, part, last_success)


def _time(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


def _text(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="milliseconds")


_READ = {
    "certificate_expires": datetime.fromisoformat,
    "permissions": lambda text: [Permission(*row) for row in json.loads(text)],
}
