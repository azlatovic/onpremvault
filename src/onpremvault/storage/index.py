"""The SQLite index: a cache of ``runs/`` that can always be rebuilt (see ADR 0001)."""

import json
import sqlite3
from collections.abc import Collection, Iterable, Iterator
from contextlib import closing
from dataclasses import fields
from pathlib import Path
from typing import Any, NamedTuple

from onpremvault.storage.disk import FOLDER_MODE
from onpremvault.storage.errors import ArchiveError, DamagedFile
from onpremvault.storage.format import (
    CONTENT_META,
    ENTRY_FIELDS,
    HASHLESS_TYPES,
    PLACEHOLDER,
    Change,
    Entry,
    RunInfo,
)

SCHEMA_VERSION = 2
FILE_NAME = "index.sqlite"

_ENTRY_COLUMNS = ", ".join(ENTRY_FIELDS)
_ENTRY_MARKS = ", ".join("?" for _ in ENTRY_FIELDS)
_ENTRY_SCHEMA = ", ".join(
    f"{name} {'INTEGER' if name == 'size' else 'TEXT'} NOT NULL" for name in ENTRY_FIELDS
)
# What is special about an item: a counter of ScopeSummary, or NULL.
_SPECIAL = f"""CASE
    WHEN kind = '{PLACEHOLDER}' THEN 'placeholders'
    WHEN json_extract(meta, '$.hash_verified') = 0 THEN
        CASE WHEN json_extract(meta, '$.hash_graph') IS NULL
            AND ({" OR ".join(f"lower(path) LIKE '%{end}'" for end in HASHLESS_TYPES)})
        THEN 'unhashed' ELSE 'unverified' END
    END"""
_RUN_FIELDS = tuple(f.name for f in fields(RunInfo) if f.compare)

# items      state of every item over time
# contents   every content ever recorded in a change list, also of unfinished runs
# loaded     unfinished runs whose contents are already in "contents"
_SCHEMA = f"""
CREATE TABLE items ({_ENTRY_SCHEMA},
    valid_from_run TEXT NOT NULL, valid_to_run TEXT,
    PRIMARY KEY (key, valid_from_run));
CREATE UNIQUE INDEX items_current ON items (key) WHERE valid_to_run IS NULL;
CREATE TABLE contents (
    store TEXT PRIMARY KEY, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
    key TEXT NOT NULL, source_version TEXT NOT NULL);
CREATE INDEX contents_key ON contents (key);
CREATE TABLE loaded (run TEXT PRIMARY KEY);
CREATE TABLE runs ({", ".join(f"{name} NOT NULL" for name in _RUN_FIELDS)}, PRIMARY KEY (run));
CREATE TABLE delta (name TEXT PRIMARY KEY, link TEXT NOT NULL);
PRAGMA user_version = {SCHEMA_VERSION};
"""

# Created whenever they are missing, so that an existing index does not have to be rebuilt.
# content_meta has the CONTENT_META fields of contents that have any. exported has the items of all
# confirmed exports, and exports says which of them are in it already.
_LATER = """
CREATE INDEX IF NOT EXISTS items_scope ON items (scope, key) WHERE valid_to_run IS NULL;
CREATE TABLE IF NOT EXISTS content_meta (store TEXT PRIMARY KEY, meta TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS exports (export TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS exported (key TEXT, sha256 TEXT, PRIMARY KEY (key, sha256))
    WITHOUT ROWID;
"""

_EXPORTS = ("exports", "exported")

# State of the run in progress; temporary tables vanish with the connection.
_SCRATCH = f"""
CREATE TEMP TABLE pending ({_ENTRY_SCHEMA}, op TEXT NOT NULL, PRIMARY KEY (key));
CREATE TEMP TABLE seen (key TEXT PRIMARY KEY);
CREATE TEMP TABLE candidates (key TEXT PRIMARY KEY);
CREATE TEMP TABLE complete (scope TEXT PRIMARY KEY);
CREATE TEMP TABLE deletions (key TEXT PRIMARY KEY);
"""


class Content(NamedTuple):
    """A stored content, without the place that identifies it."""

    sha256: str
    size: int


