"""Writing content into ``store/`` in batches (group commit, see ADR 0001).

A file in ``store/`` is written once, under a new name. This module never renames, replaces or
removes one; it only removes its own temporary files.
"""

import hashlib
import os
import secrets
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from onpremvault.storage.disk import READ_ONLY, Disk
from onpremvault.storage.errors import ArchiveError
from onpremvault.storage.format import Change
from onpremvault.storage.index import Index
from onpremvault.storage.names import TEMP_PREFIX, version_path, with_suffix

BATCH_ITEMS = 200
BATCH_SECONDS = 2.0


class Incoming:
    """Content that is being received into a temporary file next to its future place.

    Used by one thread at a time. It becomes part of the archive with ``Run.add``; otherwise it
    must be given to ``Run.discard``.
    """

    def __init__(self, disk: Disk, path: Path, expected: int) -> None:
        self.path = path
        self.expected = expected  # bytes, as announced by the source; 0 if unknown
        self.size = 0
        self._digest = hashlib.sha256()
        self._file = disk.create(path, READ_ONLY)

    @property
    def sha256(self) -> str:
        return self._digest.hexdigest()

    def write(self, chunk: bytes) -> None:
        self._file.write(chunk)
        self._digest.update(chunk)
        self.size += len(chunk)

    def restart(self) -> None:
        """Forget what was received so far."""
        self._file.seek(0)
        self._file.truncate()
        self._digest = hashlib.sha256()
        self.size = 0

    def close(self, modified: datetime) -> None:
        self._file.close()
        os.utime(self.path, (modified.timestamp(), modified.timestamp()))

    def discard(self) -> None:
        """Remove the temporary file, as far as the disk still allows it."""
        with suppress(OSError):  # the error that led here matters
            self._file.close()
        with suppress(OSError):
            self.path.unlink(missing_ok=True)


@dataclass(frozen=True)
class _Staged:
    change: Change
    temporary: Path | None  # None if the content is already in the store


class Batch:
    """Collects changes and makes them durable together.

    ``record`` receives the changes once their content is durable, and must append them to
    the change list. All methods need the archive's thread lock.
    """

    def __init__(
        self,
        disk: Disk,
        store: Path,
        run_id: str,
        index: Index,
        record: Callable[[list[Change]], None],
        monotonic: Callable[[], float] = time.monotonic,
        check_space: Callable[[], None] = lambda: None,
    ) -> None:
        self._disk = disk
        self._store = store
        self._run_id = run_id
        self._index = index
        self._record = record
        self._monotonic = monotonic
        self._check_space = check_space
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
        self._folders.update(self._disk.make_folder(self._store / folder, self._store))
        return folder + path.rpartition("/")[2]

    def receive(self, path: str, expected: int) -> Incoming:
        """Create a temporary file next to ``path``, whose folder was prepared."""
        temporary = (self._store / path).with_name(TEMP_PREFIX + secrets.token_hex(8))
        return Incoming(self._disk, temporary, expected)

    def place_for(self, key: str, path: str, content: Incoming) -> tuple[str, bool]:
        """Choose where content goes; the second value tells whether it is already there.

        A place that is recorded for other content, or taken by anything else, is never used.
        """
        now = self._index.pending(key) or self._index.current(key)
        if now and now.sha256 == content.sha256 and self._is_intact(now.store, content.size):
            return now.store, True
        for row in self._index.contents_of(key):
            if row["sha256"] == content.sha256 and self._is_intact(row["store"], content.size):
                return row["store"], True
        while (self._store / path).is_dir():
            path = with_suffix(path, "file")
        for candidate in self._names(path, content.sha256):
            if candidate.casefold() in self._stores:
                self.commit()
            recorded = self._index.content(candidate)
            if recorded and recorded["sha256"] != content.sha256:
                continue
            if not os.path.lexists(self._store / candidate):
                return candidate, False
            if recorded:
                if self._is_intact(candidate, content.size):
                    return candidate, True
            elif self._adopt(self._store / candidate, content.sha256):
                return candidate, True
        raise ArchiveError(f"cannot find a free name for {path}")

    def is_staged(self, key: str) -> bool:
        """Tell whether the batch must be committed before this item can be handled."""
        return key in self._keys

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
        self._check_space()
        new = [
            (staged.temporary, self._store / staged.change.entry.store)
            for staged in self._staged
            if staged.temporary and staged.change.entry
        ]
        for temporary, _ in new:
            self._disk.sync_file(temporary)
        for temporary, target in new:
            self._disk.rename(temporary, target)  # fails if the name exists
        for folder in sorted(self._folders | {target.parent for _, target in new}):
            self._disk.sync_folder(folder)

        self._record([staged.change for staged in self._staged])
        self._staged.clear()
        self._stores.clear()
        self._keys.clear()
        self._folders.clear()

    def _names(self, path: str, sha256: str) -> Iterator[str]:
        """Yield the names to try for new content, the best one first."""
        yield path
        for number in range(1, 1000):
            yield version_path(path, self._run_id, sha256, number)

    def _adopt(self, target: Path, sha256: str) -> bool:
        """Use a file that no record names, left by a crash, if it has the right content."""
        if not stat.S_ISREG(target.lstat().st_mode):
            return False
        with target.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != sha256:
                return False
        target.chmod(READ_ONLY)
        self._disk.sync_file(target)
        self._folders.add(target.parent)
        return True

    def _is_intact(self, store: str, size: int) -> bool:
        """Tell whether recorded content is still there, as far as its size shows."""
        try:
            status = (self._store / store).lstat()
        except (FileNotFoundError, NotADirectoryError):
            return False
        return stat.S_ISREG(status.st_mode) and status.st_size == size

    def _is_file(self, path: str) -> bool:
        return (
            path.casefold() in self._stores
            or os.path.lexists(self._store / path)
            and not (self._store / path).is_dir()
        )
