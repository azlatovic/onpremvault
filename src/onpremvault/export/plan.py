"""Deciding what an export contains, before anything is written."""

import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from onpremvault.export.selection import SOURCES, Selection, WrongSelection, day_end, day_start
from onpremvault.storage.names import key_suffix, version_path, with_suffix
from onpremvault.storage.states import States, Stored
from onpremvault.text import parse_time

log = logging.getLogger(__name__)

KINDS = {
    "mail": ("mail",),
    "sharepoint": ("file", "placeholder"),
    "onedrive": ("file", "placeholder"),
}
PIM = ("calendar-ics", "contact-vcf")
DELETED = "Deleted from Microsoft 365"
MAX_FOLDERS = 20_000
MAX_EVENT = 50_000_000


class Planned(NamedTuple):
    """One file of the export."""

    path: str
    store: str
    sha256: str
    size: int
    modified: str
    key: str
    kind: str


@dataclass
class Totals:
    run: str | None  # None for everything ever archived
    items: int = 0
    size: int = 0


class Plan:
    """The files of an export, in a temporary database outside of the archive.

    It can have a million entries, and a long read of the index would disturb backups.
    """

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        db.execute(
            "CREATE TABLE plan (number INTEGER PRIMARY KEY, path TEXT, folder TEXT, store TEXT,"
            " sha256 TEXT, size INTEGER, modified TEXT, key TEXT, kind TEXT, done INTEGER)"
        )
        db.execute("CREATE TABLE used (path TEXT PRIMARY KEY) WITHOUT ROWID")
        self.totals = Totals(None)

    def add(self, file: Planned) -> None:
        folder = file.path.rpartition("/")[0]
        self._db.execute(
            "INSERT INTO plan VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (file[0], folder, *file[1:]),
        )
        self.totals.items += 1
        self.totals.size += file.size

    def make_paths_unique(self) -> None:
        """Give items with the same path different ones, by the rules of ``opv view``."""
        folders = set()
        for (folder,) in self._db.execute("SELECT DISTINCT folder FROM plan"):
            parts = folder.casefold().split("/")
            folders |= {"/".join(parts[:n]) for n in range(1, len(parts) + 1)}
        for number, path, key, sha256 in self._db.execute(
            "SELECT number, path, key, sha256 FROM plan ORDER BY number"
        ).fetchall():
            new = path
            if path.casefold() in folders or not self._use(path):
                new = with_suffix(path, key_suffix(key))
                if not self._use(new):  # earlier versions have the same key
                    new = with_suffix(path, key_suffix(f"{key} {sha256}"))
                    self._use(new)
                self._db.execute("UPDATE plan SET path = ? WHERE number = ?", (new, number))

    def _use(self, path: str) -> bool:
        cursor = self._db.execute("INSERT OR IGNORE INTO used VALUES (?)", (path.casefold(),))
        return cursor.rowcount == 1

    def files(self) -> Iterator[tuple[int, str, Planned]]:
        """Yield number, folder and file, sorted by folder and time."""
        for number, folder, *values in self._db.execute(
            "SELECT number, folder, path, store, sha256, size, modified, key, kind FROM plan"
            " ORDER BY folder, modified, number"
        ):
            yield number, folder, Planned(*values)

    def set_done(self, number: int) -> None:
        self._db.execute("UPDATE plan SET done = 1 WHERE number = ?", (number,))

    def exported(self) -> Iterator[tuple[str, str]]:
        """Yield key and hash of every item that is in the file."""
        return self._db.execute("SELECT DISTINCT key, sha256 FROM plan WHERE done ORDER BY 1, 2")


@contextmanager
def make_plan(
    states: States, store: Path, selection: Selection, *, exact: bool = True
) -> Iterator[Plan]:
    """Decide what is exported. Raises ``WrongSelection`` or ``ArchiveError``.

    Without ``exact``, events are not read, and those outside of the dates count, too.
    """
    # An empty name is a temporary file that SQLite removes; it is not in the archive.
    with closing(sqlite3.connect("", isolation_level=None)) as db:
        db.execute("BEGIN")
        plan = Plan(db)
        run = None
        if selection.state is not None:
            run = plan.totals.run = states.run_at(day_end(selection.state))
        kinds = KINDS[selection.source]
        owners = _owner_ids(states, selection)
        folders = selection.folders
        found_folders: set[str] = set()
        received = _Dates(*selection.received)
        for stored in states.items(kinds, SOURCES[selection.source], owners, run):
            if folders is not None:
                inside = [each for each in folders if _below(stored.path, each)]
                found_folders.update(inside)
                if not inside:
                    continue
            if stored.kind == "mail" and not received.contain(parse_time(stored.modified)):
                continue
            plan.add(_planned(stored))
        if folders is not None and found_folders != set(folders):
            raise WrongSelection("A chosen folder does not exist, or is empty, at that date.")
        if selection.pim:
            for stored in states.items(PIM, PIM, owners, run):
                if stored.kind == "calendar-ics" and exact and received.limited:
                    key = stored.key.replace("calendar-ics:", "calendar:", 1)
                    original = states.at(key, run)
                    if original and not _may_be_in(store, original, received):
                        continue
                plan.add(_planned(stored))
        plan.make_paths_unique()
        yield plan


