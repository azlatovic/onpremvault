"""The public interface of the storage engine."""

import logging
import sqlite3
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Self

from onpremvault.storage.disk import Disk
from onpremvault.storage.errors import (
    ArchiveError,
    DamagedFile,
    DiskFull,
    DiskMissing,
    WrongArchive,
    describe_error,
)
from onpremvault.storage.exports import export_lock, read_exports, read_keys
from onpremvault.storage.format import (
    MANIFEST,
    RunInfo,
    is_finished,
    list_runs,
    read_changes,
    read_manifest,
    read_run_info,
)
from onpremvault.storage.gc import DeletionResult, GarbageReport, delete_garbage, find_garbage
from onpremvault.storage.guard import (
    DiskState,
    Guard,
    check_disk,
    check_identity,
    check_mount,
    read_marker,
    space_problem,
    tenant_problem,
)
from onpremvault.storage.index import Index
from onpremvault.storage.lock import WriterLock
from onpremvault.storage.names import TEMP_NAME
from onpremvault.storage.retention import Retention, prune
from onpremvault.storage.run import Run, ScopeSummary
from onpremvault.storage.system import back_up_index, check_format, save_copy, save_settings
from onpremvault.storage.view import ViewResult, build_view

log = logging.getLogger(__name__)

Hardlinks = Literal["auto", "off"]


@dataclass
class ReindexReport:
    """The result of a reindex. ``problems`` is empty for an intact archive."""

    runs: int = 0
    items: int = 0
    problems: list[str] = field(default_factory=list)