def read_known(folder: Path) -> tuple[dict[str, RunInfo], dict[str, Content]] | None:
    """Read the finished runs and all contents from an index, or None if there is none.

    Changes nothing: a missing or outdated index is not created or loaded again.
    """
    path = folder / FILE_NAME
    if not path.exists():
        return None
    try:
        with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise ArchiveError(f"{path} has another version. Run 'opv reindex'.")
            runs = [
                RunInfo(*row) for row in db.execute(f"SELECT {', '.join(_RUN_FIELDS)} FROM runs")
            ]
            contents = {
                store: Content(*values)
                for store, *values in db.execute("SELECT store, sha256, size FROM contents")
            }
    except sqlite3.Error as error:
        raise ArchiveError(f"cannot read the index {path}: {error}") from error
    return {info.run: info for info in runs}, contents


class Index:
    """Low-level access to the index. Callers serialise access between threads."""

    def __init__(self, folder: Path) -> None:
        folder.mkdir(FOLDER_MODE, parents=True, exist_ok=True)
        self.path = folder / FILE_NAME
        self._db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA synchronous = NORMAL")
        if self._db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            self._recreate()
        self._db.executescript(_LATER)
        self._db.executescript(_SCRATCH)

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "Index":
        """Start a transaction; it is rolled back if the block raises."""
        self._db.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, exc_type: type[BaseException] | None, *_: object) -> None:
        if exc_type is None:
            self._db.execute("COMMIT")
        elif self._db.in_transaction:  # SQLite ends it itself after a disk error
            self._db.execute("ROLLBACK")

    def clear(self) -> None:
        """Remove everything, inside the current transaction."""
        for table in ("items", "contents", "content_meta", "loaded", "runs", "delta", *_EXPORTS):
            self._db.execute(f"DELETE FROM {table}")

    def backup(self, target: Path) -> None:
        """Write a consistent copy with SQLite's backup API."""
        with closing(sqlite3.connect(target)) as copy:
            self._db.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")

    # --- finished runs

    def last_run(self) -> str | None:
        return self._value("SELECT max(run) FROM runs")

    def run_ids(self) -> set[str]:
        return {row[0] for row in self._db.execute("SELECT run FROM runs")}

    def finished_runs(self) -> list[RunInfo]:
        rows = self._db.execute(f"SELECT {', '.join(_RUN_FIELDS)} FROM runs ORDER BY run")
        return [RunInfo(*row) for row in rows]

    def run_totals(self, kinds: Collection[str]) -> dict[str, dict[str, int]]:
        """Count the items after each finished run and its changes.

        Only scopes that begin with one of the kinds count as items; the size is that of all.
        """
        marks = ", ".join("?" for _ in kinds)
        counted = f"substr(i.scope, 1, instr(i.scope, ':') - 1) IN ({marks})"
        # An item that changed has a row that ends and one that begins in the same run.
        begun = self._db.execute(
            f"SELECT i.valid_from_run, sum({counted}), sum(i.size), sum({counted} AND EXISTS ("
            " SELECT 1 FROM items o WHERE o.key = i.key AND o.valid_to_run = i.valid_from_run))"
            " FROM items i GROUP BY 1",
            (*kinds, *kinds),
        )
        ended = self._db.execute(
            f"SELECT i.valid_to_run, sum({counted}), sum(i.size)"
            " FROM items i WHERE i.valid_to_run IS NOT NULL GROUP BY 1",
            tuple(kinds),
        )
        begins = {run: numbers for run, *numbers in begun}
        ends = {run: numbers for run, *numbers in ended}
        items = size = 0
        totals = {}
        for run in sorted(self.run_ids()):
            new, new_size, changed = begins.get(run, (0, 0, 0))
            old, old_size = ends.get(run, (0, 0))
            items += new - old
            size += new_size - old_size
            totals[run] = {
                **{"items": items, "size": size, "added": new - changed},
                **{"changed": changed, "deleted": old - changed},
            }
        return totals

    def content_size(self) -> int:
        """Add up all contents ever recorded, also old versions and those of unfinished runs."""
        return self._value("SELECT coalesce(sum(size), 0) FROM contents")

    def item_count(self) -> int:
        return self._value("SELECT count(*) FROM items WHERE valid_to_run IS NULL")

    def apply_changes(self, info: RunInfo, changes: Iterable[Change]) -> None:
        """Advance the state by one finished run."""
        for change in changes:
            if change.entry is None:
                self._close_item(change.key, info.run)
            else:
                self._set_item(change.entry, info.run)
                self.add_content(change.entry)
        self._add_run(info)

    def check_count(self, info: RunInfo) -> None:
        """Compare the number of items after a run with what the run recorded."""
        if (count := self.item_count()) != info.items:
            raise DamagedFile(f"run {info.run}: {count} items in the index, {info.items} recorded")

    def apply_manifest(self, info: RunInfo, entries: Iterable[Entry]) -> bool:
        """Set the state to that of a manifest; return whether anything was different."""
        self._db.execute("DELETE FROM temp.seen")
        different = False
        for entry in entries:
            self._db.execute("INSERT INTO temp.seen VALUES (?)", (entry.key,))
            if self.current(entry.key) != entry:
                different = True
                self._set_item(entry, info.run)
            self.add_content(entry)
        gone = self._db.execute(
            "SELECT key FROM items WHERE valid_to_run IS NULL"
            " AND key NOT IN (SELECT key FROM temp.seen)"
        ).fetchall()
        for (key,) in gone:
            self._close_item(key, info.run)
        self._db.execute("DELETE FROM temp.seen")
        self._add_run(info)
        return different or bool(gone)

    def _add_run(self, info: RunInfo) -> None:
        marks = ", ".join("?" for _ in _RUN_FIELDS)
        self._db.execute(
            f"INSERT OR REPLACE INTO runs VALUES ({marks})",
            [getattr(info, name) for name in _RUN_FIELDS],
        )

    def _set_item(self, entry: Entry, run: str) -> None:
        self._close_item(entry.key, run)
        self._db.execute(
            f"INSERT INTO items ({_ENTRY_COLUMNS}, valid_from_run) VALUES ({_ENTRY_MARKS}, ?)",
            (*_to_row(entry), run),
        )

    def _close_item(self, key: str, run: str) -> None:
        # A row that began in this same run was never part of a finished state.
        self._db.execute("DELETE FROM items WHERE key = ? AND valid_from_run = ?", (key, run))
        self._db.execute(
            "UPDATE items SET valid_to_run = ? WHERE key = ? AND valid_to_run IS NULL", (run, key)
        )

    # --- contents

    def add_content(self, entry: Entry) -> None:
        cursor = self._db.execute(
            "INSERT OR IGNORE INTO contents VALUES (?, ?, ?, ?, ?)",
            (entry.store, entry.sha256, entry.size, entry.key, entry.source_version),
        )
        about = {name: entry.meta[name] for name in CONTENT_META if name in entry.meta}
        if about and cursor.rowcount == 1:
            self._db.execute(
                "INSERT OR REPLACE INTO content_meta VALUES (?, ?)",
                (entry.store, json.dumps(about)),
            )

    def content_meta(self, store: str) -> dict[str, Any]:
        """Return what was recorded about the content at one place."""
        text = self._value("SELECT meta FROM content_meta WHERE store = ?", store)
        return json.loads(text) if text else {}

    def is_loaded(self, run: str) -> bool:
        return self._value("SELECT 1 FROM loaded WHERE run = ?", run) is not None

    def set_loaded(self, run: str) -> None:
        self._db.execute("INSERT OR IGNORE INTO loaded VALUES (?)", (run,))

    def contents_of(self, key: str) -> Iterator[sqlite3.Row]:
        """Yield every content ever stored for an item, newest first."""
        return self._contents("key = ? ORDER BY rowid DESC", key)

    def content(self, store: str) -> sqlite3.Row | None:
        """Return the content recorded for one place."""
        return next(self._contents("store = ?", store), None)

    def all_contents(self) -> Iterator[sqlite3.Row]:
        return self._contents("true")

    def _contents(self, where: str, *values: str) -> Iterator[sqlite3.Row]:
        cursor = self._db.cursor()
        cursor.row_factory = sqlite3.Row
        return cursor.execute(f"SELECT * FROM contents WHERE {where}", values)

    # --- confirmed exports

    def known_exports(self) -> set[str]:
        return {row[0] for row in self._db.execute("SELECT export FROM exports")}

    def add_export(self, export: str, items: Iterable[tuple[str, str]]) -> None:
        self._db.executemany("INSERT OR IGNORE INTO exported VALUES (?, ?)", items)
        self._db.execute("INSERT INTO exports VALUES (?)", (export,))

    def is_exported(self, key: str, sha256: str) -> bool:
        """Tell whether somebody confirmed an export with exactly this content of an item."""
        found = self._value("SELECT 1 FROM exported WHERE key = ? AND sha256 = ?", key, sha256)
        return found is not None

    # --- items

    def current(self, key: str) -> Entry | None:
        """Return an item as of the last finished run."""
        return self._entry("SELECT {} FROM items WHERE key = ? AND valid_to_run IS NULL", key)

    def with_source_version(self, key: str, source_version: str) -> Entry | None:
        """Return the newest state of an item that had this source version."""
        return self._entry(
            "SELECT {} FROM items WHERE key = ? AND source_version = ?"
            " ORDER BY valid_from_run DESC LIMIT 1",
            key,
            source_version,
        )

    def scopes(self, prefix: str) -> list[str]:
        """Return the scopes of the items of the last finished run, by prefix."""
        rows = self._db.execute(
            "SELECT DISTINCT scope FROM items WHERE valid_to_run IS NULL"
            " AND scope >= ? AND substr(scope, 1, ?) = ? ORDER BY scope",
            (prefix, len(prefix), prefix),
        )
        return [row[0] for row in rows]

    def scope_totals(self) -> dict[str, dict[str, int]]:
        """Count the current items by scope, with their size and what is special about them."""
        rows = self._db.execute(
            "SELECT scope, count(*), sum(size), sum(special IS 'unverified'),"
            " sum(special IS 'unhashed'), sum(special IS 'placeholders')"
            f" FROM (SELECT scope, size, {_SPECIAL} AS special FROM items"
            " WHERE valid_to_run IS NULL) GROUP BY scope"
        )
        names = ("items", "size", "unverified", "unhashed", "placeholders")
        return {scope: dict(zip(names, totals, strict=True)) for scope, *totals in rows}

    # --- the run in progress

    def reset_scratch(self) -> None:
        for table in ("pending", "seen", "candidates", "complete", "deletions"):
            self._db.execute(f"DELETE FROM temp.{table}")

    def pending(self, key: str) -> Entry | None:
        """Return an item as changed by the run in progress."""
        return self._entry("SELECT {} FROM temp.pending WHERE key = ?", key)

    def add_pending(self, change: Change) -> None:
        assert change.entry is not None
        self._db.execute(
            f"INSERT OR REPLACE INTO temp.pending ({_ENTRY_COLUMNS}, op)"
            f" VALUES ({_ENTRY_MARKS}, ?)",
            (*_to_row(change.entry), change.op),
        )

    def add_seen(self, key: str) -> None:
        self._db.execute("INSERT OR IGNORE INTO temp.seen VALUES (?)", (key,))

    def add_candidate(self, key: str) -> None:
        self._db.execute("INSERT OR IGNORE INTO temp.candidates VALUES (?)", (key,))

    def add_complete_scope(self, scope: str) -> None:
        self._db.execute("INSERT OR IGNORE INTO temp.complete VALUES (?)", (scope,))

    def deletions(self) -> Iterator[Entry]:
        """Decide which items this run deletes: candidates that were not seen anywhere.

        Yields their last state, sorted by key.
        """
        self._db.execute("DELETE FROM temp.deletions")
        self._db.execute(
            "INSERT INTO temp.deletions SELECT key FROM items WHERE valid_to_run IS NULL"
            " AND (key IN (SELECT key FROM temp.candidates)"
            "      OR scope IN (SELECT scope FROM temp.complete))"
            " AND key NOT IN (SELECT key FROM temp.seen)"
        )
        rows = self._db.execute(
            f"SELECT {_ENTRY_COLUMNS} FROM items WHERE valid_to_run IS NULL"
            " AND key IN (SELECT key FROM temp.deletions) ORDER BY key"
        )
        return (_from_row(row) for row in rows)

    def new_state(self) -> Iterator[Entry]:
        """Yield the full state after the run in progress, sorted by key."""
        rows = self._db.execute(
            f"SELECT {_ENTRY_COLUMNS} FROM items WHERE valid_to_run IS NULL"
            " AND key NOT IN (SELECT key FROM temp.pending)"
            " AND key NOT IN (SELECT key FROM temp.deletions)"
            f" UNION ALL SELECT {_ENTRY_COLUMNS} FROM temp.pending ORDER BY key"
        )
        return (_from_row(row) for row in rows)

    def items_after(self, scope: str, key: str, limit: int) -> list[Entry]:
        """Return items of a scope in key order, as changed by the run in progress."""
        rows = self._db.execute(
            f"SELECT {_ENTRY_COLUMNS} FROM items WHERE valid_to_run IS NULL"
            " AND scope = ?1 AND key > ?2 AND key NOT IN (SELECT key FROM temp.pending)"
            f" UNION ALL SELECT {_ENTRY_COLUMNS} FROM temp.pending WHERE scope = ?1 AND key > ?2"
            " ORDER BY key LIMIT ?3",
            (scope, key, limit),
        )
        return [_from_row(row) for row in rows]

    def scope_changes(self) -> list[tuple[str, str, int]]:
        """Count the changes of the run in progress by scope and operation.

        Needs the result of ``deletions``, and must be called before the run is applied.
        """
        return self._db.execute(
            "SELECT scope, op, count(*) FROM temp.pending GROUP BY scope, op"
            " UNION ALL SELECT scope, 'deleted', count(*) FROM items"
            " WHERE valid_to_run IS NULL AND key IN (SELECT key FROM temp.deletions)"
            " GROUP BY scope"
        ).fetchall()

    def scope_news(self) -> list[tuple[str, str, int]]:
        """Count what became special in the run in progress, by scope and counter.

        Must be called before the run is applied.
        """
        return self._db.execute(
            "SELECT scope, 'new_' || special, count(*)"
            f" FROM (SELECT key, scope, {_SPECIAL} AS special FROM temp.pending) p"
            " WHERE special IS NOT NULL AND NOT EXISTS (SELECT 1 FROM items"
            f" WHERE key = p.key AND valid_to_run IS NULL AND {_SPECIAL} IS p.special)"
            " GROUP BY scope, special"
        ).fetchall()

    def new_counts(self) -> dict[str, int]:
        """Count the items and changes of the run in progress."""
        ops = dict(self._db.execute("SELECT op, count(*) FROM temp.pending GROUP BY op"))
        deleted = self._value("SELECT count(*) FROM temp.deletions")
        added = ops.get("added", 0)
        return {
            "items": self.item_count() + added - deleted,
            "added": added,
            "changed": ops.get("changed", 0),
            "deleted": deleted,
        }

    # --- delta links

    def delta_link(self, name: str) -> str | None:
        return self._value("SELECT link FROM delta WHERE name = ?", name)

    def set_delta_link(self, name: str, link: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO delta VALUES (?, ?)", (name, link))

    # --- helpers

    def _value(self, query: str, *values: str) -> Any:  # noqa: ANN401
        row = self._db.execute(query, values).fetchone()
        return None if row is None else row[0]

    def _entry(self, query: str, *values: str) -> Entry | None:
        row = self._db.execute(query.format(_ENTRY_COLUMNS), values).fetchone()
        return None if row is None else _from_row(row)

    def _recreate(self) -> None:
        """Start with an empty index; its content is loaded again from ``runs/``."""
        tables = self._db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        for (table,) in tables:
            self._db.execute(f'DROP TABLE "{table}"')
        self._db.executescript(_SCHEMA)


def _to_row(entry: Entry) -> tuple[Any, ...]:
    *values, meta = (getattr(entry, name) for name in ENTRY_FIELDS)
    return (*values, json.dumps(meta, ensure_ascii=False, sort_keys=True))


def _from_row(row: tuple[Any, ...]) -> Entry:
    *values, meta = row
    return Entry(*values, json.loads(meta))
