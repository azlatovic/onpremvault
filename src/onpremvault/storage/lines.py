"""Files in ``.system/`` to which lines are only added, outside of a run."""

import errno
import fcntl
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path

from onpremvault.storage.disk import WRITABLE, Disk
from onpremvault.storage.errors import ArchiveError, WrongArchive
from onpremvault.storage.guard import (
    Guard,
    check_identity,
    check_mount,
    read_marker,
    tenant_problem,
)


def check_right_archive(data: Path, guard: Guard) -> None:
    """Raise ``ArchiveError`` unless this is the expected archive, on its disk."""
    check_mount(data, guard)
    check_identity(data, guard)
    if problem := tenant_problem(data, read_marker(data) or {}, guard.tenant_id):
        raise WrongArchive(problem)


def add_line(
    data: Path,
    guard: Guard,
    name: Path,
    entry: Mapping[str, object],
    disk: Disk | None = None,
    *,
    busy: str,
    wait: float = 0.0,
) -> None:
    """Add a line and make it durable, or raise ``ArchiveError`` or ``OSError``.

    The lock of the archive is not needed: a backup holds it for hours. The file has its own; if
    another process has it for longer than ``wait`` seconds, ``busy`` is the error.
    """
    disk = disk or Disk()
    check_right_archive(data, guard)
    path = data / name
    line = json.dumps(dict(entry), ensure_ascii=False).encode() + b"\n"
    if not path.exists():
        try:
            disk.create(path, WRITABLE).close()
        except FileExistsError:
            pass  # another process was faster
    with path.open("r+b") as file:
        _lock(file.fileno(), busy, wait)
        end = file.seek(0, os.SEEK_END)
        if end:
            file.seek(end - 1)
            if file.read(1) != b"\n":  # a power failure; the rest of that line stays as it is
                line = b"\n" + line
        disk.append(file, line)
    disk.sync_folder(path.parent)


def _lock(descriptor: int, busy: str, wait: float) -> None:
    end = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as error:
            if error.errno not in (errno.EWOULDBLOCK, errno.EACCES):
                raise
        if time.monotonic() >= end:
            raise ArchiveError(busy)
        time.sleep(0.05)
