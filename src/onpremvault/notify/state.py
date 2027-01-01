"""What was already sent, in a local file. Losing it only means that a mail comes twice."""

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path

from onpremvault.local import read_private, write_private

STATE_FILE = "notify.json"


@dataclass
class NotifyState:
    """Times are ISO texts. ``sent`` are the open problems that somebody was told about.

    Their keys begin with the archive ID of the worker and a slash.
    """

    since: str = ""
    checked: str = ""
    sent: dict[str, str] = field(default_factory=dict)
    last_mail: str = ""
    error: str = ""
    joined: dict[str, str] = field(default_factory=dict)  # when each worker was first seen
    exports: dict[str, str] = field(default_factory=dict)  # what was said about each export

    def time(self, name: str) -> datetime | None:
        value = getattr(self, name)
        return datetime.fromisoformat(value) if value else None


def load_state(folder: Path) -> NotifyState:
    """Read the file. A damaged one is like none."""
    try:
        data = read_private(folder / STATE_FILE) or {}
        state = NotifyState(**{f.name: data[f.name] for f in fields(NotifyState) if f.name in data})
        for name in ("since", "checked", "last_mail"):
            state.time(name)
        if not all(isinstance(each, dict) for each in (state.sent, state.joined, state.exports)):
            return NotifyState()
        for since in state.joined.values():
            datetime.fromisoformat(since)
        if not isinstance(state.error, str):
            return NotifyState()
    except (TypeError, ValueError):
        return NotifyState()
    return state


def save_state(folder: Path, state: NotifyState) -> None:
    write_private(folder / STATE_FILE, asdict(state))


@contextmanager
def only_one(folder: Path) -> Iterator[bool]:
    """Yield False if another process is sending right now."""
    folder.mkdir(0o700, parents=True, exist_ok=True)
    descriptor = os.open(folder / "notify.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(descriptor)
