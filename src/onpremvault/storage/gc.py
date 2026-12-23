"""Finding and deleting content that nothing refers to.

This is the only code that removes content from ``store/``. What is referenced is decided from
the files in ``runs/`` alone. The index is only compared with them: it can stop a deletion, but
never cause or widen one.
"""

import json
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from onpremvault.storage.disk import Disk
from onpremvault.storage.errors import ArchiveError, DamagedFile
from onpremvault.storage.format import (
    CHANGES,
    MANIFEST,
    Entry,
    RunInfo,
    is_finished,
    list_runs,
    read_changes,
    read_manifest,
    read_run_info,
)
from onpremvault.storage.index import Content, read_known
from onpremvault.storage.names import TEMP_PREFIX


@dataclass
class GarbageReport:
    """Files in ``store/`` that no manifest and no change list refers to.

    ``kept`` lists what is never deleted because it is not a regular file, such as symlinks.
    """

    files: list[str] = field(default_factory=list)
    size: int = 0
    kept: list[str] = field(default_factory=list)


@dataclass
class DeletionResult:
    """What was deleted; ``log`` is None if there was nothing to delete."""

    files: list[str] = field(default_factory=list)
    size: int = 0
    log: Path | None = None


@dataclass
class _References:
    """Everything that the files in ``runs/`` say; contents by their ``store`` path."""

    contents: dict[str, Content] = field(default_factory=dict)
    finished: dict[str, RunInfo] = field(default_factory=dict)


def find_garbage(data: Path) -> GarbageReport:
    """Compare ``store/`` with every reference; fails if any of them cannot be read."""
    return GarbageReport(*_scan(data / "store", _read_references(data))[1:])


def delete_garbage(
    disk: Disk, data: Path, index_folder: Path, report: GarbageReport, now: datetime
) -> DeletionResult:
    """Delete the files of an earlier report that are still unreferenced.

    The caller holds the writer lock. Everything is read again, and any doubt about the
    references raises ``ArchiveError`` before anything is deleted.
    """
    store = data / "store"
    references = _read_references(data)
    _check_runs(data / "runs", references)
    _check_index(index_folder, references)
    _check_contents(store, references)

    sizes, *_ = _scan(store, references)
    files = [path for path in sorted(set(report.files)) if path in sizes]
    if not files:
        return DeletionResult()
    size = sum(sizes[path] for path in files)

    log_file = _new_log(data / ".system", now)
    with disk.create(log_file) as file:
        # All paths are durable in the log before the first file goes.
        lines = [_line({"op": "delete", "path": path, "size": sizes[path]}) for path in files]
        disk.append(file, b"".join(lines))
        disk.sync_folder(log_file.parent)
        for path in files:
            disk.unlink(store / path)
        for folder in sorted({(store / path).parent for path in files}):
            disk.sync_folder(folder)
        disk.append(file, _line({"op": "finished", "deleted": len(files), "size": size}))
    return DeletionResult(files, size, log_file)


def _read_references(data: Path) -> _References:
    runs = data / "runs"
    references = _References()
    for run_id in list_runs(runs):
        folder = runs / run_id
        info = read_run_info(folder) if is_finished(folder) else None
        if info:
            references.finished[run_id] = info
        for entry in _entries(folder, info):
            content = Content(entry.sha256, entry.size)
            if references.contents.setdefault(entry.store, content) != content:
                raise DamagedFile(f"{folder} records other content than before for {entry.store}")
    return references


def _entries(folder: Path, info: RunInfo | None) -> Iterator[Entry]:
    if info or (folder / CHANGES).exists():
        for change in read_changes(folder, info, strict=True):
            if change.entry:
                yield change.entry
    if (folder / MANIFEST).exists():
        yield from read_manifest(folder)


def _scan(store: Path, references: _References) -> tuple[dict[str, int], list[str], int, list[str]]:
    """Return the deletable files with their sizes, then the fields of a report."""
    # Without regard to case: on some network shares the name on disk may differ in case.
    referenced = {path.casefold() for path in references.contents}
    sizes: dict[str, int] = {}
    kept = []
    for folder, _, names in store.walk():
        relative = folder.relative_to(store)
        for name in names:
            path = (relative / name).as_posix()
            if name.startswith(TEMP_PREFIX) or path.casefold() in referenced:
                continue
            status = (folder / name).lstat()
            if stat.S_ISREG(status.st_mode):
                sizes[path] = status.st_size
            else:
                kept.append(path)
    return sizes, sorted(sizes), sum(sizes.values()), sorted(kept)


# --- reasons to refuse


def _check_runs(runs: Path, references: _References) -> None:
    if not references.finished:
        raise ArchiveError(f"no finished run in {runs}. Is the right disk mounted?")
    newest = list_runs(runs)[-1]
    if newest not in references.finished:
        raise ArchiveError(f"the newest run {newest} is not finished; finish a backup first")


def _check_index(folder: Path, references: _References) -> None:
    known = read_known(folder)
    if known is None:
        raise ArchiveError(
            f"there is no index in {folder} to compare with. Run 'opv reindex' first."
        )
    runs, contents = known
    if runs != references.finished or contents != references.contents:
        raise ArchiveError(
            "the index does not match the runs on disk. Is the right disk mounted? "
            "If it is, run 'opv reindex'."
        )


def _check_contents(store: Path, references: _References) -> None:
    """A missing file may only have another name now, and then it would look like garbage."""
    for path, content in references.contents.items():
        try:
            intact = (store / path).stat().st_size == content.size
        except (FileNotFoundError, NotADirectoryError):
            intact = False
        if not intact:
            raise ArchiveError(f"content is missing or damaged: {path}")


# --- the log


def _new_log(system: Path, now: datetime) -> Path:
    base = f"gc-{now.astimezone(UTC):%Y-%m-%d_%H%M}"
    for suffix in ("", *(f"-{number:02d}" for number in range(2, 100))):
        path = system / f"{base}{suffix}.log"
        if not path.exists():
            return path
    raise ArchiveError(f"too many logs {base}")


def _line(data: dict[str, object]) -> bytes:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    # Bytes that are not UTF-8 become \udcXX, which is also how JSON writes them.
    return text.encode(errors="backslashreplace") + b"\n"
