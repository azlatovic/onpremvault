"""Is this the right archive, on a disk that works? Checked before writing; see docs/adr/0001."""

import json
import re
import secrets
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from onpremvault.storage.disk import Disk
from onpremvault.storage.errors import (
    ArchiveError,
    DamagedFile,
    DiskFailed,
    DiskFull,
    DiskMissing,
    WrongArchive,
    is_disk_failure,
)

INSTALL_FILE = Path(".system", "install.json")
MOUNTINFO = Path("/proc/self/mountinfo")
NETWORK = {"nfs", "nfs4", "cifs", "smb3", "smbfs"}
GIGABYTE = 1 << 30


@dataclass(frozen=True)
class Guard:
    """What the archive and its disk must be. The values come from outside the data disk."""

    archive_id: str | None
    tenant_id: str | None = None
    allow_unmounted: bool = False
    free_warn: int = 50 * GIGABYTE
    free_min: int = 10 * GIGABYTE


@dataclass(frozen=True)
class Mount:
    """The filesystem that a folder is on."""

    path: str
    filesystem: str


@dataclass(frozen=True)
class DiskState:
    """What the checks found out. ``free`` is None if the filesystem does not tell."""

    mount: Mount
    free: int | None
    hardlinks: bool
    warnings: list[str] = field(default_factory=list)
    low_space: bool = False

    def __str__(self) -> str:
        return (
            f"{self.mount.filesystem} mounted at {self.mount.path}, {size_text(self.free)} free, "
            f"hardlinks {'supported' if self.hardlinks else 'not supported'}"
        )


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
        raise WrongArchive(
            f"{data} is not an archive: {INSTALL_FILE} is missing. Is the right disk mounted? "
            f"'opv init' creates a new archive in an empty folder. {_REPAIR}"
        )
    found = marker.get("archive_id")
    if not found:
        raise ArchiveError(f"{data} has no archive ID to compare with OPV_ARCHIVE_ID. {_REPAIR}")
    if found != guard.archive_id:
        raise WrongArchive(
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


# --- the disk


def find_mount(path: Path, mountinfo: str) -> Mount:
    """Find the filesystem of a folder in the text of ``/proc/self/mountinfo``.

    Unlike a comparison of device numbers, this also recognises bind mounts.
    """
    best = Mount("/", "unknown")
    for line in mountinfo.splitlines():
        left, _, right = line.partition(" - ")
        point = _unescape(left.split()[4])
        # Of several mounts at one place, the last one is visible.
        if path.is_relative_to(point) and len(point) >= len(best.path):
            best = Mount(point, right.split()[0])
    return best


def check_mount(data: Path, guard: Guard) -> tuple[Mount, list[str]]:
    """Refuse a folder on the root filesystem; return where it is and any warnings."""
    path = data.resolve()
    mount = find_mount(path, MOUNTINFO.read_text(errors="surrogateescape"))
    warnings = []
    if mount.path == "/":
        problem = f"{data} is not on a mounted disk, but on the root filesystem"
        if not guard.allow_unmounted:
            raise DiskMissing(
                f"{problem}. Is the disk mounted? To use this folder anyway, set "
                "OPV_ALLOW_UNMOUNTED=1."
            )
        warnings.append(f"{problem} (allowed by OPV_ALLOW_UNMOUNTED)")
    if mount.filesystem in NETWORK:
        warnings.append(
            f"{mount.path} is a network filesystem ({mount.filesystem}): a backup stops if the "
            "connection fails, and can hang if the server does not answer"
        )
    return mount, warnings


def probe(disk: Disk, data: Path) -> bool:
    """Write, sync, read back and delete a small file; return whether hardlinks work.

    Every step is tried once. A read may be answered from memory, so this finds a disk that
    refuses writes, not every bad sector.
    """
    path = data / ".system" / f".probe-{secrets.token_hex(8)}"
    link = path.with_name(path.name + "-link")
    content = secrets.token_bytes(4096)
    created = []
    try:
        with disk.create(path) as file:
            created.append(path)
            disk.append(file, content)
        if disk.read(path) != content:
            raise DiskFailed(f"the disk of {data} returned other content than was written")
        try:
            disk.link(path, link)
            created.append(link)
        except OSError as error:
            if is_disk_failure(error):
                raise
    except (Exception, KeyboardInterrupt):
        for name in created:
            with suppress(OSError):
                disk.unlink(name)
        raise
    for name in created:
        disk.unlink(name)
    return link in created


def space_problem(disk: Disk, data: Path, guard: Guard) -> str | None:
    """Describe the problem if there is less free space than the hard minimum."""
    free = disk.free_space(data)
    if free is None or free >= guard.free_min:
        return None
    return f"only {size_text(free)} free in {data}; OPV_FREE_MIN is {size_text(guard.free_min)}"


def check_disk(data: Path, guard: Guard, disk: Disk, *, need_space: bool) -> DiskState:
    """Check mount, writing and free space of an archive whose identity is known."""
    mount, warnings = check_mount(data, guard)
    hardlinks = probe(disk, data)
    free = disk.free_space(data)
    problem = space_problem(disk, data, guard)
    if problem and need_space:
        raise DiskFull(problem)
    low = free is not None and free < guard.free_warn
    if problem:
        warnings.append(problem)
    elif low:
        warnings.append(
            f"only {size_text(free)} free in {data}; OPV_FREE_WARN is {size_text(guard.free_warn)}"
        )
    return DiskState(mount, free, hardlinks, warnings, bool(problem or low))


def size_text(size: int | None) -> str:
    return "unknown space" if size is None else f"{size / GIGABYTE:,.1f} GB"


def _unescape(text: str) -> str:
    """Decode the octal escapes that the kernel uses for spaces and similar characters."""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), text)
