"""One backup run: what changed, and how it becomes part of the archive."""

import errno
import hashlib
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from onpremvault.storage.disk import READ_ONLY, WRITABLE, Disk
from onpremvault.storage.errors import ArchiveError
from onpremvault.storage.format import (
    ADDED,
    CHANGES,
    MANIFEST,
    RUN_FILE,
    Change,
    Entry,
    Item,
    RunInfo,
    manifest_chunks,
    read_changes,
    utc_text,
)
from onpremvault.storage.index import Index
from onpremvault.storage.names import safe_path
from onpremvault.storage.writer import Batch, Location

log = logging.getLogger(__name__)

PAGE = 1000


@dataclass
class ScopeSummary:
    """One scope after a run: its current items, and what the run changed."""

    items: int = 0
    size: int = 0
    added: int = 0
    changed: int = 0
    deleted: int = 0


@dataclass(frozen=True)
class RunSummary:
    """The result of a finished run."""

    run_id: str
    items: int
    added: int
    changed: int
    deleted: int
    errors: int
    scopes: dict[str, ScopeSummary] = field(default_factory=dict)


class Run:
    """Records the state of the source. Methods may be called from several threads.

    Nothing counts until ``finish_run``. An item that is never mentioned keeps its state.
    """

    def __init__(
        self,
        disk: Disk,
        data: Path,
        run_id: str,
        index: Index,
        *,
        started: datetime,
        clock: Callable[[], datetime],
        links: bool,
        on_finished: Callable[[RunInfo], None],
    ) -> None:
        self.run_id = run_id
        self._disk = disk
        self._store = data / "store"
        self._folder = data / "runs" / run_id
        self._index = index
        self._started = started
        self._clock = clock
        self._links = links
        self._on_finished = on_finished
        self._lock = threading.RLock()
        self._open = True
        self._errors = 0
        self._lines = 0
        self._digest = hashlib.sha256()
        self._delta_links: dict[str, str] = {}
        index.reset_scratch()
        disk.make_folder(self._folder)
        disk.sync_folder(self._folder.parent)
        self._changes = disk.create(self._folder / CHANGES, WRITABLE)
        disk.sync_folder(self._folder)
        self._batch = Batch(disk, self._store, run_id, index, self._record)

    # --- items

    def reuse(self, item: Item) -> bool:
        """Use content stored earlier for this item and source version, if there is any.

        Returns False if the content must be downloaded and given to ``put_item``.
        """
        with self._working():
            if self._batch.conflicts(item.key, ""):
                self._batch.commit()
            known = self._index.pending(item.key)
            if known is None or known.source_version != item.source_version:
                known = self._index.with_source_version(item.key, item.source_version)
            if known:
                location, sha256, size = _location(known), known.sha256, known.size
            else:
                row = next(
                    (
                        row
                        for row in self._index.contents_of(item.key)
                        if row["source_version"] == item.source_version
                    ),
                    None,
                )
                if row is None:
                    return False
                location = Location(row["store"], row["version_store"])
                sha256, size = row["sha256"], row["size"]
            self._add(item, location, sha256, size, None)
            return True

    def put_item(self, item: Item, stream: BinaryIO) -> None:
        """Store the content of an item."""
        with self._working():
            path = self._batch.prepare_folder(safe_path(item.path))
        temporary = self._batch.receive(path, stream, item.modified)
        with self._working():
            if self._batch.conflicts(item.key, path):
                self._batch.commit()
            location, stored = self._find_location(item.key, path, temporary.sha256)
            if self._batch.conflicts(item.key, location.store):
                self._batch.commit()
            if stored:
                self._disk.unlink(temporary.path)
            self._add(
                item,
                location,
                temporary.sha256,
                temporary.size,
                None if stored else temporary.path,
            )

    def mark_present(self, key: str) -> None:
        """Note that an item still exists unchanged."""
        with self._working():
            if self._index.current(key) is None and self._index.pending(key) is None:
                raise KeyError(key)
            self._index.add_seen(key)

    def mark_deleted(self, key: str) -> None:
        """Note that an item was removed from its scope.

        It counts as deleted only if the run does not see it anywhere else.
        """
        with self._working():
            self._index.add_candidate(key)

    def scope_complete(self, scope: str) -> None:
        """Note that all items of a scope were listed; the others have been deleted."""
        with self._working():
            self._index.add_complete_scope(scope)

    def record_error(self, key: str, message: str) -> None:
        """Note that an existing item could not be stored; it keeps its previous state."""
        with self._working():
            self._errors += 1
            self._index.add_seen(key)
        log.error("%s: %s", key, message)

    def scopes(self, prefix: str) -> list[str]:
        """Return the scopes that had items when the run started, by prefix."""
        with self._working():
            return self._index.scopes(prefix)

    def items(self, scope: str) -> Iterator[Item]:
        """Yield the items of a scope, including what this run changed so far.

        Items may be stored or reused while iterating. Items marked as deleted are included,
        because deletions are decided only at the end.
        """
        key = ""
        while True:
            with self._working():
                self._batch.commit()
                page = self._index.items_after(scope, key, PAGE)
            for entry in page:
                yield _item(entry)
            if len(page) < PAGE:
                return
            key = page[-1].key

    def set_delta_link(self, name: str, link: str) -> None:
        """Remember where the next run continues; saved only when this run finishes."""
        with self._working():
            self._delta_links[name] = link

    # --- the end

    def finish_run(self) -> RunSummary:
        """Make the run count and return its summary."""
        with self._working():
            self._batch.commit()
            deletions = self._index.deletions()
            if deletions:
                self._append([Change("deleted", key) for key in deletions])
            self._changes.close()
            (self._folder / CHANGES).chmod(READ_ONLY)
            if self._links:
                self._create_added()

            info = RunInfo(
                run=self.run_id,
                started=utc_text(self._started),
                finished=utc_text(self._clock()),
                errors=self._errors,
                changes_lines=self._lines,
                changes_sha256=self._digest.hexdigest(),
                **self._index.new_counts(),
            )
            self._disk.write_atomic(
                self._folder / MANIFEST, manifest_chunks(info, self._index.new_state())
            )
            self._disk.write_atomic(self._folder / RUN_FILE, [info.to_json()])
            # The run counts from here on.
            changes = self._index.scope_changes()
            with self._index:
                self._index.apply_changes(info, read_changes(self._folder, info))
                self._index.check_count(info)
                for name, link in self._delta_links.items():
                    self._index.set_delta_link(name, link)
            scopes = {
                scope: ScopeSummary(*sizes) for scope, sizes in self._index.scope_sizes().items()
            }
            for scope, op, count in changes:
                setattr(scopes.setdefault(scope, ScopeSummary()), op, count)
            self._open = False
        self._on_finished(info)
        return RunSummary(
            info.run, info.items, info.added, info.changed, info.deleted, info.errors, scopes
        )

    def abandon(self) -> None:
        """Stop without finishing. Touches nothing; the next run continues from here."""
        self._open = False
        self._changes.close()

    # --- internals

    def _working(self) -> "_Working":
        return _Working(self)

    def _find_location(self, key: str, path: str, sha256: str) -> tuple[Location, bool]:
        """Choose the place for new content, preferring content the item already has."""
        now = self._index.pending(key) or self._index.current(key)
        if now and now.sha256 == sha256:
            return _location(now), True
        return self._batch.location_for(key, path, sha256)

    def _add(
        self, item: Item, location: Location, sha256: str, size: int, temporary: Path | None
    ) -> None:
        """Add an item to the batch, unless nothing about it changed."""
        entry = Entry(
            key=item.key,
            scope=item.scope,
            kind=item.kind,
            path=safe_path(item.path),
            store=location.store,
            version_store=location.version_store,
            sha256=sha256,
            size=size,
            modified=utc_text(item.modified),
            source_version=item.source_version,
            meta=item.meta,
        )
        self._index.add_seen(item.key)
        previous = self._index.current(item.key)
        if (self._index.pending(item.key) or previous) == entry:
            return
        new_content = previous is None or previous.version_store != entry.version_store
        change = Change("changed" if previous else "added", item.key, entry, new_content)
        self._batch.add(change, temporary)

    def _record(self, changes: list[Change]) -> None:
        """Append changes with durable content to the change list and the index."""
        self._append(changes)
        with self._index:
            for change in changes:
                assert change.entry is not None
                self._index.add_content(change.entry)
                self._index.add_pending(change)

    def _append(self, changes: list[Change]) -> None:
        lines = b"".join(change.to_line() for change in changes)
        self._disk.append(self._changes, lines)
        self._digest.update(lines)
        self._lines += len(changes)

    def _create_added(self) -> None:
        """Link new content into ``added/``; without hardlinks there is no such folder."""
        folder = self._folder / ADDED
        for change in read_changes(self._folder):
            if change.entry is None or not change.new_content:
                continue
            target = folder / change.entry.path
            try:
                self._disk.make_folder(target.parent)
                self._disk.link(find_content(self._store, change.entry), target)
            except (FileExistsError, NotADirectoryError):
                continue  # two items with one path; the folder is only a convenience
            except OSError as error:
                log.info("no added/ folder: %s", errno.errorcode.get(error.errno or 0, error))
                remove_added(folder)
                return


