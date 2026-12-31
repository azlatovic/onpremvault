"""Calls the API of one worker, and accepts answers only from exactly this worker."""

import json
import logging
import time
from collections.abc import Callable, Mapping
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from onpremvault.admin.answers import (
    BadAnswer,
    DriveSizes,
    Portion,
    Settings,
    Status,
    read_portion,
    read_settings,
    read_sizes,
    read_status,
    record,
    text,
    text_or_none,
)
from onpremvault.admin.pairing import Worker
from onpremvault.history import Cursor

log = logging.getLogger(__name__)

CONNECT_SECONDS = 3.0
READ_SECONDS = 15.0
WHOLE_SECONDS = 60.0  # for a whole answer, however slowly it arrives
MAX_ANSWER = 64 << 20
CHUNK = 64 << 10

# Why a worker is not used now: fixed texts, safe for the page and for mails.
NOT_REACHED = "it cannot be reached"
OTHER_CERTIFICATE = "its certificate is not the one from the pairing"
NOT_ACCEPTED = "it does not accept the address or the token of this server"
OTHER_WORKER = "it belongs to another archive or tenant now"
NOT_UNDERSTOOD = "its answer cannot be understood"


class Unusable(Exception):
    """The worker cannot be used now. The text is one of those above."""


class Declined(Exception):
    """The worker understood the request and declined it."""

    def __init__(self, status: int, error: str, reasons: list[str]) -> None:
        super().__init__(error)
        self.status = status
        self.error = error
        self.reasons = reasons


class _Pinned(HTTPAdapter):
    """Accepts one certificate only, compared before anything is sent."""

    def __init__(self, fingerprint: str) -> None:
        self._fingerprint = fingerprint
        super().__init__()

    def init_poolmanager(self, *args: Any, **options: Any) -> None:  # noqa: ANN401
        super().init_poolmanager(*args, assert_fingerprint=self._fingerprint, **options)


class WorkerClient:
    """The calls. Raises ``Unusable`` or ``Declined``."""

    def __init__(self, worker: Worker) -> None:
        self.worker = worker

    def info(self) -> dict[str, str]:
        answer = self._call("GET", "info")
        return self._read(
            lambda: {name: text(answer.get(name), 200) for name in ("host", "version")}
        )

    def status(self) -> Status:
        answer = self._call("GET", "status")
        return self._read(lambda: read_status(answer))

    def history(self, cursor: Cursor) -> Portion:
        answer = self._call(
            "GET",
            f"history?change={cursor.change}&sample={cursor.sample}&sign_in={cursor.sign_in}",
        )
        return self._read(lambda: read_portion(answer))

    def start(self) -> None:
        self._call("POST", "backup/start")

    def stop(self) -> None:
        self._call("POST", "backup/stop")

    def settings(self) -> Settings:
        answer = self._call("GET", "settings")
        return self._read(lambda: read_settings(answer))

    def change_settings(self, revision: str, settings: Mapping[str, object]) -> Settings:
        body = {"revision": revision, "settings": dict(settings)}
        answer = self._call("PUT", "settings", body)
        return self._read(lambda: read_settings(answer))

    def certificate(self) -> str:
        """Return the public certificate for Entra ID as PEM text; it still has to be checked."""
        answer = self._call("GET", "certificate")
        return self._read(lambda: text(answer.get("certificate"), 20_000))

    def check(self) -> str | None:
        """Let the worker sign in now; return the kind of problem, or None if there is none."""
        answer = self._call("POST", "check")
        return self._read(lambda: text_or_none(answer.get("cause"), 50))

    def onedrive_sizes(self, *, start: bool = False) -> DriveSizes:
        """Return how large the OneDrives are; ``start`` measures them again."""
        answer = self._call("POST" if start else "GET", "onedrive/sizes")
        return self._read(lambda: read_sizes(answer))

    @staticmethod
    def _read[T](function: Callable[[], T]) -> T:
        try:
            return function()
        except BadAnswer as error:
            log.warning("a worker sent an answer that is not valid: %s", error)
            raise Unusable(NOT_UNDERSTOOD) from error

    def _call(self, method: str, path: str, body: object = None) -> dict[str, Any]:
        with requests.Session() as session:
            session.trust_env = False  # no proxy and no .netrc
            session.mount("https://", _Pinned(self.worker.fingerprint))
            try:
                # verify=False: no authority vouches for the certificate, its fingerprint does.
                with session.request(
                    method,
                    f"{self.worker.url}/v1/{path}",
                    json=body,
                    headers={
                        "Authorization": f"Bearer {self.worker.token}",
                        "Accept-Encoding": "identity",
                    },
                    timeout=(CONNECT_SECONDS, READ_SECONDS),
                    verify=False,
                    allow_redirects=False,
                    stream=True,
                ) as response:
                    answer = self._content(response)
            except requests.exceptions.SSLError as error:
                raise Unusable(OTHER_CERTIFICATE) from error
            except (requests.RequestException, OSError) as error:
                raise Unusable(NOT_REACHED) from error
        if (
            str(answer.get("archive_id")).lower() != self.worker.archive_id
            or str(answer.get("tenant_id")).lower() != self.worker.tenant_id.lower()
        ):
            # Without the right address and token, the answer does not say whose it is.
            if response.status_code in (401, 403, 429) and "archive_id" not in answer:
                raise Unusable(NOT_ACCEPTED)
            raise Unusable(OTHER_WORKER)
        if response.status_code == 200:
            return answer
        reasons = answer.get("reasons")
        shown = [str(reason)[:500] for reason in reasons[:50]] if isinstance(reasons, list) else []
        raise Declined(response.status_code, str(answer.get("error"))[:50], shown)

    @staticmethod
    def _content(response: requests.Response) -> dict[str, Any]:
        """Read a limited amount in a limited time, and never unpack anything."""
        if response.headers.get("Content-Encoding", "identity") != "identity":
            raise Unusable(NOT_UNDERSTOOD)
        end = time.monotonic() + WHOLE_SECONDS
        content = bytearray()
        while chunk := response.raw.read1(CHUNK):
            content += chunk
            if len(content) > MAX_ANSWER:
                raise Unusable(NOT_UNDERSTOOD)
            if time.monotonic() > end:
                raise Unusable(NOT_REACHED)
        try:
            return record(json.loads(content))
        except (ValueError, RecursionError) as error:
            raise Unusable(NOT_UNDERSTOOD) from error
