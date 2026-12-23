"""A disk that stops at a chosen operation and then loses what was not yet durable."""

import errno
import os
from pathlib import Path
from typing import BinaryIO

from onpremvault.storage.disk import WRITABLE, Disk


class PowerFailure(BaseException):
    """Not an ``Exception``, so that no error handling in the code can catch it."""


class CrashingDisk(Disk):
    """Counts operations and fails at number ``crash_at`` (never if it is None).

    ``fail`` then applies what a power failure may do to operations without fsync. Content
    that was not synced is always lost. Creations and renames in folders that were not
    synced are either all undone or all kept, because a filesystem may do both.
    """

    def __init__(self, crash_at: int | None = None) -> None:
        self.crash_at = crash_at
        self.operations: list[tuple[str, Path]] = []
        self._unsynced_files: dict[int, Path] = {}
        self._undo: list[tuple[Path, Path | None]] = []  # (created or new name, old name)
        self._appended: tuple[Path, int] | None = None

    def _step(self, name: str, path: Path) -> None:
        self.operations.append((name, path))
        if len(self.operations) == self.crash_at:
            raise PowerFailure

    def create(self, path: Path, mode: int = WRITABLE) -> BinaryIO:
        self._step("create", path)
        file = super().create(path, mode)
        self._unsynced_files[path.stat().st_ino] = path
        self._undo.append((path, None))
        return file

    def sync_file(self, path: Path) -> None:
        self._step("sync_file", path)
        super().sync_file(path)
        self._unsynced_files.pop(path.stat().st_ino, None)

    def sync_folder(self, path: Path) -> None:
        self._step("sync_folder", path)
        super().sync_folder(path)
        self._undo = [entry for entry in self._undo if entry[0].parent != path]

    def rename(self, source: Path, target: Path) -> None:
        self._step("rename", target)
        super().rename(source, target)
        if (inode := target.stat().st_ino) in self._unsynced_files:
            self._unsynced_files[inode] = target
        self._undo.append((target, source))

    def append(self, file: BinaryIO, content: bytes) -> None:
        path = Path(file.name)
        self._unsynced_files.pop(path.stat().st_ino, None)
        self._appended = (path, path.stat().st_size + len(content) // 2)
        file.write(content)
        file.flush()
        self._step("append", path)
        self._appended = None

    def link(self, source: Path, target: Path) -> None:
        self._step("link", target)
        super().link(source, target)

    def unlink(self, path: Path) -> None:
        self._step("unlink", path)
        super().unlink(path)

    def fail(self, *, keep_names: bool) -> None:
        """Turn the folder into what the next start may find."""
        if self._appended:  # half of the last append arrived
            os.truncate(*self._appended)
        for path in self._unsynced_files.values():
            if path.exists():
                path.chmod(0o644)
                os.truncate(path, 0)
        if not keep_names:
            for new, old in reversed(self._undo):
                if not new.exists():
                    continue
                if old is None:
                    new.unlink()
                else:
                    new.rename(old)


class FailingDisk(Disk):
    """Counts operations; number ``fail_at`` raises an error, and so do all later ones.

    With ``once`` the later ones work again, as after a short interruption.
    """

    def __init__(
        self, fail_at: int | None = None, code: int = errno.EIO, *, once: bool = False
    ) -> None:
        self.fail_at, self.code, self.once = fail_at, code, once
        self.count = 0

    def _step(self, path: Path) -> None:
        self.count += 1
        if self.fail_at is None or self.count < self.fail_at:
            return
        if self.count == self.fail_at or not self.once:
            raise OSError(self.code, os.strerror(self.code), str(path))

    def make_folder(self, path: Path, root: Path) -> list[Path]:
        self._step(path)
        return super().make_folder(path, root)

    def create(self, path: Path, mode: int = WRITABLE) -> BinaryIO:
        self._step(path)
        return super().create(path, mode)

    def sync_file(self, path: Path) -> None:
        self._step(path)
        super().sync_file(path)

    def sync_folder(self, path: Path) -> None:
        self._step(path)
        super().sync_folder(path)

    def rename(self, source: Path, target: Path) -> None:
        self._step(target)
        super().rename(source, target)

    def replace(self, source: Path, target: Path) -> None:
        self._step(target)
        super().replace(source, target)

    def append(self, file: BinaryIO, content: bytes) -> None:
        self._step(Path(file.name))
        super().append(file, content)

    def read(self, path: Path) -> bytes:
        self._step(path)
        return super().read(path)

    def free_space(self, path: Path) -> int | None:
        self._step(path)
        return super().free_space(path)

    def link(self, source: Path, target: Path) -> None:
        self._step(target)
        super().link(source, target)

    def unlink(self, path: Path) -> None:
        self._step(path)
        super().unlink(path)
