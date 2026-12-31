"""The archive on disk. Knows nothing about Microsoft Graph; see docs/adr/0001."""

from onpremvault.storage.archive import Archive, ReindexReport
from onpremvault.storage.create import create_archive
from onpremvault.storage.errors import (
    ArchiveError,
    ArchiveLocked,
    DamagedFile,
    NotEnoughSpace,
    describe_error,
)
from onpremvault.storage.format import PLACEHOLDER, Item
from onpremvault.storage.gc import DeletionResult, GarbageReport
from onpremvault.storage.guard import DiskState, Guard
from onpremvault.storage.retention import Retention
from onpremvault.storage.run import Run, RunSummary, ScopeSummary
from onpremvault.storage.settings_log import record_settings_change
from onpremvault.storage.view import ViewResult
from onpremvault.storage.writer import Incoming

__all__ = [
    "PLACEHOLDER",
    "Archive",
    "ArchiveError",
    "ArchiveLocked",
    "DamagedFile",
    "DeletionResult",
    "DiskState",
    "GarbageReport",
    "Guard",
    "Incoming",
    "Item",
    "NotEnoughSpace",
    "ReindexReport",
    "Retention",
    "Run",
    "RunSummary",
    "ScopeSummary",
    "ViewResult",
    "create_archive",
    "describe_error",
    "record_settings_change",
]
