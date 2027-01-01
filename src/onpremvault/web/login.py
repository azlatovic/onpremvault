"""One local administrator: password, sessions, and slowing down whoever guesses."""

import base64
import hashlib
import secrets
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from onpremvault.local import read_private, write_private
from onpremvault.web.access import client_group

FILE_NAME = "web-password.json"
SHORTEST = 12
LONGEST = 1000
# About 0.35 s and 128 MB for every try. The file has the values it was made with.
COST, BLOCK, PARALLEL = 2**17, 8, 1
MAX_MEMORY = 512 << 20

SESSION = timedelta(hours=12)
MAX_SESSIONS = 100
FREE_TRIES = 5
FIRST_WAIT, LONGEST_WAIT = timedelta(minutes=1), timedelta(minutes=15)
FORGET = timedelta(days=1)
# For all addresses together: so many wrong passwords in this time, then everybody has to wait.
ALL_TRIES, ALL_PERIOD = 20, timedelta(minutes=15)

WRONG = "The password is wrong."
BUSY = "Another login is being checked. Try again."


class Password:
    """The stored hash of the password. The password itself is never stored."""

    def __init__(self, folder: Path) -> None:
        self.path = folder / FILE_NAME

    def save(self, password: str) -> None:
        """Store a new password. Raises ``ValueError`` if it is too short or too long."""
        if not SHORTEST <= len(password) <= LONGEST:
            raise ValueError(f"the password needs {SHORTEST} to {LONGEST} characters")
        salt = secrets.token_bytes(16)
        write_private(
            self.path,
            {
                **{"algorithm": "scrypt", "n": COST, "r": BLOCK, "p": PARALLEL},
                "salt": base64.b64encode(salt).decode(),
                "hash": base64.b64encode(_hash(password, salt, COST, BLOCK, PARALLEL)).decode(),
            },
        )

    def version(self) -> str | None:
        """Return a text that changes with every new password; None if none is set."""
        data = self._read()
        return data["salt"] if data else None

    def is_right(self, password: str) -> bool:
        data = self._read()
        if data is None or len(password) > LONGEST:
            return False
        salt, expected = base64.b64decode(data["salt"]), base64.b64decode(data["hash"])
        found = _hash(password, salt, data["n"], data["r"], data["p"])
        return secrets.compare_digest(found, expected)

    def _read(self) -> dict[str, Any] | None:
        """Read the file. A damaged one is like none: nobody can log in until a new one is set."""
        try:
            data = read_private(self.path)
        except ValueError:
            return None
        return data if data and data.keys() >= {"n", "r", "p", "salt", "hash"} else None


def _hash(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    text = password.encode(errors="surrogatepass")
    return hashlib.scrypt(text, salt=salt, n=n, r=r, p=p, maxmem=MAX_MEMORY, dklen=32)


@dataclass(frozen=True)
class Session:
    """Somebody who has logged in. ``token`` must be in every form that changes something."""

    token: str
    ends: datetime
    password: str  # the version of the password that was used


@dataclass
class _Failures:
    """The wrong passwords of one visitor since the last right one."""

    count: int
    last: datetime
    wait_until: datetime | None = None


class Login:
    """Checks passwords and remembers sessions, in memory only: a restart ends all of them."""

    def __init__(self, password: Password, clock: Callable[[], datetime]) -> None:
        self.password = password
        self._clock = clock
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()
        self._checking = threading.Lock()
        self._failures: dict[str, _Failures] = {}
        self._all_failures: deque[datetime] = deque(maxlen=ALL_TRIES)

    def try_password(self, password: str, client: str) -> tuple[str | None, str]:
        """Return the secret for the cookie of a new session, or None and the reason."""
        version, problem = self.check_password(password, client)
        if version is None:
            return None, problem
        secret = secrets.token_urlsafe(32)
        now = self._clock()
        with self._lock:
            alive = [(key, each) for key, each in self._sessions.items() if each.ends > now]
            self._sessions = dict(alive[-MAX_SESSIONS + 1 :])
            self._sessions[_key(secret)] = Session(
                secrets.token_urlsafe(32), now + SESSION, version
            )
        return secret, ""

    def check_password(self, password: str, client: str) -> tuple[str | None, str]:
        """Return the version of the password if it is right, or None and the reason.

        ``client`` is the address of the visitor. Each one has its own limit, and there is one for
        all together. Whoever is logged in already stays logged in.
        """
        visitor = client_group(client)
        if waiting := self._waiting(visitor):
            return None, waiting
        if not self._checking.acquire(timeout=5):  # one at a time, because of the memory
            return None, BUSY
        try:
            if waiting := self._waiting(visitor):
                return None, waiting
            version = self.password.version()
            if version is None or not self.password.is_right(password):
                self._count_failure(visitor)
                return None, self._waiting(visitor) or WRONG
            self._failures.pop(visitor, None)
            return version, ""
        finally:
            self._checking.release()

    def session(self, secret: str) -> Session | None:
        """Return the session of a cookie if it is still valid."""
        with self._lock:
            found = self._sessions.get(_key(secret))
        if found is None or found.ends <= self._clock():
            return None
        return found if found.password == self.password.version() else None

    def end(self, secret: str) -> None:
        with self._lock:
            self._sessions.pop(_key(secret), None)

    def _count_failure(self, visitor: str) -> None:
        now = self._clock()
        # The limit for all keeps this short, too.
        self._failures = {k: f for k, f in self._failures.items() if now - f.last < FORGET}
        failures = self._failures.setdefault(visitor, _Failures(0, now))
        failures.count += 1
        failures.last = now
        if failures.count >= FREE_TRIES:
            wait = FIRST_WAIT * 2 ** min(failures.count - FREE_TRIES, 10)
            failures.wait_until = now + min(wait, LONGEST_WAIT)
        self._all_failures.append(now)

    def _waiting(self, visitor: str) -> str | None:
        ends = []
        failures = self._failures.get(visitor)
        if failures and failures.wait_until:
            ends.append(failures.wait_until)
        if len(self._all_failures) == ALL_TRIES:
            ends.append(self._all_failures[0] + ALL_PERIOD)
        left = max(ends, default=self._clock()) - self._clock()
        if left <= timedelta(0):
            return None
        minutes = -(-left // timedelta(minutes=1))
        return f"Too many wrong passwords. Try again in {minutes} min."


def _key(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()
