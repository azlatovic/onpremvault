"""The archive on disk. Knows nothing about Microsoft Graph; see docs/adr/0001."""

from onpremvault.storage.archive import Archive, ReindexReport
from onpremvault.storage.errors import ArchiveError, ArchiveLocked, DamagedFile
from onpremvault.storage.format import Item
from onpremvault.storage.gc import DeletionResult, GarbageReport
from onpremvault.storage.retention import Retention
from onpremvault.storage.run import Run, RunSummary, ScopeSummary
from onpremvault.storage.view import ViewResult

__all__ = [
    "Archive",
    "ArchiveError",
    "ArchiveLocked",
    "DamagedFile",
    "DeletionResult",
    "GarbageReport",
    "Item",
    "ReindexReport",
    "Retention",
    "Run",
    "RunSummary",
    "ScopeSummary",
    "ViewResult",
]
