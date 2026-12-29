"""Which processes are running: recognising our own backup, and ending it with SIGTERM."""

import os
import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import FrameType


class Terminated(KeyboardInterrupt):
    """SIGTERM arrived. Handled like Ctrl+C, so that everything is closed properly."""


@contextmanager
def terminate_like_interrupt() -> Iterator[None]:
    """Turn the first SIGTERM into ``Terminated``; more of them would only disturb the clean-up."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def handle(number: int, frame: FrameType | None) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise Terminated

    previous = signal.signal(signal.SIGTERM, handle)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def process_identity(pid: int) -> str | None:
    """Return a text that no other process ever has, or None if the process has ended.

    A process ID alone is used again by the system, also after a restart.
    """
    try:
        # The name in parentheses can contain anything; the start time is field 22.
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None
    return None if fields[0] in "ZX" else f"{boot}:{fields[19]}"


def terminate(pid: int, identity: str) -> bool:
    """Send SIGTERM to exactly this process; return False if it has ended already."""
    try:
        descriptor = os.pidfd_open(pid)
    except ProcessLookupError:
        return False
    try:
        # The descriptor belongs to one process, so checking after opening it leaves no gap.
        if process_identity(pid) != identity:
            return False
        signal.pidfd_send_signal(descriptor, signal.SIGTERM)
    except ProcessLookupError:
        return False
    finally:
        os.close(descriptor)
    return True


def is_locked(path: Path) -> bool:
    """Tell whether any process holds an ``flock`` on a file, without touching the lock.

    Trying to lock it could make a backup fail that starts at the same moment. Some network
    filesystems do not show their locks here, so False is not a promise.
    """
    try:
        status = path.stat()
        locks = Path("/proc/locks").read_text().splitlines()
    except OSError:
        return False
    device = f"{os.major(status.st_dev):02x}:{os.minor(status.st_dev):02x}:{status.st_ino}"
    return any(
        fields[1] == "FLOCK" and device in fields for fields in (line.split() for line in locks)
    )
