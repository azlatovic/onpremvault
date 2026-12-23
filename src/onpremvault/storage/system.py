"""``.system/``: what is needed to set up the installation again. Never secrets."""

import gzip
import json
from collections.abc import Iterator, Mapping
from pathlib import Path

from onpremvault import __version__
from onpremvault.storage.disk import WRITABLE, Disk
from onpremvault.storage.format import FORMAT
from onpremvault.storage.index import Index

INDEX_BACKUPS = 7

# Only these settings are ever written to the data disk. Never add a secret, or the path of one.
SAVED_SETTINGS = (
    "OPV_TENANT_ID",
    "OPV_CLIENT_ID",
    "OPV_FEATURES",
    "OPV_MAILBOXES",
    "OPV_MAILBOX_EXCLUDE",
    "OPV_HARDLINKS",
    "OPV_KEEP_DAILY",
    "OPV_KEEP_WEEKLY",
    "OPV_KEEP_MONTHLY",
)


def save_settings(disk: Disk, system: Path, settings: Mapping[str, str]) -> None:
    """Write ``install.json`` and ``config/settings.json``."""
    saved = {name: settings[name] for name in SAVED_SETTINGS if settings.get(name)}
    install = {
        "format": FORMAT,
        "tool": __version__,
        "tenant_id": saved.get("OPV_TENANT_ID"),
        "client_id": saved.get("OPV_CLIENT_ID"),
    }
    _write_json(disk, system / "install.json", install)
    _write_json(disk, system / "config" / "settings.json", saved)


def back_up_index(disk: Disk, system: Path, index: Index, run_id: str) -> None:
    """Save a compressed copy of the index and remove all but the newest copies."""
    folder = system / "index"
    disk.make_folder(folder)
    # SQLite works on the local disk only; the data disk may be a network filesystem.
    local = index.path.with_name("backup.tmp")
    try:
        local.unlink(missing_ok=True)
        index.backup(local)
        target = folder / f"index-{run_id}.sqlite.gz"
        disk.write_atomic(target, _compressed(local), mode=WRITABLE, replace=True)
    finally:
        local.unlink(missing_ok=True)
    for old in sorted(folder.glob("index-*.sqlite.gz"))[:-INDEX_BACKUPS]:
        disk.unlink(old)


def _write_json(disk: Disk, path: Path, data: Mapping[str, object]) -> None:
    disk.make_folder(path.parent)
    content = json.dumps(data, indent=2, ensure_ascii=False).encode() + b"\n"
    if not path.exists() or path.read_bytes() != content:
        disk.write_atomic(path, [content], mode=WRITABLE, replace=True)


def _compressed(path: Path) -> Iterator[bytes]:
    """Yield gzip members; together they are one valid gzip file."""
    with path.open("rb") as file:
        while chunk := file.read(8 << 20):
            yield gzip.compress(chunk, 6)
