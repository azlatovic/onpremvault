"""Reading earlier states from the index, for exports. Changes nothing and needs no lock."""

import sqlite3
from collections.abc import Collection, Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from onpremvault.storage.errors import ArchiveError
from onpremvault.storage.format import is_finished, list_runs, read_run_info
from onpremvault.storage.index import FILE_NAME, SCHEMA_VERSION

# The scopes of all items of one mailbox, site or user begin with "<kind>:<id>:".
_OWNER = (
    "substr(scope, 1, instr(scope, ':') + instr(substr(scope, instr(scope, ':') + 1), ':') - 1)"
)


class Stored(NamedTuple):
    """Content that an item had, and what was known about the item then."""

    key: str
    kind: str
    path: str
    store: str
    sha256: str
    size: int
    modified: str
    run: str  # the first one with this content
    newest: bool = True  # not an earlier version
    deleted: bool = False


class States:
    """The index at one moment: what a backup changes meanwhile is not visible."""

    def __init__(self, db: sqlite3.Connection, data: Path) -> None:
        self._db = db
        self._data = data

    def run_at(self, when: datetime) -> str:
        """Return the newest finished run that started at or before a time."""
        runs = self._data / "runs"
        for run_id in reversed(list_runs(runs)):
            folder = runs / run_id
            if not is_finished(folder) or read_run_info(folder).started_at > when:
                continue
            if self._db.execute("SELECT 1 FROM runs WHERE run = ?", (run_id,)).fetchone():
                return run_id
            raise ArchiveError(
                f"the index does not have run {run_id} yet. Try again in a minute; if that does "
                "not help, run 'opv reindex'."
            )
        raise ArchiveError("there is no finished backup at or before that date")

    def owners(self, kinds: Collection[str], scopes: Collection[str]) -> dict[str, set[str]]:
        """Return the mailboxes, sites or users by the name of their folder.

        ``scopes`` are the first parts of the scopes that count.

        A name can belong to several, for example if a user was deleted and created again. What
        was renamed has its last name.
        """
        marks = ", ".join("?" for _ in kinds)
        rows = self._db.execute(
            # With max(), SQLite takes the other columns from the same row.
            f"SELECT {_OWNER} AS owner, path, max(valid_from_run) FROM items"
            f" WHERE kind IN ({marks}) GROUP BY owner",
            tuple(kinds),
        )
        found: dict[str, set[str]] = {}
        for owner, path, _ in rows:
            if owner.partition(":")[0] not in scopes:
                continue
            found.setdefault(path.split("/")[1], set()).add(owner.partition(":")[2])
        return dict(sorted(found.items()))

    def items(
        self, kinds: Collection[str], scopes: Collection[str], owners: set[str], run: str | None
    ) -> Iterator[Stored]:
        """Yield the items after a run, or everything ever archived, sorted by key.

        ``owners`` are IDs from ``owners()``.
        """
        chosen = [(f"{scope}:{owner}",) for scope in scopes for owner in owners]
        self._db.execute("CREATE TEMP TABLE IF NOT EXISTS chosen (owner TEXT PRIMARY KEY)")
        self._db.execute("DELETE FROM temp.chosen")
        self._db.executemany("INSERT OR IGNORE INTO temp.chosen VALUES (?)", chosen)
        columns = "key, kind, path, store, sha256, size, modified, valid_from_run"
        where = (
            f"kind IN ({', '.join('?' for _ in kinds)})"
            f" AND {_OWNER} IN (SELECT owner FROM temp.chosen)"
        )
        if run is not None:
            rows = self._db.execute(
                f"SELECT {columns} FROM items WHERE {where} AND valid_from_run <= ?"
                " AND (valid_to_run IS NULL OR valid_to_run > ?) ORDER BY key",
                (*kinds, run, run),
            )
            yield from (Stored(*row) for row in rows)
            return
        history: list[tuple[Stored, str | None]] = []
        for *row, end in self._db.execute(
            f"SELECT {columns}, valid_to_run FROM items WHERE {where} ORDER BY key, valid_from_run",
            tuple(kinds),
        ):
            stored = Stored(*row)
            if history and history[0][0].key != stored.key:
                yield from _versions(history)
                history = []
            history.append((stored, end))
        if history:
            yield from _versions(history)

    def at(self, key: str, run: str | None) -> Stored | None:
        """Return one item after a run, or its last state."""
        last = run if run is not None else "~"
        row = self._db.execute(
            "SELECT key, kind, path, store, sha256, size, modified, valid_from_run FROM items"
            " WHERE key = ? AND valid_from_run <= ? AND (valid_to_run IS NULL OR valid_to_run > ?"
            " OR ?) ORDER BY valid_from_run DESC LIMIT 1",
            (key, last, last, run is None),
        ).fetchone()
        return Stored(*row) if row else None


def _versions(history: list[tuple[Stored, str | None]]) -> Iterator[Stored]:
    """Yield every different content of one item once; all have its last path."""
    last, end = history[-1]
    first: dict[str, Stored] = {}
    for state, _ in history:
        first.setdefault(state.sha256, state)
    for sha256, state in first.items():
        newest = sha256 == last.sha256
        source = last if newest else state
        yield source._replace(path=last.path, run=state.run, newest=newest, deleted=end is not None)


@contextmanager
def open_states(data: Path, index_folder: Path) -> Iterator[States]:
    """Open the index for reading. Raises ``ArchiveError`` if there is none that can be used."""
    path = index_folder / FILE_NAME
    if not path.exists():
        raise ArchiveError(f"there is no index in {index_folder}. Run 'opv reindex' first.")
    try:
        uri = f"{path.absolute().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise ArchiveError(f"{path} has another version. Run 'opv reindex'.")
            db.execute("BEGIN")
            yield States(db, data)
    except sqlite3.Error as error:
        raise ArchiveError(f"cannot read the index {path}: {error}") from error
