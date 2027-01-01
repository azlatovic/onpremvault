"""The lock that allows only one writer per archive."""

import errno
import fcntl
import os
from pathlib import Path

from onpremvault.storage.disk import WRITABLE
from onpremvault.storage.errors import ArchiveError, ArchiveLocked


class WriterLock:
    """An exclusive ``flock``; the kernel releases it when the process ends."""

    def __init__(self, path: Path, busy: str = "another process is writing") -> None:
        self._path = path
        self._busy = busy
        self._descriptor: int | None = None

    def acquire(self) -> None:
        descriptor = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, WRITABLE)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(descriptor)
            if error.errno in (errno.EWOULDBLOCK, errno.EACCES):
                raise ArchiveLocked(f"{self._busy} ({self._path})") from None
            raise ArchiveError(f"cannot lock {self._path}: {error.strerror}") from error
        self._descriptor = descriptor

    def release(self) -> None:
        if self._descriptor is not None:
            os.close(self._descriptor)
            self._descriptor = None

    def adopt(self, descriptor: int) -> None:
        """Take over a lock that the process that started this one has acquired."""
        os.set_inheritable(descriptor, False)
        self._descriptor = descriptor

    @property
    def descriptor(self) -> int | None:
        """For a process that is started; the lock lasts as long as one of both has it."""
        return self._descriptor

    @property
    def held(self) -> bool:
        return self._descriptor is not None
