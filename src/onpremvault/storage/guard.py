"""Is this the right archive? Checked before anything is written; see docs/adr/0001."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from onpremvault.storage.errors import ArchiveError, DamagedFile

INSTALL_FILE = Path(".system", "install.json")


@dataclass(frozen=True)
class Guard:
    """What the archive must be. The values come from outside the data disk."""

    archive_id: str | None
    tenant_id: str | None = None


def read_marker(data: Path) -> dict[str, Any] | None:
    """Read ``install.json``; None if there is none."""
    path = data / INSTALL_FILE
    try:
        marker = json.loads(path.read_bytes())
    except (FileNotFoundError, NotADirectoryError):
        return None
    except ValueError as error:
        raise DamagedFile(f"{path} is damaged") from error
    if not isinstance(marker, dict):
        raise DamagedFile(f"{path} is damaged")
    return marker


def check_identity(data: Path, guard: Guard) -> None:
    """Refuse everything but the expected archive."""
    if not guard.archive_id:
        raise ArchiveError(
            "OPV_ARCHIVE_ID is not set. Run 'opv init' for a new archive, or "
            "'opv init --existing' for an archive that has no ID yet."
        )
    try:
        marker = read_marker(data)
    except DamagedFile as error:
        raise ArchiveError(f"{error}. {_REPAIR}") from error
    if marker is None:
        raise ArchiveError(
            f"{data} is not an archive: {INSTALL_FILE} is missing. Is the right disk mounted? "
            f"'opv init' creates a new archive in an empty folder. {_REPAIR}"
        )
    found = marker.get("archive_id")
    if not found:
        raise ArchiveError(f"{data} has no archive ID to compare with OPV_ARCHIVE_ID. {_REPAIR}")
    if found != guard.archive_id:
        raise ArchiveError(
            f"{data} is archive {found}, but OPV_ARCHIVE_ID is {guard.archive_id}. "
            "Is the right disk mounted?"
        )


def tenant_problem(data: Path, marker: Mapping[str, Any], tenant_id: str | None) -> str | None:
    """Describe a difference between the archive's tenant and the configured one."""
    found = marker.get("tenant_id")
    if same_tenant(found, tenant_id):
        return None
    return (
        f"{data} belongs to tenant {found}, but OPV_TENANT_ID is {tenant_id or 'not set'}. "
        "Is this the disk of another customer?"
    )


def same_tenant(first: object, second: object) -> bool:
    return str(first or "").casefold() == str(second or "").casefold()


_REPAIR = (
    "If this is the right disk and only the file or the ID is missing, run 'opv init --existing'."
)
