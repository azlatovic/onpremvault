"""Calls the API of one worker, and accepts answers only from exactly this worker."""

import json
import logging
import re
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any
from urllib.parse import urlencode

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import HTTPError

from onpremvault.admin.answers import (
    BadAnswer,
    DriveSizes,
    Export,
    Portion,
    Preview,
    Settings,
    Status,
    export_id,
    flag,
    read_exports,
    read_portion,
    read_preview,
    read_settings,
    read_sizes,
    read_status,
    record,
    text,
    text_or_none,
    texts,
)
from onpremvault.admin.pairing import Worker
from onpremvault.export.selection import EVERYTHING, Selection
from onpremvault.history import Cursor

log = logging.getLogger(__name__)

CONNECT_SECONDS = 3.0
READ_SECONDS = 15.0
WHOLE_SECONDS = 60.0  # for a whole answer, however slowly it arrives
MAX_ANSWER = 64 << 20
CHUNK = 64 << 10
LONG_SECONDS = 120.0  # for answers that need the whole list of items
FILE_CHUNK = 256 << 10

# Why a worker is not used now: fixed texts, safe for the page and for mails.
NOT_REACHED = "it cannot be reached"
OTHER_CERTIFICATE = "its certificate is not the one from the pairing"
NOT_ACCEPTED = "it does not accept the address or the token of this server"
OTHER_WORKER = "it belongs to another archive or tenant now"
NOT_UNDERSTOOD = "its answer cannot be understood"


# verify=False: no authority vouches for the certificate, its fingerprint does.
_OPTIONS: dict[str, Any] = {
    "timeout": (CONNECT_SECONDS, READ_SECONDS),
    "verify": False,
    "allow_redirects": False,
    "stream": True,
}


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

    # --- exports

    def owners(self, source: str) -> list[str]:
        """Return the mailboxes, sites or users that are in the archive."""
        answer = self._call("GET", f"folders?{urlencode({'source': source})}")
        return self._read(lambda: texts(answer.get("owners")))

    def folders(self, chosen: Selection) -> list[str]:
        """Return the folders of the only owner of a selection, at its date."""
        assert chosen.owners
        state = chosen.state.isoformat() if chosen.state else EVERYTHING
        query = {"source": chosen.source, "owner": chosen.owners[0], "state": state}
        answer = self._call("GET", f"folders?{urlencode(query)}", patience=LONG_SECONDS)
        return self._read(lambda: texts(answer.get("folders")))

    def preview(self, chosen: Selection) -> Preview:
        body = {"selection": chosen.to_json()}
        answer = self._call("POST", "exports/preview", body, patience=LONG_SECONDS)
        return self._read(lambda: read_preview(answer))

    def exports(self) -> tuple[bool, list[Export]]:
        answer = self._call("GET", "exports")
        return self._read(lambda: read_exports(answer))

    def start_export(self, chosen: Selection, client: str) -> str:
        """Start an export for the browser at the address ``client``; return its ID."""
        body = {"selection": chosen.to_json(), "client": client}
        answer = self._call("POST", "exports", body, patience=LONG_SECONDS)
        return self._read(lambda: export_id(answer.get("id")))

    def cancel_export(self, id: str) -> None:
        self._call("POST", f"exports/{id}/cancel")

    def confirm_export(self, id: str, sha256: str) -> bool:
        answer = self._call("POST", f"exports/{id}/confirm", {"sha256": sha256})
        return self._read(lambda: flag(answer.get("confirmed")))

    def download(self, id: str, conditions: Mapping[str, str]) -> "Download":
        """Begin to read the file of an export. ``conditions`` may have Range and If-Range."""
        session = self._session()
        try:
            try:
                response = session.request(
                    "GET", f"{self.worker.url}/v1/exports/{id}/file",
                    headers=self._headers() | dict(conditions), **_OPTIONS,
                )  # fmt: skip
            except requests.exceptions.SSLError as error:
                raise Unusable(OTHER_CERTIFICATE) from error
            except (requests.RequestException, OSError) as error:
                raise Unusable(NOT_REACHED) from error
            if response.status_code not in (200, 206, 416):
                raise self._declined(response.status_code, self._content(response))
            found = response.headers
            self._check_identity(found.get("X-Opv-Archive"), found.get("X-Opv-Tenant"))
            return self._read(lambda: Download(session, response))
        except BaseException:
            session.close()
            raise

    @staticmethod
    def _read[T](function: Callable[[], T]) -> T:
        try:
            return function()
        except BadAnswer as error:
            log.warning("a worker sent an answer that is not valid: %s", error)
            raise Unusable(NOT_UNDERSTOOD) from error

    @staticmethod
    def _declined(status: int, answer: dict[str, Any]) -> Exception:
        """Describe an answer that is not a success."""
        # Without the right address and token, the answer does not say whose it is.
        if status in (401, 403, 429) and "archive_id" not in answer:
            return Unusable(NOT_ACCEPTED)
        reasons = answer.get("reasons")
        shown = [str(reason)[:500] for reason in reasons[:50]] if isinstance(reasons, list) else []
        return Declined(status, str(answer.get("error"))[:50], shown)

    def _session(self) -> requests.Session:
        session = requests.Session()
        session.trust_env = False  # no proxy and no .netrc
        session.mount("https://", _Pinned(self.worker.fingerprint))
        return session

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.worker.token}", "Accept-Encoding": "identity"}

    def _check_identity(self, archive: object, tenant: object) -> None:
        if (
            str(archive).lower() != self.worker.archive_id
            or str(tenant).lower() != self.worker.tenant_id.lower()
        ):
            raise Unusable(OTHER_WORKER)

    def _call(
        self, method: str, path: str, body: object = None, *, patience: float = READ_SECONDS
    ) -> dict[str, Any]:
        with self._session() as session:
            try:
                with session.request(
                    method,
                    f"{self.worker.url}/v1/{path}",
                    json=body,
                    headers=self._headers(),
                    **(_OPTIONS | {"timeout": (CONNECT_SECONDS, patience)}),
                ) as response:
                    answer = self._content(response)
            except requests.exceptions.SSLError as error:
                raise Unusable(OTHER_CERTIFICATE) from error
            except (requests.RequestException, OSError) as error:
                raise Unusable(NOT_REACHED) from error
        if response.status_code in (401, 403, 429) and "archive_id" not in answer:
            raise Unusable(NOT_ACCEPTED)
        self._check_identity(answer.get("archive_id"), answer.get("tenant_id"))
        if response.status_code == 200:
            return answer
        raise self._declined(response.status_code, answer)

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


