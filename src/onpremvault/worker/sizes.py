"""Measuring the OneDrives in the background, for the admin: one request per user takes a while."""

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from onpremvault.causes import cause_of
from onpremvault.sharepoint.onedrive import Sizes

log = logging.getLogger(__name__)

KEEP_SECONDS = 60.0  # a result that is this new is not asked for again
WAIT_SECONDS = 5.0  # enough for a small tenant, so that its result is there at once


class Measurement:
    """At most one at a time. The last result stays until the worker is restarted."""

    def __init__(self, measure: Callable[[], Sizes]) -> None:
        self._measure = measure
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._result: dict[str, Any] = {"state": "none"}
        self._done: float | None = None

    def start(self) -> None:
        """Begin, unless it runs already or just ended well, and wait a moment for the result."""
        with self._lock:
            if self._done is not None and time.monotonic() - self._done < KEEP_SECONDS:
                return
            if self._thread is None or not self._thread.is_alive():
                self._result = {"state": "running"}
                self._thread = threading.Thread(target=self._run, name="sizes", daemon=True)
                self._thread.start()
            thread = self._thread
        thread.join(WAIT_SECONDS)

    def state(self) -> dict[str, Any]:
        return self._result

    def _run(self) -> None:
        try:
            sizes = self._measure()
        except Exception as error:
            log.warning("the OneDrives could not be measured: %s", error)
            self._result = {"state": "failed", "cause": cause_of(error)}
            return
        self._result = {
            "state": "done",
            "time": datetime.now(UTC).isoformat(),
            "users": [[address, used] for address, used in sizes.used.items()],
            "failed": sizes.failed,
        }
        self._done = time.monotonic()
