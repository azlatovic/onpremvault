"""``opv init``: the only way an archive comes into being."""

import json
import logging
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from onpremvault import __version__
from onpremvault.storage.disk import Disk
from onpremvault.storage.errors import ArchiveError, DamagedFile
from onpremvault.storage.format import (
    FORMAT,
    RUN_FILE,
    is_finished,
    list_runs,
    read_run_info,
)
from onpremvault.storage.guard import (
    INSTALL_FILE,
    Guard,
    check_disk,
    check_mount,
    read_marker,
    same_tenant,
    space_problem,
    tenant_problem,
)
from onpremvault.storage.lock import WriterLock
from onpremvault.storage.system import SETTINGS_FILE, check_format, write_json

log = logging.getLogger(__name__)

FOLDERS = (".system", "store", "runs")
IGNORED = {"lost+found"}


def create_archive(
    data: Path,
    guard: Guard,
    *,
    client_id: str | None = None,
    existing: bool = False,
    disk: Disk | None = None,
) -> str:
    """Create an archive in an empty folder and return its new ID.

    With ``existing``, give an ID to an archive that has none; only ``install.json`` changes.
    The ID in ``guard`` is not used.
    """
    disk = disk or Disk()
    tenant_id = guard.tenant_id
    if not data.is_dir():
        raise ArchiveError(f"the data folder {data} does not exist. Is the disk mounted?")
    check_mount(data, guard)
    check_format(data)
    _check_folder(data, tenant_id, existing)
    if problem := space_problem(disk, data, guard):
        raise ArchiveError(problem)
    for name in FOLDERS:
        for folder in disk.make_folder(data / name, data):
            disk.sync_folder(folder)
    lock = WriterLock(data / ".system" / "lock")
    lock.acquire()
    try:
        marker = _check_folder(data, tenant_id, existing)  # nobody else can change it now
        for warning in check_disk(data, guard, disk, need_space=True).warnings:
            log.warning("%s", warning)
        archive_id = str(uuid.uuid4())
        new = {
            "format": FORMAT,
            "tool": __version__,
            "tenant_id": tenant_id,
            "client_id": client_id,
        }
        write_json(disk, data, INSTALL_FILE, {**(marker or new), "archive_id": archive_id})
    finally:
        lock.release()
    return archive_id


def _check_folder(data: Path, tenant_id: str | None, existing: bool) -> dict[str, Any] | None:
    """Refuse a folder that is not what the caller says; return its marker."""
    try:
        marker = read_marker(data)
    except DamagedFile:
        marker = None
    if marker and (archive_id := marker.get("archive_id")):
        raise ArchiveError(f"{data} is an archive already. Its ID is {archive_id}.")
    if not existing:
        if marker is not None or not _is_empty(data):
            raise ArchiveError(
                f"{data} is not empty. A new archive needs an empty folder; for an archive that "
                "has no ID yet, run 'opv init --existing'."
            )
        return None
    if marker is None:
        _check_runs(data, tenant_id)
    elif marker.get("tenant_id") and (problem := tenant_problem(data, marker, tenant_id)):
        raise ArchiveError(problem)
    return marker


def _is_empty(data: Path) -> bool:
    """Tell whether there is nothing but what an interrupted ``opv init`` leaves."""
    for path in data.iterdir():
        if path.name in IGNORED:
            continue
        if path.name not in FOLDERS or not path.is_dir():
            return False
        for inner in path.iterdir():
            leftover = inner.name == "lock" or inner.name.startswith((".tmp-", ".probe-"))
            if path.name != ".system" or not leftover:
                return False
    return True


def _check_runs(data: Path, tenant_id: str | None) -> None:
    """Without ``install.json``, the runs must show that this is an archive of the tenant."""
    runs = data / "runs"
    if not (data / "store").is_dir() or not any(_valid_runs(runs)):
        raise ArchiveError(
            f"{data} is not an archive: it needs {INSTALL_FILE}, or store/ and runs/ with at "
            "least one finished run. Is the right disk mounted?"
        )
    for path, name in (
        *((runs / run_id / RUN_FILE, "tenant_id") for run_id in _valid_runs(runs)),
        (data / SETTINGS_FILE, "OPV_TENANT_ID"),
    ):
        try:
            found = json.loads(path.read_bytes()).get(name)
        except (FileNotFoundError, ValueError, AttributeError):
            continue
        if found and not same_tenant(found, tenant_id):
            raise ArchiveError(
                f"{path} belongs to tenant {found}, but OPV_TENANT_ID is "
                f"{tenant_id or 'not set'}. Is this the disk of another customer?"
            )


def _valid_runs(runs: Path) -> Iterator[str]:
    for run_id in list_runs(runs):
        try:
            if is_finished(runs / run_id) and read_run_info(runs / run_id):
                yield run_id
        except DamagedFile:
            continue