class Download:
    """A file that is being read from a worker, with checked headers. It must be closed."""

    _FORMS = {
        "Content-Length": re.compile(r"\d{1,18}", re.ASCII),
        "Content-Range": re.compile(r"bytes (\d{1,18}-\d{1,18}|\*)/\d{1,18}", re.ASCII),
        "ETag": re.compile(r'"[0-9A-Za-z_-]{1,100}"', re.ASCII),
    }

    def __init__(self, session: requests.Session, response: requests.Response) -> None:
        self._session, self._response = session, response
        self.status = response.status_code
        self.headers = {}
        for name, form in self._FORMS.items():
            value = response.headers.get(name)
            if value is not None and not form.fullmatch(value):
                raise BadAnswer("a header of a file is not valid")
            if value is not None:
                self.headers[name] = value
        if response.headers.get("Content-Encoding", "identity") != "identity":
            raise BadAnswer("a file is encoded")
        if "Content-Length" not in self.headers or (self.status == 200) == (
            "Content-Range" in self.headers
        ):
            raise BadAnswer("the headers of a file do not belong together")

    def chunks(self) -> Iterator[bytes]:
        """Read the file. Raises ``Unusable`` if it ends too early or is too long."""
        left = int(self.headers["Content-Length"])
        try:
            while left:
                chunk = self._response.raw.read(min(FILE_CHUNK, left))
                if not chunk:
                    raise Unusable(NOT_REACHED)
                left -= len(chunk)
                yield chunk
        except (HTTPError, OSError) as error:
            raise Unusable(NOT_REACHED) from error

    def close(self) -> None:
        self._response.close()
        self._session.close()
