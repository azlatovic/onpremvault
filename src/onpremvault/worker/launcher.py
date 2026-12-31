"""Starting and stopping ``opv backup`` as a process of its own."""

import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from onpremvault.causes import BUSY
from onpremvault.history import Attempt, History
from onpremvault.managed import is_waiting
from onpremvault.processes import is_locked, terminate

LOGS = 10
START_SECONDS = 5.0

STARTED = "started"
ACTIVE = "active"
NOT_STARTED = "not-started"
WAITING = "waiting"  # there is no client ID yet
STOPPING = "stopping"
NOT_RUNNING = "not-running"
NOT_ALLOWED = "not-allowed"
PROTECTED = "protected"  # not started here, or the schedule relies on it

TRIGGER = "admin"  # marks what may be stopped


class Launcher:
    """Runs at most one backup at a time. The archive's own lock has the last word."""

    def __init__(self, env: Mapping[str, str], state: Path, history: History) -> None:
        self._env = dict(env)
        self._logs = state / "logs"
        self._history = history
        self._lock = threading.Lock()
        self._child: subprocess.Popen[bytes] | None = None
        data = env.get("OPV_DATA_DIR", "").strip()
        self._archive_lock = Path(data) / ".system" / "lock" if data else None
        self.command = [sys.executable, "-P", "-m", "onpremvault", "backup", "--trigger", TRIGGER]

    def other_writer(self) -> bool:
        """Tell whether any process is writing to the archive, such as ``opv reindex``."""
        return self._archive_lock is not None and is_locked(self._archive_lock)

    def _child_runs(self) -> bool:
        return self._child is not None and self._child.poll() is None

    def is_active(self) -> bool:
        return self._child_runs() or self._history.running() is not None or self.other_writer()

    def start(self) -> str:
        """Start a backup that continues when this service ends."""
        with self._lock:
            if is_waiting(self._env):
                return WAITING
            if self.is_active():
                return ACTIVE
            try:
                self._child = self._launch()
            except OSError:
                return NOT_STARTED
            deadline = time.monotonic() + START_SECONDS
            while time.monotonic() < deadline:
                newest = self._history.attempts(limit=1)
                if newest and newest[0].pid == self._child.pid:
                    return STARTED
                if self._child.poll() is not None:
                    newest = self._history.attempts(limit=1)
                    recorded = bool(newest) and newest[0].pid == self._child.pid
                    return STARTED if recorded else NOT_STARTED
                time.sleep(0.05)
            return STARTED

    def _launch(self) -> subprocess.Popen[bytes]:
        self._logs.mkdir(0o700, parents=True, exist_ok=True)
        path = self._logs / f"backup-{datetime.now(UTC):%Y%m%dT%H%M%S%f}.log"
        path.touch(0o600)
        for old in sorted(self._logs.glob("backup-*.log"))[:-LOGS]:
            old.unlink(missing_ok=True)
        with path.open("ab") as output:
            # A session of its own: closing the terminal of this service does not end it.
            return subprocess.Popen(
                self.command,
                env=self._env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    def may_stop(self, attempt: Attempt) -> bool:
        """Tell whether a backup was started here, and no scheduled one gave up because of it.

        Otherwise whoever controls the admin could prevent every scheduled backup.
        """
        if attempt.trigger != TRIGGER:
            return False
        later = self._history.attempts(since=attempt.started)
        return not any(
            other.id != attempt.id
            and other.trigger == "scheduled"
            and (other.outcome == "busy" or other.cause == BUSY)
            for other in later
        )

    def stop(self) -> str:
        """Ask the running backup to end; its run stays unfinished."""
        attempt: Attempt | None = self._history.running()
        if attempt is None or attempt.pid is None or attempt.process is None:
            return NOT_RUNNING
        if not self.may_stop(attempt):
            return PROTECTED
        try:
            return STOPPING if terminate(attempt.pid, attempt.process) else NOT_RUNNING
        except PermissionError:
            return NOT_ALLOWED
