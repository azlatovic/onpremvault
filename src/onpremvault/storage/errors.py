"""Errors of the storage engine."""


class ArchiveError(Exception):
    """The archive cannot be used as requested."""


class ArchiveLocked(ArchiveError):
    """Another process is writing to the archive."""


class DamagedFile(ArchiveError):
    """A manifest, change list or run file is incomplete or unreadable."""
