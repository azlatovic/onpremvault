"""Links that give the script to somebody without a login: once, and for one hour."""

import fcntl
import hashlib
import os
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from onpremvault.local import read_private, write_private

VALID = timedelta(hours=1)
MAX_LINKS = 100


class Links:
    """The file with the open links. It has only hashes, so reading it does not open anything."""

    def __init__(
        self, state: Path, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._path = state / "script-links.json"
        self._clock = clock

    def create(self, archive_id: str) -> str:
        token = secrets.token_urlsafe(32)
        with self._changing() as links:
            links[_hash(token)] = [archive_id, (self._clock() + VALID).isoformat()]
            while len(links) > MAX_LINKS:
                links.pop(next(iter(links)))
        return token

    def find(self, token: str) -> str | None:
        """Return the archive ID that a link is for, without using it up."""
        entry = self._load().get(_hash(token))
        return entry[0] if entry else None

    def use(self, token: str) -> bool:
        """Use a link up; False if somebody else was faster or it is too old."""
        with self._changing() as links:
            return links.pop(_hash(token), None) is not None

    def _load(self) -> dict[str, list[str]]:
        """Return the links that are still valid. A damaged file only means that there are none."""
        try:
            links = (read_private(self._path) or {}).get("links", {})
            now = self._clock()
            return {k: v for k, v in links.items() if datetime.fromisoformat(v[1]) > now}
        except (AttributeError, IndexError, TypeError, ValueError):
            return {}

    @contextmanager
    def _changing(self) -> Iterator[dict[str, list[str]]]:
        """Only one process at a time: the command and the page both write the file."""
        self._path.parent.mkdir(0o700, parents=True, exist_ok=True)
        descriptor = os.open(self._path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            links = self._load()
            yield links
            write_private(self._path, {"links": links})
        finally:
            os.close(descriptor)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
