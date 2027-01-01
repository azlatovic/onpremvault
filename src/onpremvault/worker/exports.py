"""Exports for the admin: starting, showing, handing over and removing them; see docs/adr/0003."""

import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

from onpremvault.config import StorageConfig, load_export_hours, load_storage_config
from onpremvault.export.commands import confirm_export
from onpremvault.export.job import (
    CONTENT,
    INTERRUPTED,
    PROCESS,
    PROGRESS,
    REQUEST,
    TURNED_OFF,
    check_space,
    space_needed,
    staging_folder,
)
from onpremvault.export.plan import list_folders, list_owners, make_plan
from onpremvault.export.selection import Selection
from onpremvault.managed import exports_allowed
from onpremvault.processes import terminate
from onpremvault.storage import ArchiveError, NotEnoughSpace
from onpremvault.storage.disk import Disk
from onpremvault.storage.errors import ArchiveLocked
from onpremvault.storage.exports import (
    CANCELLED,
    COMPLETED,
    CONFIRMED,
    DOWNLOADED,
    EXPIRED,
    FAILED,
    REQUESTED,
    STAGING,
    ExportRecord,
    export_lock,
    new_export_id,
    read_exports,
    record_export,
)
from onpremvault.storage.format import RUN_ID
from onpremvault.storage.lines import check_right_archive
from onpremvault.storage.states import open_states

log = logging.getLogger(__name__)

SHOWN = timedelta(days=30)
LOGS = 10
ADMIN = "admin"
WATCH_SECONDS = 60.0


class NotAllowed(Exception):
    """Exports are off in this worker."""


class Busy(Exception):
    """An export is running already, or content is being deleted."""


class Gone(Exception):
    """There is no such export, or no file of it."""


@dataclass
class Handover:
    """Which bytes of a file were handed over, in this process."""

    size: int
    ranges: list[tuple[int, int]]

    def add(self, start: int, end: int) -> bool:
        """Add the bytes from ``start`` up to but without ``end``; return whether all were sent."""
        merged: list[tuple[int, int]] = []
        for first, last in sorted([*self.ranges, (start, end)]):
            if merged and first <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], last))
            else:
                merged.append((first, last))
        self.ranges = merged
        return merged == [(0, self.size)]


