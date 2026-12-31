"""A scheduled backup waits for another one that is running; see docs/adr/0002."""

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from onpremvault.history import Attempt, History
from onpremvault.managed import changed_at
from onpremvault.processes import is_locked, process_identity

log = logging.getLogger(__name__)

LOOK_AGAIN = 5.0  # seconds
# After the lock was taken although nobody was seen, as on a network filesystem.
TRY_AGAIN = 60.0

FREE = "free"  # nobody is in the way
NOT_NEEDED = "not-needed"  # the other backup did the work
FIRST = "first"  # still waiting for the first full backup of this archive
TOO_LONG = "too-long"


@dataclass
class Waiting:
    """Looks for other backups, and for other commands that write to the archive."""

    env: Mapping[str, str]
    state: Path
    own: int | None  # the attempt that waits
    limit: timedelta
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], object] = time.sleep

    def __post_init__(self) -> None:
        self._history = History(self.state)
        self._end = self.clock() + self.limit.total_seconds()
        self._seen: Attempt | None = None
        data = self.env.get("OPV_DATA_DIR", "").strip()
        self._data = Path(data) if data else None

    @property
    def other(self) -> datetime | None:
        """When the backup began that was waited for last."""
        return self._seen.started if self._seen else None

    def wait(self) -> str:
        """Return when nobody is in the way, or after the limit, and say which of these."""
        told = False
        while True:
            running = self._running()
            if running:
                self._seen = running
            elif not self._is_locked():
                return NOT_NEEDED if self._is_done() else FREE
            if self.clock() >= self._end:
                return FIRST if running and self._is_first() else TOO_LONG
            if not told:
                log.info("another opv command is running; waiting for it")
                told = True
            self.sleep(LOOK_AGAIN)

    def pause(self) -> None:
        """Wait a while after the archive was locked by somebody who cannot be seen."""
        self.sleep(TRY_AGAIN)

    def is_over(self) -> bool:
        return self.clock() >= self._end

    def _running(self) -> Attempt | None:
        """Return the oldest other backup whose process still exists.

        It counts until its process has ended: after the run, it still copies the history.
        """
        for attempt in reversed(self._history.attempts(limit=20)):
            if attempt.id == self.own or attempt.pid is None or attempt.process is None:
                continue
            if process_identity(attempt.pid) == attempt.process:
                return attempt
        return None

    def _is_locked(self) -> bool:
        return self._data is not None and is_locked(self._data / ".system" / "lock")

    def _is_done(self) -> bool:
        """Tell whether the other backup was complete and had the settings that apply now."""
        if self._seen is None:
            return False
        attempt = self._history.attempt(self._seen.id)
        changed = changed_at(self.env)
        return (
            attempt is not None
            and attempt.outcome == "ok"
            and (changed is None or changed < attempt.started)
        )

    def _is_first(self) -> bool:
        """Tell whether the archive has no finished run yet."""
        try:
            return self._data is not None and not any(self._data.glob("runs/*/run.json"))
        except OSError:
            return False
