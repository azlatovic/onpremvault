"""Writing the history. A problem here is logged and never disturbs a backup."""

import json
import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Set
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, Self

from onpremvault.causes import DEPARTED, failure_text
from onpremvault.config import ConfigError, state_folder
from onpremvault.graph.permissions import PermissionReport
from onpremvault.history.schema import (
    SCHEMA,
    SCHEMA_VERSION,
    SIGN_INS,
    SUCCESS,
    add_changes,
    history_file,
    missing_columns,
    set_identity,
)
from onpremvault.history.texts import public_text
from onpremvault.processes import process_identity
from onpremvault.storage import ScopeSummary

if TYPE_CHECKING:
    from onpremvault.storage import DiskState, RunSummary
    from onpremvault.storage.format import RunInfo

log = logging.getLogger(__name__)

PROGRESS_SECONDS = 2.0


class PartKey(NamedTuple):
    """One mailbox or OneDrive (by user ID), or site (by site ID)."""

    kind: str  # mailbox, site or onedrive
    key: str


class Recorder:
    """Records one command. Without a folder it does nothing. May be used by several threads."""

    def __init__(
        self,
        folder: Path | None,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.folder = folder
        self._clock = clock
        self._lock = threading.Lock()
        self._db: sqlite3.Connection | None = None
        self._warned = False
        self._attempt: int | None = None
        if folder is None:
            return
        try:
            self._db = open_history(folder)
        except (OSError, sqlite3.Error, ValueError) as error:
            self._warn(error)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Self:
        """Open the history that the settings name; never raises."""
        try:
            return cls(state_folder(env))
        except ConfigError as error:
            log.warning("this attempt is not recorded: %s", error)
            return cls(None)

    def close(self) -> None:
        with self._lock:
            if self._db:
                self._db.close()
                self._db = None

    @property
    def attempt(self) -> int | None:
        """The ID of the attempt that ``begin`` recorded."""
        return self._attempt

    # --- an attempt

    def begin(self, trigger: str) -> None:
        """Record that a backup starts, before anything else can fail."""

        def write(db: sqlite3.Connection) -> None:
            for old, pid, process in db.execute(
                "SELECT id, pid, process FROM attempts WHERE outcome IS NULL"
            ).fetchall():
                if process is None or process_identity(pid) != process:
                    db.execute("UPDATE attempts SET outcome = 'interrupted' WHERE id = ?", (old,))
            pid = os.getpid()
            self._attempt = db.execute(
                "INSERT INTO attempts (started, trigger, pid, process) VALUES (?, ?, ?, ?)",
                (self._now(), trigger, pid, process_identity(pid)),
            ).lastrowid

        self._write(write)

    def finish(
        self, exit_code: int, outcome: str, message: str = "", cause: str | None = None
    ) -> None:
        """Record how the attempt ended; ``cause`` is the kind of problem, see ``causes``.

        Of a failure, only a fixed text is kept. The full one is in the log.
        """
        if outcome == "failed":
            message = failure_text(cause, message)
        self._update(
            finished=self._now(),
            exit_code=exit_code,
            outcome=outcome,
            message=public_text(message),
            cause=cause,
        )

    def message(self, level: str, text: str) -> None:
        """Add a warning, error or note to the attempt."""
        self._write(
            lambda db: db.execute(
                "INSERT INTO messages VALUES (?, ?, ?)", (self._attempt, level, public_text(text))
            ),
            attempt=True,
        )

    def coverage(self, **kinds: str) -> None:
        """Say whether ``mailboxes``, ``sites`` and ``onedrives`` are off, skipped or complete."""
        self._update(**kinds)

    def run_started(
        self, run_id: str, parts: Mapping[PartKey, str], departed: Set[PartKey] = frozenset()
    ) -> None:
        """Record the run of this attempt and what it is going to back up, with names.

        ``departed`` are those of which only the last state exists, in the archive.
        """

        def write(db: sqlite3.Connection) -> None:
            db.execute("UPDATE attempts SET run = ? WHERE id = ?", (run_id, self._attempt))
            db.executemany(
                "INSERT INTO results (attempt, kind, key, name, state, cause)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (self._attempt, *part, name)
                    + (("done", DEPARTED) if part in departed else ("waiting", None))
                    for part, name in parts.items()
                ],
            )

        self._write(write, attempt=True)

    def part_started(self, part: PartKey) -> None:
        self._write(lambda db: self._set_part(db, part, state="running"), attempt=True)

    def part_done(self, part: PartKey, errors: int) -> None:
        self._write(lambda db: self._set_part(db, part, state="done", errors=errors), attempt=True)

    def part_absent(self, part: PartKey) -> None:
        """Forget a user who turned out to have no mailbox or OneDrive."""
        self._write(
            lambda db: db.execute(
                "DELETE FROM results WHERE attempt = ? AND kind = ? AND key = ?",
                (self._attempt, *part),
            ),
            attempt=True,
        )

    @contextmanager
    def following(
        self, progress: Callable[[], Mapping[PartKey, tuple[int, int]]]
    ) -> Iterator[None]:
        """Save every two seconds how many items and bytes were stored so far."""
        if self._db is None or self._attempt is None:
            yield
            return
        end = threading.Event()

        def follow() -> None:
            saved: dict[PartKey, tuple[int, int]] = {}
            while not end.wait(PROGRESS_SECONDS):
                now = progress()
                new = {part: numbers for part, numbers in now.items() if saved.get(part) != numbers}
                if new and not self._write(lambda db, new=new: self._set_progress(db, new)):
                    return
                saved.update(new)

        thread = threading.Thread(target=follow, name="progress", daemon=True)
        thread.start()
        try:
            yield
        finally:
            end.set()
            thread.join()

    def results(
        self,
        run: "RunSummary",
        parts: Mapping[PartKey, tuple[str, ScopeSummary, int]],
        incomplete: Set[str] = frozenset(),
        causes: Mapping[PartKey, str] | None = None,
    ) -> None:
        """Record a finished run: name, numbers and errors of every part.

        ``incomplete`` are the kinds of parts of which something was skipped. ``causes`` has the
        parts that could not be read for a reason that is not an error, such as a lock.
        """
        causes = causes or {}

        def write(db: sqlite3.Connection) -> None:
            # Not the numbers of the run itself: it also counts files made from an item.
            done = [summary for _, summary, _ in parts.values()]
            numbers = (
                sum(getattr(summary, name) for summary in done)
                for name in ("items", "size", "added", "changed", "deleted")
            )
            db.execute(
                "UPDATE attempts SET run = ?, items = ?, size = ?, added = ?, changed = ?,"
                " deleted = ?, errors = ? WHERE id = ?",
                (run.run_id, *numbers, run.errors, self._attempt),
            )
            for part, (name, summary, errors) in parts.items():
                self._set_part(
                    db,
                    part,
                    name=name,
                    state="done",
                    complete=part.kind not in incomplete and part not in causes,
                    cause=causes.get(part),
                    items=summary.items,
                    size=summary.size,
                    added=summary.added,
                    changed=summary.changed,
                    deleted=summary.deleted,
                    unverified=summary.unverified,
                    unhashed=summary.unhashed,
                    placeholders=summary.placeholders,
                    errors=errors,
                )

        self._write(write, attempt=True)

    def known_parts(self) -> dict[PartKey, tuple[str, str | None]]:
        """Return name and cause of everything ever backed up, as of its last finished run."""
        found: dict[PartKey, tuple[str, str | None]] = {}

        def read(db: sqlite3.Connection) -> None:
            for kind, key, name, cause in db.execute(
                "SELECT r.kind, r.key, r.name, r.cause FROM results r"
                " JOIN attempts a ON a.id = r.attempt WHERE a.outcome IN ('ok', 'problem')"
                " ORDER BY a.started"
            ):
                found[PartKey(kind, key)] = (name, cause)

        self._write(read)
        return found

    def last_success(self, part: PartKey) -> datetime | None:
        """Return when a mailbox, site or OneDrive was last backed up without a problem."""
        found: list[str | None] = []
        self._write(
            lambda db: found.extend(
                db.execute(
                    "SELECT max(a.finished) FROM results r JOIN attempts a ON a.id = r.attempt"
                    f" WHERE r.kind = ? AND r.key = ? AND {SUCCESS}",
                    part,
                ).fetchone()
            )
        )
        return datetime.fromisoformat(found[0]) if found and found[0] else None

    def import_runs(
        self, runs: Iterable["RunInfo"], totals: Callable[[], Mapping[str, ScopeSummary]]
    ) -> None:
        """Add finished runs that are not known, and complete those with missing numbers.

        ``totals`` returns the numbers of all runs; it is slow and only called if needed.
        """

        def write(db: sqlite3.Connection) -> None:
            known = {
                run: (id, outcome, None not in numbers)
                for id, run, outcome, *numbers in db.execute(
                    "SELECT id, run, outcome, items, size FROM attempts WHERE run IS NOT NULL"
                )
            }
            missing = [info for info in runs if not known.get(info.run, (0, "", False))[2]]
            if not missing:
                return
            found = totals()
            for info in missing:
                id, recorded, _ = known.get(info.run, (None, None, False))
                if id == self._attempt and id is not None:
                    continue
                if id is None:
                    id = db.execute(
                        "INSERT INTO attempts (started, trigger) VALUES (?, 'unknown')",
                        (_same_format(info.started),),
                    ).lastrowid
                sums = found[info.run]
                db.execute(
                    "UPDATE attempts SET run = ?, items = ?, size = ?, added = ?, changed = ?,"
                    " deleted = ?, errors = ? WHERE id = ?",
                    (
                        *(info.run, sums.items, sums.size, sums.added, sums.changed),
                        *(sums.deleted, info.errors, id),
                    ),
                )
                if recorded in ("ok", "problem"):
                    continue
                outcome, exit_code = ("problem", 1) if info.errors else ("ok", 0)
                db.execute(
                    "UPDATE attempts SET outcome = ?, finished = ? WHERE id = ?",
                    (outcome, _same_format(info.finished), id),
                )
                if info.run in known:
                    db.execute(
                        "UPDATE attempts SET message ="
                        " 'opv was ended early, but the run was complete' WHERE id = ?",
                        (id,),
                    )
                else:
                    db.execute("UPDATE attempts SET exit_code = ? WHERE id = ?", (exit_code, id))
            # The first version imported runs without a size, and its totals counted files made
            # from an item. So where such a run is found, the other totals are corrected too.
            db.execute(
                "UPDATE attempts SET (items, added, changed, deleted) ="
                " (SELECT sum(items), sum(added), sum(changed), sum(deleted)"
                " FROM results WHERE attempt = attempts.id)"
                " WHERE id IN (SELECT attempt FROM results WHERE items IS NOT NULL)"
            )

        self._write(write)

    # --- the system

    def sample(
        self,
        source: str,
        *,
        disk: "DiskState | None" = None,
        archive_size: int | None = None,
        certificate_expires: datetime | None = None,
        permissions: PermissionReport | None = None,
    ) -> None:
        """Record what is known about the system now."""
        rows = None
        if permissions:
            rows = [(f.name, f.permission, "granted") for f in permissions.granted]
            rows += [(f.name, f.permission, "missing") for f in permissions.missing]
            rows += [("", permission, "not needed") for permission in permissions.unneeded]
        values = (
            self._now(),
            source,
            disk.free if disk else None,
            archive_size,
            f"{disk.mount.filesystem} mounted at {disk.mount.path}" if disk else None,
            _text(certificate_expires) if certificate_expires else None,
            json.dumps(rows) if rows is not None else None,
        )
        self._write(
            lambda db: db.execute("INSERT INTO samples VALUES (?, ?, ?, ?, ?, ?, ?)", values)
        )

    def sign_in(self, source: str, cause: str | None) -> None:
        """Record whether signing in works and all permissions are there: None, or the problem."""
        self._write(
            lambda db: db.execute(
                "INSERT INTO sign_ins VALUES (?, ?, ?)", (self._now(), source, cause)
            )
        )

    def export(self, target: Path) -> bool:
        """Write a consistent copy of the whole history; return False if there is none."""

        def write(db: sqlite3.Connection) -> None:
            db.commit()
            with closing(sqlite3.connect(target)) as copy:
                db.backup(copy)
                copy.execute("PRAGMA journal_mode = DELETE")
                with copy:  # its numbers will be behind if it is ever put back
                    set_identity(copy)

        return self._write(write)

    # --- internals

    def _write(
        self, function: Callable[[sqlite3.Connection], object], *, attempt: bool = False
    ) -> bool:
        with self._lock:
            if self._db is None or (attempt and self._attempt is None):
                return False
            try:
                with self._db:
                    function(self._db)
            except (OSError, sqlite3.Error) as error:
                self._warn(error)
                return False
        return True

    def _warn(self, error: Exception) -> None:
        if not self._warned:
            log.warning("the history of backups cannot be written: %s", error)
        self._warned = True

    def _update(self, **values: object) -> None:
        names = ", ".join(f"{name} = ?" for name in values)
        self._write(
            lambda db: db.execute(
                f"UPDATE attempts SET {names} WHERE id = ?", (*values.values(), self._attempt)
            ),
            attempt=True,
        )

    def _set_part(self, db: sqlite3.Connection, part: PartKey, **values: object) -> None:
        names = ", ".join(f"{name} = ?" for name in values)
        db.execute(
            f"UPDATE results SET {names} WHERE attempt = ? AND kind = ? AND key = ?",
            (*values.values(), self._attempt, *part),
        )

    def _set_progress(
        self, db: sqlite3.Connection, progress: Mapping[PartKey, tuple[int, int]]
    ) -> None:
        for part, (stored, size) in progress.items():
            self._set_part(db, part, stored=stored, stored_size=size)

    def _now(self) -> str:
        return _text(self._clock())


def open_history(folder: Path) -> sqlite3.Connection:
    folder.mkdir(0o700, parents=True, exist_ok=True)
    path = history_file(folder)
    path.touch(0o600)
    db = sqlite3.connect(path, timeout=5, check_same_thread=False)
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version in (0, SCHEMA_VERSION):  # leave the file of another version as it is
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = NORMAL")
        if version == 0:
            try:
                db.executescript(f"BEGIN IMMEDIATE; {SCHEMA} COMMIT;")
            except sqlite3.OperationalError:  # another process was faster
                db.rollback()
                version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, SCHEMA_VERSION):
            raise ValueError(f"{path} was written by another version of opv")
        with db:
            db.execute("BEGIN IMMEDIATE")  # another process may be adding it, too
            for table, name, kind in missing_columns(db):
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            db.execute(SIGN_INS)
            add_changes(db)
    except BaseException:
        db.close()
        raise
    return db


def _text(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="milliseconds")


def _same_format(text: str) -> str:
    return _text(datetime.fromisoformat(text))
