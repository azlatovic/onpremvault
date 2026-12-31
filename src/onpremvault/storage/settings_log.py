"""``.system/settings-changes.jsonl``: who changed which setting; see docs/adr/0002."""

import errno
import fcntl
import json
import os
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

SETTINGS_LOG = Path(".system", "settings-changes.jsonl")


def record_settings_change(
    data: Path, guard: Guard, entry: Mapping[str, object], disk: Disk | None = None
) -> None:
    """Add a line and make it durable, or raise ``ArchiveError`` or ``OSError``.

    The lock of the archive is not needed: a backup holds it for hours. This file has its own.
    """
    disk = disk or Disk()
    check_mount(data, guard)
    check_identity(data, guard)
    if problem := tenant_problem(data, read_marker(data) or {}, guard.tenant_id):
        raise WrongArchive(problem)
    path = data / SETTINGS_LOG
    line = json.dumps(dict(entry), ensure_ascii=False).encode() + b"\n"
    if not path.exists():
        try:
            disk.create(path, WRITABLE).close()
        except FileExistsError:
            pass  # another process was faster
    with path.open("r+b") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EWOULDBLOCK, errno.EACCES):
                raise ArchiveError("another change of the settings is being recorded") from None
            raise
        end = file.seek(0, os.SEEK_END)
        if end:
            file.seek(end - 1)
            if file.read(1) != b"\n":  # a power failure; the rest of that line stays as it is
                line = b"\n" + line
        disk.append(file, line)
    disk.sync_folder(path.parent)
