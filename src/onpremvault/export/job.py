"""Running one export, from the plan to the line in the record that it is complete."""

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from onpremvault.config import StorageConfig
from onpremvault.export.build import CHUNK, Result, build
from onpremvault.export.plan import Plan, make_plan
from onpremvault.export.selection import Selection, WrongSelection
from onpremvault.storage import ArchiveError, NotEnoughSpace, describe_error
from onpremvault.storage.disk import Disk
from onpremvault.storage.exports import (
    COMPLETED,
    FAILED,
    STAGING,
    read_exports,
    record_export,
    write_keys,
)
from onpremvault.storage.guard import size_text
from onpremvault.storage.lines import check_right_archive
from onpremvault.storage.states import open_states

log = logging.getLogger(__name__)

CONTENT = "export.zip"
REQUEST = "request.json"
PROGRESS = "progress.json"
PROCESS = "process.json"  # which process writes the file
CHECK_SPACE = 256 << 20  # after so many bytes
REPORT_SECONDS = 1.0

# Why an export failed: recorded, and shown by the page in words of its own.
SPACE = "space"
SELECTION = "selection"
ARCHIVE = "archive"
STOPPED = "stopped"
INTERRUPTED = "interrupted"
TURNED_OFF = "turned-off"
ERROR = "error"


@dataclass(frozen=True)
class Finished:
    path: Path
    items: int
    size: int
    sha256: str
    left_out: int


def staging_folder(config: StorageConfig, export: str) -> Path:
    return config.data_dir / STAGING / export


def space_needed(plan: Plan) -> int:
    """Return how large the file can become: names are in it twice."""
    return plan.totals.size + plan.totals.items * 1000 + (1 << 20)


def check_space(config: StorageConfig, folder: Path, need: int, disk: Disk) -> None:
    """Raise ``NotEnoughSpace`` unless the limit for backups is kept after the export."""
    free = disk.free_space(folder)
    same = folder.stat().st_dev == config.data_dir.stat().st_dev
    keep = config.guard.free_warn if same else 0
    if free is not None and free - need < keep:
        raise NotEnoughSpace(
            f"the export needs {size_text(need)}, and {size_text(keep)} must stay free, but only "
            f"{size_text(free)} are free in {folder}"
        )


def run_export(
    config: StorageConfig,
    export: str,
    selection: Selection,
    target: Path,
    *,
    title: str,
    disk: Disk | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    report: Callable[[dict[str, object]], None] = lambda _: None,
) -> Finished:
    """Write the export to ``target``, which must not exist, and record it as complete.

    The caller holds the lock for exports and has recorded the request. Whatever goes wrong is
    recorded, too, and leaves no file.
    """
    disk = disk or Disk()
    reason = STOPPED
    try:
        check_right_archive(config.data_dir, config.guard)
        return _run(config, export, selection, target, title, disk, clock, report)
    except WrongSelection:
        reason = SELECTION
        raise
    except NotEnoughSpace:
        reason = SPACE
        raise
    except (ArchiveError, OSError):
        reason = ARCHIVE
        raise
    except Exception:
        reason = ERROR
        raise
    finally:
        _end_if_unfinished(config, export, target, reason, disk, clock)


def _end_if_unfinished(
    config: StorageConfig,
    export: str,
    target: Path,
    reason: str,
    disk: Disk,
    clock: Callable[[], datetime],
) -> None:
    """Remove the file and record the failure, unless the export is complete or was cancelled."""
    try:
        record = read_exports(config.data_dir).get(export)
        if record and COMPLETED in record.steps and not record.ended:
            return
        target.unlink(missing_ok=True)
        if record and not record.ended:
            details = {"reason": reason}
            record_export(config.data_dir, config.guard, export, FAILED, clock(), details, disk)
    except (ArchiveError, OSError) as error:
        # The worker records it later, when the archive can be written again.
        log.error("the end of export %s cannot be recorded: %s", export, describe_error(error))


def _run(
    config: StorageConfig,
    export: str,
    selection: Selection,
    target: Path,
    title: str,
    disk: Disk,
    clock: Callable[[], datetime],
    report: Callable[[dict[str, object]], None],
) -> Finished:
    store = config.data_dir / "store"
    with ExitStack() as stack:
        with open_states(config.data_dir, config.index_dir) as states:
            plan = stack.enter_context(make_plan(states, store, selection))
        # From here on, the index is not needed: a long read would disturb backups.
        totals = plan.totals
        check_space(config, target.parent, space_needed(plan), disk)
        meter = _Meter(config, target.parent, disk, totals.items, totals.size, report)
        with disk.create(target, 0o600) as file:
            result: Result = build(file, store, plan, selection, title, meter.written)
        disk.sync_file(target)
        disk.sync_folder(target.parent)
        size = target.stat().st_size
        sha256 = _hash(target, size, meter)
        if result.left_out:
            # Missing content can also mean that the disk has gone.
            check_right_archive(config.data_dir, config.guard)
        keys = write_keys(disk, config.data_dir, export, plan.exported())
        details = {
            **{"run": totals.run, "items": result.items, "left_out": len(result.left_out)},
            **{"size": size, "sha256": sha256, "keys_sha256": keys},
        }
        record_export(config.data_dir, config.guard, export, COMPLETED, clock(), details, disk)
        return Finished(target, result.items, size, sha256, len(result.left_out))


class _Meter:
    """Reports the progress, and stops the export if the space runs out."""

    def __init__(
        self,
        config: StorageConfig,
        folder: Path,
        disk: Disk,
        items: int,
        size: int,
        report: Callable[[dict[str, object]], None],
    ) -> None:
        self._config, self._folder, self._disk, self._report = config, folder, disk, report
        self._items, self._size = items, size
        self._next = CHECK_SPACE
        self._reported = 0.0

    def written(self, items: int, size: int) -> None:
        if size >= self._next:
            self._next = size + CHECK_SPACE
            check_space(self._config, self._folder, 0, self._disk)
        self._tell("writing", items, size, self._size)

    def checked(self, size: int, whole: int) -> None:
        self._tell("checking", self._items, size, whole)

    def _tell(self, phase: str, items: int, size: int, whole: int) -> None:
        now = time.monotonic()
        if now - self._reported >= REPORT_SECONDS:
            self._reported = now
            self._report(
                {
                    **{"phase": phase, "items": items, "all_items": self._items},
                    **{"size": size, "all_size": whole},
                }
            )


def _hash(path: Path, size: int, meter: _Meter) -> str:
    """Read the whole file again: this is the hash of what is really on the disk."""
    digest = hashlib.sha256()
    read = 0
    with path.open("rb") as file:
        os.posix_fadvise(file.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        while chunk := file.read(CHUNK):
            digest.update(chunk)
            read += len(chunk)
            meter.checked(read, size)
    return digest.hexdigest()


def write_progress(path: Path, progress: dict[str, object]) -> None:
    """Replace the file with the progress. It is only for the page, so an error does not matter."""
    temporary = path.with_name(f".{path.name}")
    try:
        temporary.write_text(json.dumps(progress))
        temporary.replace(path)
    except OSError as error:
        log.warning("the progress cannot be written: %s", error)
