"""The record of everything that left the archive; see docs/adr/0003.

``.system/exports.jsonl`` has a line for every step of an export, and
``.system/exports/<export id>.keys.gz`` the key and hash of every item in it.
"""

import gzip
import hashlib
import io
import json
import logging
import re
import zlib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from onpremvault.storage.disk import Disk
from onpremvault.storage.errors import ArchiveError, DamagedFile, raise_if_unreadable
from onpremvault.storage.format import RUN_ID
from onpremvault.storage.guard import Guard
from onpremvault.storage.lines import add_line
from onpremvault.storage.lock import WriterLock

log = logging.getLogger(__name__)

EXPORTS_LOG = Path(".system", "exports.jsonl")
KEYS = Path(".system", "exports")
LOCK = Path(".system", "export.lock")
STAGING = "exports"  # beside store/ and runs/, and not part of the archive

REQUESTED = "requested"
COMPLETED = "completed"
DOWNLOADED = "downloaded"  # every byte was handed over
CONFIRMED = "confirmed"  # somebody has a file with the right hash
EXPIRED = "expired"
CANCELLED = "cancelled"
FAILED = "failed"
STEPS = (REQUESTED, COMPLETED, DOWNLOADED, CONFIRMED, EXPIRED, CANCELLED, FAILED)

_SHA256 = re.compile(r"[0-9a-f]{64}")
WAIT_SECONDS = 10.0


@dataclass
class ExportRecord:
    """Everything recorded about one export: the lines by step; the first of each counts."""

    id: str
    steps: dict[str, dict[str, Any]] = field(default_factory=dict)

    def time(self, step: str) -> datetime | None:
        found = self.steps.get(step)
        return datetime.fromisoformat(found["time"]).astimezone(UTC) if found else None

    @property
    def ended(self) -> bool:
        """Tell whether there is no file, and will be none."""
        return any(step in self.steps for step in (CONFIRMED, EXPIRED, CANCELLED, FAILED))

    @property
    def counts(self) -> bool:
        """Tell whether its items have left the archive for certain."""
        return COMPLETED in self.steps and CONFIRMED in self.steps


def export_lock(data: Path) -> WriterLock:
    """Return the lock of the one export that may run. ``gc --delete`` takes it, too."""
    return WriterLock(data / LOCK, "an export is running, or content is being deleted")


def record_export(
    data: Path,
    guard: Guard,
    export: str,
    step: str,
    now: datetime,
    details: Mapping[str, object] | None = None,
    disk: Disk | None = None,
) -> None:
    """Record a step durably, before it takes effect. Raises ``ArchiveError`` or ``OSError``."""
    assert step in STEPS
    when = now.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    entry = {"export": export, "op": step, "time": when, **(details or {})}
    busy = "another step of an export is being recorded"
    add_line(data, guard, EXPORTS_LOG, entry, disk, busy=busy, wait=WAIT_SECONDS)


def read_exports(data: Path) -> dict[str, ExportRecord]:
    """Return all exports by ID, oldest first. Lines that cannot be read count as missing."""
    records: dict[str, ExportRecord] = {}
    try:
        content = (data / EXPORTS_LOG).read_bytes()
    except FileNotFoundError:
        return {}
    for number, line in enumerate(content.splitlines(), 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
            export, step = entry["export"], entry["op"]
            if not RUN_ID.fullmatch(export) or step not in STEPS:
                raise ValueError(step)
            datetime.fromisoformat(entry["time"])
        except (ValueError, KeyError, TypeError):
            log.warning("%s: line %d is damaged", data / EXPORTS_LOG, number)
            continue
        if step != REQUESTED and export not in records:
            log.warning("%s: line %d belongs to no export", data / EXPORTS_LOG, number)
            continue
        records.setdefault(export, ExportRecord(export)).steps.setdefault(step, entry)
    return dict(sorted(records.items()))


def new_export_id(data: Path, now: datetime) -> str:
    """Return an ID that nothing uses yet. The caller holds the lock for exports."""
    base = f"{now.astimezone(UTC):%Y-%m-%d_%H%M}"
    known = read_exports(data)
    for suffix in ("", *(f"-{number:02d}" for number in range(2, 100))):
        export = base + suffix
        if export not in known and not (data / STAGING / export).exists():
            if not keys_path(data, export).exists():
                return export
    raise ArchiveError(f"too many exports in the minute {base}")


# --- the lists of items


def keys_path(data: Path, export: str) -> Path:
    return data / KEYS / f"{export}.keys.gz"


def write_keys(disk: Disk, data: Path, export: str, items: Iterable[tuple[str, str]]) -> str:
    """Write the keys and hashes of an export durably; return the hash of the file."""
    path = keys_path(data, export)
    for folder in disk.make_folder(path.parent, data):
        disk.sync_folder(folder)
    digest = hashlib.sha256()

    def chunks() -> Iterator[bytes]:
        buffer = io.BytesIO()
        with gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=6, mtime=0) as file:
            for key, sha256 in items:
                text = json.dumps({"key": key, "sha256": sha256}, separators=(",", ":"))
                file.write(text.encode() + b"\n")
                if buffer.tell() > 1 << 20:
                    digest.update(buffer.getvalue())
                    yield buffer.getvalue()
                    buffer.seek(0)
                    buffer.truncate()
        digest.update(buffer.getvalue())
        yield buffer.getvalue()

    disk.write_atomic(path, chunks())
    return digest.hexdigest()


def read_keys(data: Path, record: ExportRecord) -> list[tuple[str, str]]:
    """Return the items of a completed export. Raises ``DamagedFile`` if the list is not intact."""
    path = keys_path(data, record.id)
    try:
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != record.steps[COMPLETED]["keys_sha256"]:
            raise ValueError("the hash is wrong")
        found = []
        for line in gzip.decompress(content).splitlines():
            entry = json.loads(line)
            key, sha256 = entry["key"], entry["sha256"]
            if not isinstance(key, str) or not _SHA256.fullmatch(sha256):
                raise ValueError("a line is not valid")
            found.append((key, sha256))
    except (OSError, EOFError, ValueError, KeyError, TypeError, zlib.error) as error:
        raise_if_unreadable(error)
        raise DamagedFile(f"cannot read {path}: {error!r}") from error
    return found
