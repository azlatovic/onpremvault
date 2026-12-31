"""All workers together: bringing the copies up to date without waiting for a slow worker."""

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from onpremvault.admin.answers import Status
from onpremvault.admin.client import NOT_UNDERSTOOD, Declined, Unusable, WorkerClient
from onpremvault.admin.copy import Contact, Copy
from onpremvault.admin.pairing import Worker, WorkerStore
from onpremvault.config import state_folder
from onpremvault.history import Cursor, History

log = logging.getLogger(__name__)

MAX_PORTIONS = 2000
AGAIN_SECONDS = 15.0  # after a failure


def update(worker: Worker, copy: Copy, now: datetime) -> Status | None:
    """Copy everything new from a worker. Never raises; the contact says what went wrong."""
    try:
        with copy.updating() as alone:
            if not alone:
                return None
            client = WorkerClient(worker)
            try:
                status = client.status()
                history_ok = _copy_history(client, copy)
            except Unusable as error:
                _log_once(copy, worker, str(error))
                copy.not_reached(now, str(error))
                return None
            except Declined as error:
                log.warning("%s: declined with %s", worker.name, error)
                copy.not_reached(now, NOT_UNDERSTOOD)
                return None
            copy.reached(now, status, history_ok=history_ok)
            return status
    except OSError as error:
        log.error("%s: what is known about it cannot be stored: %s", worker.name, error)
        return None


def _log_once(copy: Copy, worker: Worker, problem: str) -> None:
    if copy.contact().problem != problem:
        log.warning("worker %s: %s", worker.name, problem)


def _copy_history(client: WorkerClient, copy: Copy) -> bool:
    """Return False if the history of the worker, or the copy, cannot be used."""
    known, cursor = copy.cursor()
    try:
        for _ in range(MAX_PORTIONS):
            portion = client.history(cursor)
            if not portion.history:
                return True  # the worker has none yet
            if portion.history != known and known is not None or portion.last < cursor.change:
                log.warning("worker %s has another history now", client.worker.name)
                copy.start_again()
                known, cursor = None, Cursor()
                continue
            before, cursor = cursor, copy.apply(portion)
            known = portion.history
            if not portion.more:
                return True
            if cursor == before:
                raise Unusable(NOT_UNDERSTOOD)  # it would never end
        raise Unusable(NOT_UNDERSTOOD)
    except Declined as error:
        log.warning("worker %s cannot read its history: %s", client.worker.name, error)
        return False
    except (sqlite3.Error, ValueError) as error:
        log.error("the copy of the history of %s cannot be written: %s", client.worker.name, error)
        return False


@dataclass
class _Member:
    """One worker with its copy, and when it was asked."""

    worker: Worker
    copy: Copy
    lock: threading.Lock
    asked: float | None = None
    failed: bool = False
    status: Status | None = None
    thread: threading.Thread | None = None


class Fleet:
    """All paired workers. The list is read again every time, so pairing needs no restart."""

    def __init__(
        self,
        env: Mapping[str, str],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = WorkerStore.from_env(env)
        self._folder = state_folder(env) / "workers"
        self._clock = clock
        self._members: dict[str, _Member] = {}
        self._lock = threading.Lock()

    def workers(self) -> list[Worker]:
        """Return all workers by name. Raises ``ValueError`` or ``OSError`` if one is damaged."""
        workers = self._store.load()
        with self._lock:
            old = self._members
            self._members = {}
            for worker in workers:
                member = old.get(worker.archive_id)
                if member is None or member.worker != worker:
                    copy = Copy(self._folder / worker.archive_id)
                    member = _Member(worker, copy, threading.Lock())
                self._members[worker.archive_id] = member
        return workers

    def refresh(self, workers: Iterable[Worker], *, wait: float, older_than: float = 0.0) -> None:
        """Ask all of them at the same time, and wait at most ``wait`` seconds for all together.

        One that is slow continues in the background; meanwhile its copy is used as it is.
        """
        threads = []
        for worker in workers:
            member = self._members[worker.archive_id]
            with member.lock:
                running = member.thread is not None and member.thread.is_alive()
                pause = max(older_than, AGAIN_SECONDS if member.failed else 0.0)
                now = time.monotonic()
                if not running:
                    if member.asked is not None and now - member.asked < pause:
                        continue
                    member.asked = now
                    member.thread = threading.Thread(
                        target=self._update, args=(member,), daemon=True, name="worker"
                    )
                    member.thread.start()
                assert member.thread
                threads.append(member.thread)
        end = time.monotonic() + wait
        for thread in threads:
            thread.join(max(0.0, end - time.monotonic()))

    def _update(self, member: _Member) -> None:
        status = update(member.worker, member.copy, self._clock())
        member.failed, member.status = status is None, status

    def forget_age(self, worker: Worker) -> None:
        """Ask the worker again the next time, because something was changed there."""
        self._members[worker.archive_id].asked = None

    def contact(self, worker: Worker) -> Contact:
        return self._members[worker.archive_id].copy.contact()

    def status(self, worker: Worker) -> Status | None:
        """Return the last status with the running backup; None if the last contact failed."""
        return self._members[worker.archive_id].status

    def history(self, worker: Worker) -> History:
        return History(self._members[worker.archive_id].copy.folder)

    def client(self, worker: Worker) -> WorkerClient:
        return WorkerClient(worker)