class Archive:
    """An archive on disk. Use ``Archive.open`` in a ``with`` statement."""

    def __init__(
        self,
        data: Path,
        index_folder: Path,
        *,
        guard: Guard,
        hardlinks: Hardlinks,
        retention: Retention,
        settings: Mapping[str, str],
        clock: Callable[[], datetime],
        disk: Disk,
    ) -> None:
        self._data = data
        self._guard = guard
        self._runs = data / "runs"
        self._index_folder = index_folder
        self._links = hardlinks == "auto"
        self._retention = retention
        self._settings = settings
        self._clock = clock
        self._disk = disk
        self._lock = WriterLock(data / ".system" / "lock")
        self._index: Index | None = None
        self._run: Run | None = None
        self._logged: set[str] = set()
        self._state_logged = False

    @classmethod
    def open(
        cls,
        data: Path,
        index_folder: Path,
        *,
        guard: Guard,
        hardlinks: Hardlinks = "auto",
        retention: Retention | None = None,
        settings: Mapping[str, str] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        disk: Disk | None = None,
    ) -> Self:
        """Open an archive. Nothing is written yet; ``create_archive`` makes a new one.

        Raises ``ArchiveError`` if the archive has another format version. ``guard`` says which
        archive it must be; that is checked before anything is written.

        ``settings`` are the ``OPV_*`` settings; the harmless ones are saved in ``.system/``.
        """
        if not data.is_dir():
            raise DiskMissing(f"the data folder {data} does not exist. Is the disk mounted?")
        check_format(data)
        return cls(
            data,
            index_folder,
            guard=guard,
            hardlinks=hardlinks,
            retention=retention or Retention(),
            settings=settings or {},
            clock=clock,
            disk=disk or Disk(),
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        """Release everything. A run in progress stays unfinished."""
        try:
            if self._run:
                self._run.abandon()
                self._run = None
            if self._index:
                self._index.close()
                self._index = None
        finally:
            self._lock.release()

    def check(self) -> DiskState:
        """Raise an error unless a backup could write here now; otherwise describe the disk."""
        self._check_archive(tenant=True)
        return check_disk(self._data, self._guard, self._disk, need_space=True)

    def check_and_log(self, *, tenant: bool = True, need_space: bool = True) -> DiskState:
        """Check everything before writing, and log what was not logged before.

        ``begin_run`` and all other operations that write do this themselves.
        """
        self._check_archive(tenant=tenant)
        state = check_disk(self._data, self._guard, self._disk, need_space=need_space)
        if not self._state_logged:
            log.info("%s: %s", self._data, state)
            self._state_logged = True
        for warning in state.warnings:
            self._warn(warning)
        return state

    def _warn(self, warning: str) -> None:
        if warning not in self._logged:
            log.warning("%s", warning)
        self._logged.add(warning)

    def _check_space(self) -> None:
        if problem := space_problem(self._disk, self._data, self._guard):
            raise DiskFull(problem)

    def _check_archive(self, *, tenant: bool) -> None:
        """Refuse any other archive; with ``tenant`` also one of another tenant."""
        check_mount(self._data, self._guard)  # an unmounted folder explains a missing file
        check_identity(self._data, self._guard)
        problem = tenant_problem(self._data, read_marker(self._data) or {}, self._guard.tenant_id)
        if problem and tenant:
            raise WrongArchive(problem)
        if problem:
            self._warn(problem)

    # --- runs

    def begin_run(self) -> Run:
        """Start a run; only one can be in progress per archive."""
        if self._run:
            raise ArchiveError(f"run {self._run.run_id} is still in progress")
        self.check_and_log()
        self._prepare()
        self._lock.acquire()
        try:
            index = self._current_index()
            save_settings(self._disk, self._data, self._settings, self._guard)
            self._clean_up()
            started = self._clock().astimezone(UTC)
            self._run = Run(
                self._disk,
                self._data,
                self._new_run_id(started),
                index,
                started=started,
                clock=self._clock,
                links=self._links,
                guard=self._guard,
                check_space=self._check_space,
                before_end=lambda: self._check_archive(tenant=True),
                on_finished=self._after_run,
            )
        except BaseException:
            self._lock.release()
            raise
        return self._run

    def get_delta_link(self, name: str) -> str | None:
        """Return the delta link saved by the last finished run that set it."""
        if self._run:
            assert self._index is not None
            return self._index.delta_link(name)
        with self._writing():
            return self._current_index().delta_link(name)

    # --- the history of backups

    def content_size(self) -> int:
        """Return the size of all stored content, by the index. Only after a run."""
        assert self._index is not None
        return self._index.content_size()

    def finished_runs(self) -> list[RunInfo]:
        """Return what the index knows about all finished runs. Only after a run."""
        assert self._index is not None
        return self._index.finished_runs()

    def run_totals(self, kinds: Collection[str]) -> dict[str, ScopeSummary]:
        """Return the items, size and changes of all finished runs. Only after a run.

        ``kinds`` are the first parts of the scopes whose entries count as items; others, such
        as files derived from an item, only count in the size.
        """
        assert self._index is not None
        totals = self._index.run_totals(kinds)
        return {run: ScopeSummary(**numbers) for run, numbers in totals.items()}

    def save_history(self, source: Path, run_id: str) -> None:
        """Save a copy of the local history file in ``.system/history/``.

        It is not part of the archive: nothing here reads it, and it may be missing.
        """
        with self._writing(tenant=True):
            save_copy(self._disk, self._data, "history", source, run_id)

    # --- other operations

    def view(self, when: datetime, target: Path) -> ViewResult:
        """Build a folder with the state at a time. Needs neither the index nor the lock.

        It must also work on a rescued disk, so an unexpected archive only gives a warning.
        """
        try:
            if self._guard.archive_id:
                check_identity(self._data, self._guard)
        except ArchiveError as error:
            log.warning("%s", error)
        return build_view(self._data, when, target, links=self._links)

    def gc(self, *, to_delete: bool = False) -> GarbageReport:
        """Report content that no manifest and no change list refers to.

        With ``to_delete``, an archive of another tenant is refused already here.
        """
        with self._writing(tenant=to_delete):
            return find_garbage(self._data)

    def delete_garbage(self, report: GarbageReport) -> DeletionResult:
        """Delete the files of a report that are still unreferenced, and log them.

        Raises ``ArchiveError`` without deleting anything if the archive is not in order.
        """
        with self._writing(tenant=True):
            lock = export_lock(self._data)
            lock.acquire()  # an export reads content for hours
            try:
                return delete_garbage(
                    self._disk, self._data, self._index_folder, report, self._clock()
                )
            finally:
                lock.release()

    def reindex(self) -> ReindexReport:
        """Rebuild the index from ``runs/`` and check that all content exists."""
        report = ReindexReport()
        with self._writing(tenant=True):
            index = self._open_index()
            if index.last_run() and not self._finished_runs():
                raise ArchiveError(f"{self._runs} is empty. Is the right disk mounted?")
            with index:
                index.clear()
                gap = False
                for run_id in self._finished_runs():
                    gap = self._reindex_run(index, run_id, gap, report)
                    report.runs += 1
                self._load_unfinished(index)
                report.problems += self._load_exports(index)
                report.items = index.item_count()
            for row in index.all_contents():
                path = self._data / "store" / row["store"]
                if not path.is_file() or path.stat().st_size != row["size"]:
                    report.problems.append(f"content is missing or damaged: {row['store']}")
        return report

    # --- internals

    def _reindex_run(self, index: Index, run_id: str, gap: bool, report: ReindexReport) -> bool:
        """Apply one run; return whether the state is uncertain afterwards."""
        folder = self._runs / run_id
        try:
            info = read_run_info(folder)
        except DamagedFile as error:
            report.problems.append(str(error))
            return True
        try:
            # Read the list twice: a damaged line must not leave half of a run applied.
            for _ in read_changes(folder, info):
                pass
            index.apply_changes(info, read_changes(folder, info))
            if not gap:
                index.check_count(info)
        except DamagedFile as error:
            report.problems.append(str(error))
            gap = True
        if not (folder / MANIFEST).exists():
            return gap
        try:
            for _ in read_manifest(folder):
                pass
        except DamagedFile as error:
            report.problems.append(str(error))
            return gap
        if index.apply_manifest(info, read_manifest(folder)) and not gap:
            report.problems.append(f"run {run_id}: change list and manifest differ")
        return False

    def _after_run(self, info: RunInfo) -> str | None:
        """Housekeeping. The run already counts, so a problem here is only returned."""
        assert self._index is not None
        self._run = None
        try:
            if pruned := prune(self._disk, self._runs, self._retention):
                log.info("removed the manifests of %d old runs", len(pruned))
            back_up_index(self._disk, self._data, self._index, info.run)
        except (OSError, sqlite3.Error) as error:
            return (
                f"run {info.run} is complete, but the work after it failed: {describe_error(error)}"
            )
        finally:
            self._lock.release()
        return None

    def _finished_runs(self) -> list[str]:
        return [run_id for run_id in list_runs(self._runs) if is_finished(self._runs / run_id)]

    def _prepare(self) -> None:
        for name in ("store", "runs", ".system"):
            for folder in self._disk.make_folder(self._data / name, self._data):
                self._disk.sync_folder(folder)

    @contextmanager
    def _writing(self, *, tenant: bool = False) -> Iterator[None]:
        """Hold the writer lock outside a run."""
        if self._run:
            raise ArchiveError(f"run {self._run.run_id} is still in progress")
        self.check_and_log(tenant=tenant, need_space=False)
        self._prepare()
        self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()

    def _open_index(self) -> Index:
        if self._index is None:
            self._index = Index(self._index_folder)
        return self._index

    def _current_index(self) -> Index:
        """Return the index after applying finished runs that it does not have yet."""
        index = self._open_index()
        finished = self._finished_runs()
        last = index.last_run()
        if last and last not in finished:
            raise ArchiveError(
                f"run {last} is in the index but not in {self._runs}. Is the right disk "
                "mounted? If it is, run 'opv reindex'."
            )
        known = index.run_ids()
        try:
            for run_id in finished:
                if run_id in known:
                    continue
                if last and run_id < last:
                    raise DamagedFile(f"run {run_id} is missing from the index")
                info = read_run_info(self._runs / run_id)
                with index:
                    index.apply_changes(info, read_changes(self._runs / run_id, info))
                    index.check_count(info)
        except DamagedFile as error:
            raise ArchiveError(f"{error}. Run 'opv reindex'.") from error
        with index:
            self._load_unfinished(index)
            for problem in self._load_exports(index):
                self._warn(problem)
        return index

    def _load_unfinished(self, index: Index) -> None:
        """Make the contents recorded by interrupted runs known."""
        for run_id in list_runs(self._runs):
            folder = self._runs / run_id
            if is_finished(folder) or index.is_loaded(run_id):
                continue
            if (folder / "changes.jsonl").exists():
                for change in read_changes(folder):
                    if change.entry:
                        index.add_content(change.entry)
            index.set_loaded(run_id)

    def _load_exports(self, index: Index) -> list[str]:
        """Make the items of confirmed exports known; a damaged list counts as not exported."""
        problems = []
        known = index.known_exports()
        for export, record in read_exports(self._data).items():
            if record.counts and export not in known:
                try:
                    index.add_export(export, read_keys(self._data, record))
                except DamagedFile as error:
                    problems.append(f"{error}. Its items count as not exported.")
        return problems

    def _clean_up(self) -> None:
        """Remove temporary files if the previous run was interrupted."""
        runs = list_runs(self._runs)
        if not runs or is_finished(self._runs / runs[-1]):
            return
        for folder, _, files in (self._data / "store").walk():
            for name in files:
                if TEMP_NAME.fullmatch(name):
                    self._disk.unlink(folder / name)

    def _new_run_id(self, started: datetime) -> str:
        """Return an ID that sorts after all existing runs."""
        base = started.strftime("%Y-%m-%d_%H%M")
        runs = list_runs(self._runs)
        if not runs or runs[-1][: len(base)] < base:
            return base
        if runs[-1][: len(base)] > base:
            raise ArchiveError(f"the clock says {base}, but run {runs[-1]} exists already")
        number = int(runs[-1][len(base) + 1 :] or 1) + 1
        if number > 99:
            raise ArchiveError(f"too many runs in the minute {base}")
        return f"{base}-{number:02d}"
