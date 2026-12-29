"""The files in ``runs/``: manifests, change lists and ``run.json`` (format version 2)."""

import gzip
import hashlib
import io
import json
import logging
import re
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from onpremvault import __version__
from onpremvault.storage.errors import ArchiveError, DamagedFile, raise_if_unreadable

log = logging.getLogger(__name__)

FORMAT = 2
MANIFEST = "manifest.jsonl.gz"
CHANGES = "changes.jsonl"
RUN_FILE = "run.json"
ADDED = "added"

RUN_ID = re.compile(r"\d{4}-\d{2}-\d{2}_\d{4}(-\d{2})?")

# Fields of ``meta`` that describe the stored bytes and not the item. The caller sets them with
# the content, and they stay with it when the content is used again without a download.
CONTENT_META = ("hash_verified", "hash_graph", "hash_computed")
HASHLESS_TYPES = (".one", ".onetoc2")  # SharePoint reports no hash for parts of notebooks
PLACEHOLDER = "placeholder"  # the kind of items that describe something without content

Operation = Literal["added", "changed", "deleted"]


@dataclass(frozen=True)
class Item:
    """An item as the caller describes it."""

    key: str
    scope: str
    kind: str
    path: str
    modified: datetime
    source_version: str
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.modified.tzinfo is None:
            raise ValueError("Item.modified needs a time zone")


@dataclass(frozen=True)
class Entry:
    """A manifest line: an item and where its content is. ``modified`` is UTC text."""

    key: str
    scope: str
    kind: str
    path: str
    store: str
    sha256: str
    size: int
    modified: str
    source_version: str
    meta: dict[str, Any]


ENTRY_FIELDS = tuple(f.name for f in fields(Entry))
LAST_FIELDS = ("kind", "path", "store", "sha256")  # in the lines of deletions


@dataclass(frozen=True)
class Change:
    """A line of a change list.

    ``entry`` is None for deletions. Their lines show the ``last`` known state for people who
    read the list; it changes nothing, so it is not read back.
    """

    op: Operation
    key: str
    entry: Entry | None = None
    new_content: bool = True
    last: Entry | None = field(default=None, compare=False)

    def to_line(self) -> bytes:
        if self.entry is None:
            shown = {name: getattr(self.last, name) for name in LAST_FIELDS} if self.last else {}
            return _line({"op": self.op, "key": self.key, **shown})
        extra = {} if self.new_content else {"content": False}
        return _line({"op": self.op, **extra, **asdict(self.entry)})


@dataclass(frozen=True)
class RunInfo:
    """The content of ``run.json``."""

    run: str
    started: str
    finished: str
    items: int
    added: int
    changed: int
    deleted: int
    errors: int
    changes_lines: int
    changes_sha256: str
    tool: str = __version__
    format: int = FORMAT
    # Whose run it is; only needed if install.json is lost. Runs before 2026-12-23 lack them.
    # The index does not keep them, so they do not count when runs are compared.
    tenant_id: str | None = field(default=None, compare=False)
    archive_id: str | None = field(default=None, compare=False)

    def to_json(self) -> bytes:
        return json.dumps(asdict(self), indent=2).encode() + b"\n"

    @property
    def started_at(self) -> datetime:
        return datetime.fromisoformat(self.started)


def utc_text(when: datetime) -> str:
    """Format a time as UTC with a ``Z``."""
    return when.astimezone(UTC).isoformat().replace("+00:00", "Z")


def list_runs(runs: Path) -> list[str]:
    """Return the IDs of all run folders, finished or not, oldest first."""
    if not runs.is_dir():
        return []
    return sorted(path.name for path in runs.iterdir() if RUN_ID.fullmatch(path.name))


def is_finished(folder: Path) -> bool:
    """Tell whether a run counts."""
    return (folder / RUN_FILE).exists()


def read_run_info(folder: Path) -> RunInfo:
    """Read and check ``run.json``."""
    path = folder / RUN_FILE
    try:
        data = json.loads(path.read_bytes())
        _check_format(data, path)
        known = {f.name: data[f.name] for f in fields(RunInfo) if f.compare}
        info = RunInfo(**known, tenant_id=data.get("tenant_id"), archive_id=data.get("archive_id"))
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise_if_unreadable(error)
        raise DamagedFile(f"cannot read {path}: {error!r}") from error
    if info.run != folder.name:
        raise DamagedFile(f"{path} belongs to run {info.run}")
    return info


def manifest_chunks(info: RunInfo, entries: Iterable[Entry]) -> Iterator[bytes]:
    """Yield a compressed manifest piece by piece."""
    header = {
        name: getattr(info, name)
        for name in ("format", "tool", "run", "started", "finished", "items", "errors")
    }
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=6, mtime=0) as file:
        file.write(_line(header))
        for entry in entries:
            file.write(_line(asdict(entry)))
            if buffer.tell() > 1 << 20:
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate()
    yield buffer.getvalue()


def read_manifest(folder: Path) -> Iterator[Entry]:
    """Yield the entries of a manifest; raises ``DamagedFile`` if it is incomplete."""
    path = folder / MANIFEST
    try:
        with gzip.open(path, "rb") as file:
            header = json.loads(file.readline())
            _check_format(header, path)
            count = 0
            for line in file:
                yield _entry(json.loads(line))
                count += 1
            expected = header["items"]
    except (OSError, EOFError, ValueError, KeyError, TypeError, zlib.error) as error:
        raise_if_unreadable(error)
        raise DamagedFile(f"cannot read {path}: {error!r}") from error
    if count != expected:
        raise DamagedFile(f"{path} has {count} items instead of {expected}")


def read_changes(
    folder: Path, info: RunInfo | None = None, *, strict: bool = False
) -> Iterator[Change]:
    """Yield the changes of a run.

    With ``info`` (finished runs) the whole file is first checked against ``run.json``.
    Without it an incomplete last line is ignored: the run was interrupted while writing it.
    A power failure can also leave other rubbish at the end; reading stops there, or fails
    if ``strict``.
    """
    path = folder / CHANGES
    try:
        if info is not None:
            _check_changes(path, info)
        with path.open("rb") as file:
            for line in file:
                if not line.endswith(b"\n"):
                    break
                try:
                    data = json.loads(line)
                except ValueError:
                    if info is None and not strict:
                        log.warning("ignoring the damaged end of %s", path)
                        break
                    raise
                entry = None if data["op"] == "deleted" else _entry(data)
                yield Change(data["op"], data["key"], entry, data.get("content", True))
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise_if_unreadable(error)
        raise DamagedFile(f"cannot read {path}: {error!r}") from error


def _check_changes(path: Path, info: RunInfo) -> None:
    digest, lines = hashlib.sha256(), 0
    with path.open("rb") as file:
        for line in file:
            digest.update(line)
            lines += 1
    if (lines, digest.hexdigest()) != (info.changes_lines, info.changes_sha256):
        raise DamagedFile(f"{path} does not match {RUN_FILE}")


def _check_format(data: dict[str, Any], path: Path) -> None:
    if data["format"] != FORMAT:
        raise ArchiveError(
            f"{path} has format {data['format']}; this version of opv reads format {FORMAT}"
        )


def _entry(data: dict[str, Any]) -> Entry:
    return Entry(**{name: data[name] for name in ENTRY_FIELDS})


def _line(data: dict[str, Any]) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
