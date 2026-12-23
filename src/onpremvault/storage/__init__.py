"""The archive on disk. Knows nothing about Microsoft Graph; see docs/adr/0001."""

from onpremvault.storage.archive import Archive, ReindexReport
from onpremvault.storage.create import create_archive
from onpremvault.storage.errors import ArchiveError, ArchiveLocked, DamagedFile, describe_error
from onpremvault.storage.format import Item
from onpremvault.storage.gc import DeletionResult, GarbageReport
from onpremvault.storage.guard import DiskState, Guard
from onpremvault.storage.retention import Retention
from onpremvault.storage.run import Run, RunSummary, ScopeSummary
from onpremvault.storage.view import ViewResult

__all__ = [
    "Archive",
    "ArchiveError",
    "ArchiveLocked",
    "DamagedFile",
    "DeletionResult",
    "DiskState",
    "GarbageReport",
    "Guard",
    "Item",
    "ReindexReport",
    "Retention",
    "Run",
    "RunSummary",
    "ScopeSummary",
    "ViewResult",
    "create_archive",
    "describe_error",
]
