"""Errors of the storage engine."""

import errno
import os
import sqlite3


class ArchiveError(Exception):
    """The archive cannot be used as requested."""


class NotEnoughSpace(Exception):
    """One file does not fit on the disk; smaller ones still may."""


class DiskMissing(ArchiveError):
    """The data folder does not exist or is not on a mounted disk."""


class DiskFull(ArchiveError):
    """There is less free space than the minimum."""


class DiskFailed(ArchiveError):
    """The disk does not return what was written to it."""


class WrongArchive(ArchiveError):
    """The folder contains no archive, or the one of another installation or tenant."""


class ArchiveLocked(ArchiveError):
    """Another process is writing to the archive."""


class DamagedFile(ArchiveError):
    """A manifest, change list or run file is incomplete or unreadable."""


# The disk itself fails, is full, or is gone; trying something else makes no sense.
_DISK_FAILURES = {
    errno.EIO,
    errno.EROFS,
    errno.ENOSPC,
    errno.EDQUOT,
    errno.ESTALE,
    errno.ENODEV,
    errno.ENXIO,
    errno.EUCLEAN,  # XFS and ext4: the filesystem is corrupted
    errno.ENOTCONN,
    errno.ETIMEDOUT,
}


def raise_if_unreadable(error: Exception) -> None:
    """Raise an error of the disk again, so that it is not taken for a damaged file.

    A missing file is damage of the archive, and gzip reports wrong content without a number.
    """
    if isinstance(error, OSError) and error.errno not in (None, *_MISSING):
        raise error


_MISSING = (errno.ENOENT, errno.ENOTDIR, errno.EISDIR)


def is_disk_failure(error: OSError) -> bool:
    """Tell a failing disk from an operation that is merely not possible."""
    return error.errno in _DISK_FAILURES


def describe_error(error: Exception) -> str:
    """Describe an error for people, without the names of archived folders and files."""
    if isinstance(error, sqlite3.Error):
        return f"the index cannot be used: {error}"
    if not isinstance(error, OSError) or not error.errno:
        return str(error)
    reason = error.strerror or type(error).__name__
    if not error.filename:
        return reason
    path = os.fsdecode(error.filename)
    for private in ("/store/", "/added/"):
        before, found, _ = path.partition(private)
        path = before + found + "..." if found else path
    return f"{reason}: {path}"