class _Working:
    """Holds the run's lock; an error inside a batch or at the end makes the run unusable."""

    def __init__(self, run: Run) -> None:
        self._run = run

    def __enter__(self) -> None:
        self._run._lock.acquire()
        if not self._run._open:
            self._run._lock.release()
            raise ArchiveError(f"run {self._run.run_id} is no longer open")

    def __exit__(self, exc_type: type[BaseException] | None, *_: object) -> None:
        if exc_type is not None and not issubclass(exc_type, KeyError):
            self._run.abandon()
        self._run._lock.release()


def find_content(store: Path, entry: Entry) -> Path:
    """Return where the content of an entry is now (ADR 0001, "Finding content")."""
    moved = store / entry.version_store
    return moved if moved.exists() else store / entry.store


def remove_added(folder: Path) -> None:
    """Remove an ``added/`` folder: only hardlinks, the content stays in ``store/``."""
    if not folder.is_dir():
        return
    for path, folders, files in folder.walk(top_down=False):
        for name in files:
            (path / name).unlink()
        for name in folders:
            (path / name).rmdir()
    with suppress(FileNotFoundError):
        folder.rmdir()


def _item(entry: Entry) -> Item:
    return Item(
        key=entry.key,
        scope=entry.scope,
        kind=entry.kind,
        path=entry.path,
        modified=datetime.fromisoformat(entry.modified),
        source_version=entry.source_version,
        meta=entry.meta,
    )


def _location(entry: Entry) -> Location:
    return Location(entry.store, entry.version_store)