def _owner_ids(states: States, selection: Selection) -> set[str]:
    known = list_owners(states, selection.source)
    if selection.owners is None:
        return {each for ids in known.values() for each in ids}
    missing = [name for name in selection.owners if name not in known]
    if missing:
        raise WrongSelection(f"Not in the archive: {', '.join(missing[:10])}")
    return {each for name in selection.owners for each in known[name]}


def list_owners(states: States, source: str) -> dict[str, set[str]]:
    """Return the names of all mailboxes, sites or users in the archive, with their IDs."""
    kinds = KINDS[source] + (PIM if source == "mail" else ())
    return states.owners(kinds, SOURCES[source])


def list_folders(states: States, source: str, owner: str, state: date | None) -> list[str]:
    """Return the folders with something in them or below them, sorted."""
    owners = list_owners(states, source).get(owner)
    if owners is None:
        raise WrongSelection("This mailbox, site or user is not in the archive.")
    run = None if state is None else states.run_at(day_end(state))
    found: set[str] = set()
    for stored in states.items(KINDS[source], SOURCES[source], owners, run):
        parts = stored.path.split("/")[2:-1]
        found |= {"/".join(parts[:n]) for n in range(1, len(parts) + 1)}
        if len(found) > MAX_FOLDERS:
            raise WrongSelection("There are too many folders to show. Export all of them.")
    return sorted(found, key=str.casefold)


def _below(path: str, folder: str) -> bool:
    """Compare with the part of the path after ``<area>/<owner>/``."""
    return path.split("/", 2)[2].startswith(f"{folder}/")


def _planned(stored: Stored) -> Planned:
    path = stored.path
    if not stored.newest:
        path = version_path(path, stored.run, stored.sha256)
    if stored.deleted:
        path = f"{DELETED}/{path}"
    return Planned(
        *(path, stored.store, stored.sha256, stored.size, stored.modified, stored.key, stored.kind)
    )


class _Dates:
    """The days that were chosen, in the time zone of this computer."""

    def __init__(self, first: date | None, last: date | None) -> None:
        self.start = day_start(first) if first else None
        self.end = day_end(last) if last else None
        self.limited = bool(first or last)

    def contain(self, when: datetime) -> bool:
        return self.overlap(when, when)

    def overlap(self, start: datetime, end: datetime | None) -> bool:
        """Tell whether a period, perhaps without an end, touches the chosen days."""
        return (self.end is None or start <= self.end) and (
            self.start is None or end is None or end >= self.start
        )


def _may_be_in(store: Path, original: Stored, dates: _Dates) -> bool:
    """Tell whether an event can be in the chosen days. If that is not clear, it is."""
    if original.size > MAX_EVENT:
        return True
    try:
        event = json.loads((store / original.store).read_bytes())
        periods = [_period(event)]
        if event.get("recurrence"):
            periods = [_series(event)]
        periods += [_period(each) for each in event.get("exceptionOccurrences") or []]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return True
    return any(dates.overlap(start, end) for start, end in periods)


def _period(event: dict) -> tuple[datetime, datetime]:
    """Return when an event begins; only that counts, as on the page."""
    text = event["start"]["dateTime"]
    datetime.fromisoformat(text)
    start = parse_time(text)
    # An event of a whole day begins at midnight of its own time zone.
    tolerance = timedelta(hours=14) if event.get("isAllDay") else timedelta(0)
    return start - tolerance, start + tolerance


def _series(event: dict) -> tuple[datetime, datetime | None]:
    start, _ = _period(event)
    limits = event["recurrence"]["range"]
    day = timedelta(days=1)  # the dates are those of another time zone
    if limits.get("type") != "endDate":
        return start - day, None
    return start - day, parse_time(date.fromisoformat(limits["endDate"]).isoformat()) + 2 * day
