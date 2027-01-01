"""``.system/settings-changes.jsonl``: who changed which setting; see docs/adr/0002."""

from collections.abc import Mapping
from pathlib import Path

from onpremvault.storage.disk import Disk
from onpremvault.storage.guard import Guard
from onpremvault.storage.lines import add_line

SETTINGS_LOG = Path(".system", "settings-changes.jsonl")


def record_settings_change(
    data: Path, guard: Guard, entry: Mapping[str, object], disk: Disk | None = None
) -> None:
    """Add a line and make it durable, or raise ``ArchiveError`` or ``OSError``."""
    busy = "another change of the settings is being recorded"
    add_line(data, guard, SETTINGS_LOG, entry, disk, busy=busy)
