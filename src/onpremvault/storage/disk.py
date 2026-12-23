"""Every durable change to the data disk goes through ``Disk``.

Keeping these few operations in one place lets tests stop at any of them and simulate a
power failure.
"""

import errno
import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

FOLDER_MODE = 0o750
READ_ONLY = 0o444
WRITABLE = 0o640


class Disk:
    """Plain filesystem operations with explicit fsync and modes that ignore the umask."""

    def make_folder(self, path: Path, root: Path) -> list[Path]:
        """Create a folder and its parents below ``root``; return the parents to fsync.

        Never creates ``root``: if it is gone, the disk was unmounted, and everything would
        go to the disk below it.
        """
        missing = []
        while not path.is_dir():
            if path == root or root not in path.parents:
                raise FileNotFoundError(
                    errno.ENOENT, "The folder has disappeared. Is the disk mounted?", str(root)
                )
            missing.append(path)
            path = path.parent
        for folder in reversed(missing):
            folder.mkdir()
            folder.chmod(FOLDER_MODE)
        return [folder.parent for folder in missing]

    def create(self, path: Path, mode: int = WRITABLE) -> BinaryIO:
        """Create a new file for writing; it must not exist."""
        file = path.open("xb")
        os.fchmod(file.fileno(), mode)
        return file

    def sync_file(self, path: Path) -> None:
        """Make the content of a file durable."""
        _fsync(path)

    def sync_folder(self, path: Path) -> None:
        """Make creations and renames in a folder durable."""
        _fsync(path)

    def rename(self, source: Path, target: Path) -> None:
        """Rename a file; never replaces an existing one.

        The check is not atomic, which is fine because there is only one writer.
        """
        if os.path.lexists(target):
            raise FileExistsError(f"refusing to replace {target}")
        source.rename(target)

    def replace(self, source: Path, target: Path) -> None:
        """Rename a file over an existing one. Only for ``.system/``, never for content."""
        source.replace(target)

    def append(self, file: BinaryIO, content: bytes) -> None:
        """Append to an open file and make it durable."""
        with _naming(Path(file.name)):
            file.write(content)
            file.flush()
            os.fsync(file.fileno())

    def read(self, path: Path) -> bytes:
        """Read a small file, if possible from the disk and not from memory."""
        with path.open("rb") as file, _naming(path):
            os.posix_fadvise(file.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            return file.read()

    def free_space(self, path: Path) -> int | None:
        """Return the bytes that this user may still write; None if unknown."""
        status = os.statvfs(path)
        return status.f_bavail * status.f_frsize if status.f_blocks else None

    def link(self, source: Path, target: Path) -> None:
        """Create a hardlink."""
        os.link(source, target)

    def unlink(self, path: Path) -> None:
        """Remove a file."""
        path.unlink()

    def write_atomic(
        self, path: Path, chunks: Iterable[bytes], *, mode: int = READ_ONLY, replace: bool = False
    ) -> None:
        """Write a whole file so that it either exists completely or not at all."""
        temporary = path.with_name(f".tmp-{path.name}")
        temporary.unlink(missing_ok=True)
        with self.create(temporary, mode) as file, _naming(temporary):
            for chunk in chunks:
                file.write(chunk)
        self.sync_file(temporary)
        if replace:
            self.replace(temporary, path)
        else:
            self.rename(temporary, path)
        self.sync_folder(path.parent)


def _fsync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        with _naming(path):
            os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def _naming(path: Path) -> Iterator[None]:
    """Add the path to errors of operations on open files, which do not know it."""
    try:
        yield
    except OSError as error:
        if error.filename is None:
            error.filename = str(path)
        raise
