"""Errors of the storage engine."""

import errno


class ArchiveError(Exception):
    """The archive cannot be used as requested."""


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


def is_disk_failure(error: OSError) -> bool:
    """Tell a failing disk from an operation that is merely not possible."""
    return error.errno in _DISK_FAILURES
