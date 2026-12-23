"""The one thread that writes to the archive, shared by everything that is backed up."""

import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from onpremvault.graph.auth import AuthError
from onpremvault.graph.client import ClientStopped
from onpremvault.storage import Archive, ArchiveError


class Stopped(Exception):
    """The backup is being abandoned because of a problem elsewhere."""


# These end the whole backup; anything else is an error of one mailbox, library or file.
FATAL = (AuthError, ArchiveError, OSError, sqlite3.Error, Stopped, ClientStopped)


def describe_unexpected(error: Exception) -> str:
    """Tell only the type and place: the message could quote what is being backed up."""
    trace = error.__traceback__
    while trace and trace.tb_next:
        trace = trace.tb_next
    place = f"{trace.tb_frame.f_code.co_name}:{trace.tb_lineno}" if trace else "?"
    return f"unexpected {type(error).__name__} in {place}"


class Writer:
    """Makes the storage calls of all mailboxes and libraries in one thread.

    Only receiving content (``Run.receive`` and ``Run.discard``) may happen in other threads.

    The first call that fails because of the archive or its disk ends the whole backup.
    """

    def __init__(self, archive: Archive, on_stop: Callable[[], None] = lambda: None) -> None:
        self.archive = archive
        self.failure: BaseException | None = None  # the first one; later ones only follow it
        self._thread = ThreadPoolExecutor(1, "storage")
        self._stopped = False
        self._on_stop = on_stop
        self.run = self.call(archive.begin_run)

    def call[**P, T](self, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """Run a function in the storage thread and wait for its result."""
        if self._stopped:
            raise Stopped

        def run() -> T:
            try:
                return function(*args, **kwargs)
            except (ArchiveError, OSError, sqlite3.Error) as error:
                self.stop(error)
                raise

        return self._thread.submit(run).result()

    def stop(self, reason: BaseException) -> None:
        """Make every further call and request fail, so that everything ends soon."""
        if self.failure is None and not isinstance(reason, (Stopped, ClientStopped)):
            self.failure = reason
        self._stopped = True
        self._on_stop()

    def close(self) -> None:
        self._thread.shutdown()
