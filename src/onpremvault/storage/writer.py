"""Writing content into ``store/`` in batches (group commit, see ADR 0001)."""

import hashlib
import os
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from onpremvault.storage.disk import READ_ONLY, Disk
from onpremvault.storage.errors import ArchiveError
from onpremvault.storage.format import Change
from onpremvault.storage.index import Index
from onpremvault.storage.names import TEMP_PREFIX, version_path, with_suffix

BATCH_ITEMS = 200
BATCH_SECONDS = 2.0
CHUNK_SIZE = 1 << 20


@dataclass(frozen=True)
class Temporary:
    """Content received but not yet part of the archive."""

    path: Path
    sha256: str
    size: int


@dataclass(frozen=True)
class Location:
    """Where content is or will be, relative to ``store/``."""

    store: str
    version_store: str


@dataclass(frozen=True)
class _Staged:
    change: Change
    temporary: Path | None  # None if the content is already in the store


class Batch:
    """Collects changes and makes them durable together.

    ``record`` receives the changes once their content is durable, and must append them to
    the change list. All methods except ``receive`` need the archive's thread lock.
    """

    def __init__(
        self,
        disk: Disk,
        store: Path,
        run_id: str,
        index: Index,
        record: Callable[[list[Change]], None],
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._disk = disk
        self._store = store
        self._run_id = run_id
        self._index = index
        self._record = record
        self._monotonic = monotonic
        self._staged: list[_Staged] = []
        self._stores: set[str] = set()
        self._keys: set[str] = set()
        self._folders: set[Path] = set()  # to fsync because something was created in them
        self._started = 0.0

    def prepare_folder(self, path: str) -> str:
        """Create the folder for ``path`` and return the path to use inside the store.

        A name that is taken by a file cannot be a folder; it then gets a suffix.
        """
        folder = ""
        for part in path.split("/")[:-1]:
            candidate = folder + part
            while self._is_file(candidate):
                candidate += "~folder"
            folder = candidate + "/"
        self._folders.update(self._disk.make_folder(self._store / folder))
        return folder + path.rpartition("/")[2]

    def receive(self, path: str, stream: BinaryIO, modified: datetime) -> Temporary:
        """Write a stream to a temporary file next to ``path``. Needs no lock."""
        temporary = (self._store / path).with_name(TEMP_PREFIX + secrets.token_hex(8))
        digest, size = hashlib.sha256(), 0
        try:
            with self._disk.create(temporary, READ_ONLY) as file:
                while chunk := stream.read(CHUNK_SIZE):
                    file.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
            os.utime(temporary, (modified.timestamp(), modified.timestamp()))
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return Temporary(temporary, digest.hexdigest(), size)

    def location_for(self, key: str, path: str, sha256: str) -> tuple[Location, bool]:
        """Choose where content goes; the second value tells whether it is already there."""
        for row in self._index.contents_of(key):
            if row["sha256"] == sha256 and self._occupies_store(row):
                return Location(row["store"], row["version_store"]), True
        while (self._store / path).is_dir():
            path = with_suffix(path, "file")
        version_store = version_path(path, self._run_id, sha256)
        if row := self._index.content(version_store):
            return Location(row["store"], version_store), True
        return Location(path, version_store), False

    def conflicts(self, key: str, path: str) -> bool:
        """Tell whether the batch must be committed before this item can be handled."""
        return key in self._keys or path.casefold() in self._stores

    def add(self, change: Change, temporary: Path | None) -> None:
        """Add a change, and commit the batch if it is large or old enough."""
        assert change.entry is not None
        if not self._staged:
            self._started = self._monotonic()
        self._staged.append(_Staged(change, temporary))
        self._keys.add(change.key)
        if temporary:
            self._stores.add(change.entry.store.casefold())
        if len(self._staged) >= BATCH_ITEMS or self._monotonic() - self._started >= BATCH_SECONDS:
            self.commit()

    def commit(self) -> None:
        """Make everything in the batch durable, then record it."""
        if not self._staged:
            return
        new = [
            (staged.temporary, staged.change.entry)
            for staged in self._staged
            if staged.temporary and staged.change.entry
        ]
        for temporary, _ in new:
            self._disk.sync_file(temporary)

        renames: list[tuple[Path, Path]] = []
        version_folders: set[Path] = set()
        for temporary, entry in new:
            target = self._store / entry.store
            if os.path.lexists(target):
                version_store, sha256 = self._identify(target)
                if version_store is None and sha256 == entry.sha256:
                    self._disk.unlink(temporary)  # already here since a crash
                    continue
                version_folders.update(self._move_away(target, version_store, sha256))
            renames.append((temporary, target))
        for folder in sorted(version_folders):
            self._disk.sync_folder(folder)

        for temporary, target in renames:
            self._disk.rename(temporary, target)
        for folder in sorted(self._folders | {temporary.parent for temporary, _ in new}):
            self._disk.sync_folder(folder)

        self._record([staged.change for staged in self._staged])
        self._staged.clear()
        self._stores.clear()
        self._keys.clear()
        self._folders.clear()

    def _identify(self, target: Path) -> tuple[str | None, str | None]:
        """Find out which content is at ``target``: its reserved place, or else its hash."""
        store = target.relative_to(self._store).as_posix()
        for row in self._index.contents_at(store):
            if self._occupies_store(row):
                return row["version_store"], None
        # Not known under this name: left by a crash, or a name that differs only in case.
        with target.open("rb") as file:
            sha256 = hashlib.file_digest(file, "sha256").hexdigest()
        for row in self._index.contents_with_hash(sha256):
            if row["store"].casefold() == store.casefold() and self._occupies_store(row):
                return row["version_store"], sha256
        return None, sha256

    def _move_away(self, target: Path, version_store: str | None, sha256: str | None) -> list[Path]:
        """Move the file at ``target`` to ``.versions/``; return the folders to fsync."""
        if version_store is None:
            assert sha256 is not None
            store = target.relative_to(self._store).as_posix()
            version_store = self._free_version_path(store, sha256)
        destination = self._store / version_store
        folders = self._disk.make_folder(destination.parent)
        self._disk.rename(target, destination)
        return [*folders, destination.parent]

    def _free_version_path(self, store: str, sha256: str) -> str:
        """Return an unused name for content that no change list knows."""
        first = version_path(store, self._run_id, sha256)
        for name in (first, *(with_suffix(first, str(n)) for n in range(2, 100))):
            if not os.path.lexists(self._store / name):
                return name
        raise ArchiveError(f"cannot find a free name for {store}")

    def _occupies_store(self, row: sqlite3.Row) -> bool:
        """Tell whether this content is still at the place where it was written."""
        if os.path.lexists(self._store / row["version_store"]):
            return False
        try:
            return (self._store / row["store"]).stat().st_size == row["size"]
        except (FileNotFoundError, NotADirectoryError):
            return False

    def _is_file(self, path: str) -> bool:
        return (
            path.casefold() in self._stores
            or os.path.lexists(self._store / path)
            and not (self._store / path).is_dir()
        )