class Exports:
    """All exports of one worker. The record in the archive is what counts, not this object."""

    def __init__(
        self,
        env: Mapping[str, str],
        state: Path,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._env = dict(env)
        self._logs = state / "logs"
        self._clock = clock
        self._lock = threading.RLock()
        self._child: subprocess.Popen[bytes] | None = None
        self._child_export = ""
        self._handed_over: dict[str, Handover] = {}
        self.command = [sys.executable, "-P", "-m", "onpremvault", "export-job"]

    def allowed(self) -> bool:
        return exports_allowed(self._env)

    def _config(self) -> StorageConfig:
        config = load_storage_config(self._env)
        check_right_archive(config.data_dir, config.guard)
        return config

    def _require(self) -> StorageConfig:
        if not self.allowed():
            raise NotAllowed
        return self._config()

    # --- what can be chosen

    def owners(self, source: str) -> list[str]:
        config = self._require()
        with open_states(config.data_dir, config.index_dir) as states:
            return list(list_owners(states, source))

    def folders(self, selection: Selection) -> list[str]:
        """Return the folders of the only owner of a selection, at its date."""
        config = self._require()
        assert selection.owners
        with open_states(config.data_dir, config.index_dir) as states:
            return list_folders(states, selection.source, selection.owners[0], selection.state)

    def preview(self, selection: Selection) -> dict[str, Any]:
        """Count what would be exported, and tell whether there is space for it."""
        config = self._require()
        with (
            open_states(config.data_dir, config.index_dir) as states,
            make_plan(states, config.data_dir / "store", selection, exact=False) as plan,
        ):
            need = space_needed(plan)
            totals = plan.totals
        try:
            check_space(config, config.data_dir, need, Disk())
            fits = True
        except NotEnoughSpace:
            fits = False
        return {
            **{"run": totals.run, "items": totals.items, "size": totals.size, "fits": fits},
            "free": Disk().free_space(config.data_dir),
            "keep": config.guard.free_warn,
        }

    # --- one export

    def start(self, selection: Selection, admin: str, client: str) -> str:
        """Record the request and start it as a process of its own; return its ID."""
        plan = self.preview(selection)
        if not plan["fits"]:
            raise NotEnoughSpace
        with self._lock:
            self.tidy()
            config = self._require()
            lock = export_lock(config.data_dir)
            try:
                lock.acquire()
            except ArchiveLocked as error:
                raise Busy from error
            try:
                now = self._clock()
                export = new_export_id(config.data_dir, now)
                details = {
                    **{"by": ADMIN, "admin": admin, "client": client},
                    "planned": {"items": plan["items"], "size": plan["size"]},
                    "selection": selection.to_json(),
                }
                record_export(config.data_dir, config.guard, export, REQUESTED, now, details)
                try:
                    folder = _make_staging(config, export)
                    (folder / REQUEST).write_text(json.dumps({"selection": selection.to_json()}))
                    assert lock.descriptor is not None
                    self._child = self._launch(export, lock.descriptor)
                    self._child_export = export
                except OSError:
                    self._end(config, export, FAILED, {"reason": "error"})
                    raise
            finally:
                lock.release()  # the process has it now
        log.info("export %s started by the admin", export)
        return export

    def _launch(self, export: str, lock: int) -> subprocess.Popen[bytes]:
        self._logs.mkdir(0o700, parents=True, exist_ok=True)
        path = self._logs / f"export-{export}.log"
        path.touch(0o600)
        for old in sorted(self._logs.glob("export-*.log"))[:-LOGS]:
            old.unlink(missing_ok=True)
        with path.open("ab") as output:
            return subprocess.Popen(
                [*self.command, export, "--lock", str(lock)],
                env=self._env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                pass_fds=(lock,),
            )

    def cancel(self, export: str) -> None:
        """End an export and remove its file. Raises ``Gone`` if there is nothing to end."""
        with self._lock:
            self.tidy()
            config = self._require()
            record = self._find(config, export)
            if record.ended:
                raise Gone
            self._end(config, export, CANCELLED)
        log.info("export %s cancelled by the admin", export)

    def confirm(self, export: str, sha256: str) -> bool:
        """Compare the hash of a saved file. If it is right, the file here is not needed any more.

        This also works after the file has expired: the export itself has not changed.
        """
        with self._lock:
            config = self._require()
            self._find(config, export)
            right = confirm_export(config, export, sha256, self._clock())
            if right is None:
                raise Gone
            if right:
                self._remove(config, export)
                log.info("export %s confirmed", export)
            return right

    def open_file(self, export: str) -> BinaryIO:
        """Open the file of a complete export. What is open can be read to the end."""
        with self._lock:
            self.tidy()
            config = self._require()
            record = self._find(config, export)
            if record.ended or COMPLETED not in record.steps:
                raise Gone
            try:
                file = (staging_folder(config, export) / CONTENT).open("rb")
            except FileNotFoundError as error:
                raise Gone from error
            size = os.fstat(file.fileno()).st_size
            self._handed_over.setdefault(export, Handover(size, []))
            return file

    def handed_over(self, export: str, start: int, end: int) -> None:
        """Remember what the admin has received; record it once it is everything."""
        with self._lock:
            handover = self._handed_over.get(export)
            if handover is None or not handover.add(start, end):
                return
            del self._handed_over[export]
            try:
                config = self._config()
                if DOWNLOADED not in self._find(config, export).steps:
                    record_export(config.data_dir, config.guard, export, DOWNLOADED, self._clock())
            except (ArchiveError, OSError, Gone) as error:
                log.error("the download of export %s cannot be recorded: %s", export, error)

    def _find(self, config: StorageConfig, export: str) -> ExportRecord:
        """Return an export that the admin asked for; those of ``opv export`` are not for it."""
        record = read_exports(config.data_dir).get(export) if RUN_ID.fullmatch(export) else None
        if record is None or record.steps[REQUESTED].get("by") != ADMIN:
            raise Gone
        return record

    # --- what the admin sees

    def recent(self) -> list[dict[str, Any]]:
        """Return the exports of the last 30 days, newest first, also if exports are off now."""
        with self._lock:
            self.tidy()
            config = self._config()
            records = reversed(read_exports(config.data_dir).values())
            return [
                self._describe(config, record)
                for record in records
                if (record.time(REQUESTED) or self._clock()) > self._clock() - SHOWN
            ]

    def _describe(self, config: StorageConfig, record: ExportRecord) -> dict[str, Any]:
        request, done = record.steps[REQUESTED], record.steps.get(COMPLETED, {})
        last = next(
            step
            for step in (CONFIRMED, CANCELLED, FAILED, EXPIRED, COMPLETED, REQUESTED)
            if step in record.steps
        )
        state = {REQUESTED: "running", COMPLETED: "ready"}.get(last, last)
        by_admin = request.get("by") == ADMIN
        completed = record.time(COMPLETED)
        expires = completed + load_export_hours(self._env) if completed and by_admin else None
        planned = request.get("planned") or {}
        # Without its hash: whoever confirms an export must take it from the saved file.
        return {
            "id": record.id,
            "state": state,
            "downloaded": DOWNLOADED in record.steps,
            "by": ADMIN if by_admin else "shell",
            "client": str(request.get("client") or ""),
            "requested": request["time"],
            "expires": expires.isoformat() if expires and state == "ready" else None,
            "selection": request.get("selection"),
            "planned_items": planned.get("items"),
            "planned_size": planned.get("size"),
            "items": done.get("items"),
            "left_out": done.get("left_out"),
            "size": done.get("size"),
            "reason": record.steps.get(last, {}).get("reason"),
            "progress": _read_progress(config, record.id) if state == "running" else None,
        }

    # --- cleaning up

    def watch(self) -> None:
        """Clean up now and every minute, in the background."""

        def run() -> None:
            while True:
                try:
                    self.tidy()
                except Exception as error:
                    log.warning("exports cannot be cleaned up now: %s", error)
                time.sleep(WATCH_SECONDS)

        threading.Thread(target=run, name="exports", daemon=True).start()

    def tidy(self) -> None:
        """End what has expired or was interrupted, and remove files that are not needed."""
        with self._lock:
            if self._child is not None:
                self._child.poll()  # otherwise it would stay as a zombie
            if "OPV_DATA_DIR" not in self._env:
                return
            config = self._config()
            records = read_exports(config.data_dir)
            allowed = self.allowed()
            for export, record in records.items():
                if not record.ended:
                    self._check(config, record, allowed=allowed)
                elif (config.data_dir / STAGING / export).exists():
                    self._remove(config, export)  # the last time, it was not possible

    def _check(self, config: StorageConfig, record: ExportRecord, *, allowed: bool) -> None:
        """Look at an export that has not ended yet."""
        completed = record.time(COMPLETED)
        by_admin = record.steps[REQUESTED].get("by") == ADMIN
        if by_admin and not allowed:
            self._end(config, record.id, CANCELLED, {"reason": TURNED_OFF})
        elif completed is None:
            lock = export_lock(config.data_dir)
            try:
                lock.acquire()
            except ArchiveLocked:
                return  # it is running
            try:
                # It may have ended since the record was read.
                now = read_exports(config.data_dir).get(record.id)
                if now and not now.ended and COMPLETED not in now.steps:
                    self._end(config, record.id, FAILED, {"reason": INTERRUPTED})
            finally:
                lock.release()
        elif by_admin:
            file = staging_folder(config, record.id) / CONTENT
            if self._clock() >= completed + load_export_hours(self._env) or not file.exists():
                self._end(config, record.id, EXPIRED)

    def _end(
        self,
        config: StorageConfig,
        export: str,
        step: str,
        details: Mapping[str, object] | None = None,
    ) -> None:
        """Record the end, stop the process if it is running, and remove the file."""
        record_export(config.data_dir, config.guard, export, step, self._clock(), details)
        child = self._child
        if child is not None and child.poll() is None and self._child_export == export:
            child.terminate()
            try:
                child.wait(10)
            except subprocess.TimeoutExpired:
                log.warning("export %s has not ended yet", export)
        elif found := _read_process(config, export):
            terminate(*found)  # started before this service was restarted
        self._remove(config, export)

    def _remove(self, config: StorageConfig, export: str) -> None:
        """Remove the folder of an export that is in the record; never follows a link."""
        self._handed_over.pop(export, None)
        assert RUN_ID.fullmatch(export)
        folder = staging_folder(config, export)
        try:
            if stat.S_ISDIR(folder.parent.lstat().st_mode) and stat.S_ISDIR(folder.lstat().st_mode):
                shutil.rmtree(folder)
            else:
                log.error("%s is not a folder of an export; it is not removed", folder)
        except FileNotFoundError:
            pass
        except OSError as error:
            log.error("the file of export %s cannot be removed yet: %s", export, error)


def _make_staging(config: StorageConfig, export: str) -> Path:
    folder = staging_folder(config, export)
    if folder.parent.is_symlink():
        raise OSError(f"{folder.parent} is a link")
    for each in (folder.parent, folder):
        each.mkdir(0o700, exist_ok=each != folder)
        each.chmod(0o700)
    return folder


def _read_progress(config: StorageConfig, export: str) -> dict[str, int | str] | None:
    try:
        found = json.loads((staging_folder(config, export) / PROGRESS).read_bytes())
        return {
            "phase": str(found["phase"]),
            **{name: int(found[name]) for name in ("items", "all_items", "size", "all_size")},
        }
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _read_process(config: StorageConfig, export: str) -> tuple[int, str] | None:
    """Return the process of a running export that another instance of this service started."""
    try:
        found = json.loads((staging_folder(config, export) / PROCESS).read_bytes())
        return int(found["pid"]), str(found["process"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
