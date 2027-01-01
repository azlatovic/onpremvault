"""The one HTTP client for Microsoft Graph: read-only, with retries and paging."""

import copy
import logging
import random
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, BinaryIO, Protocol, Self
from urllib.parse import urlsplit

import requests
from requests.auth import AuthBase

from onpremvault.graph.auth import USER_AGENT, SignInUnavailable, TokenSource

GRAPH_URL = "https://graph.microsoft.com/v1.0"
LOCKED_STATUS = 423  # of a site or OneDrive that an administrator or Microsoft locked
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_ATTEMPTS = 8
MAX_BACKOFF = 120.0
TIMEOUT = (10.0, 120.0)  # connect, wait for the next bytes
CHUNK_SIZE = 1 << 20
FILE_CHUNK = 1 << 16  # at most this much is lost when a connection breaks

_EXPIRED = frozenset({401, 403, 404, 410, 416})  # answers of an old download address
_CONTENT_RANGE = re.compile(r"bytes (\d+)-\d+/(\d+|\*)")

log = logging.getLogger(__name__)

# urllib3 logs whole URLs, and the query strings of delta and download links hold tokens.
logging.getLogger("urllib3").setLevel(logging.ERROR)


class ClientStopped(Exception):
    """``stop`` was called."""


class GraphError(Exception):
    """A Graph request failed for good.

    ``status`` is 0 when there was no usable HTTP response. ``message`` is Graph's own text;
    it is not part of ``str(error)`` because it is not under our control.
    """

    def __init__(self, url: str, status: int, code: str, message: str = "") -> None:
        super().__init__(f"HTTP {status} {code}: {url}" if status else f"{code}: {url}")
        self.url = url
        self.status = status
        self.code = code
        self.message = message


class ResyncRequired(GraphError):
    """The delta link is no longer valid; start again with a full delta round."""


class DownloadTarget(Protocol):
    """Where a file goes. ``size`` is what it has so far."""

    size: int

    def write(self, chunk: bytes, /) -> object: ...

    def restart(self) -> None: ...


class _Interrupted(Exception):
    """A transfer ended early; the message is the type of the problem."""


class _Pause:
    """A time before which no thread may send a request."""

    def __init__(self) -> None:
        self._until = 0.0
        self._lock = threading.Lock()

    def extend(self, seconds: float) -> None:
        with self._lock:
            self._until = max(self._until, time.monotonic() + seconds)

    def wait(self, sleep: Callable[[float], object]) -> None:
        waited_for = 0.0
        while (until := self._until) > max(waited_for, time.monotonic()):
            sleep(until - time.monotonic())
            waited_for = until  # look again: another thread may have extended it


class GraphClient:
    """Reads from Microsoft Graph. Safe to share between threads.

    URLs are either paths (``/users``) or absolute links returned by Graph.
    """

    def __init__(
        self,
        tokens: TokenSource,
        *,
        base_url: str = GRAPH_URL,
        sleep: Callable[[float], object] | None = None,
    ) -> None:
        self._tokens = tokens
        self._base_url = base_url
        self._stopped = threading.Event()
        self._sleep = sleep or self._stopped.wait
        self._local = threading.local()
        self._pause: _Pause | None = None

    def with_shared_pause(self) -> Self:
        """Return a client whose threads all pause when one of them is told to slow down.

        SharePoint asks for this: its limits count for the whole app. Everything else, such as
        ``stop``, still works for both clients together.
        """
        other = copy.copy(self)
        other._pause = _Pause()
        return other

    def stop(self) -> None:
        """End all requests soon, also those that wait for the next attempt."""
        self._stopped.set()

    def _check_stopped(self) -> None:
        if self._stopped.is_set():
            raise ClientStopped

    def beta_url(self, path: str) -> str:
        """Return the URL of a path in the beta version of Graph, for optional information."""
        scheme, host = urlsplit(self._base_url)[:2]
        return f"{scheme}://{host}/beta{path}"

    def get_json(
        self,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Return the JSON object at ``url``."""

        def read(response: requests.Response) -> dict[str, Any]:
            try:
                data = response.json()
            except requests.JSONDecodeError:
                data = None
            if not isinstance(data, dict):
                raise GraphError(safe_url(url), response.status_code, "invalidJson")
            return data

        return self._get(url, read, params=params, headers=headers)

    def iter_items(
        self,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield the items of a collection, fetching further pages as needed."""
        next_url: str | None = url
        while next_url:
            page = self.get_json(next_url, params=params, headers=headers)
            params = None  # nextLink already contains them
            yield from page.get("value", [])
            next_url = page.get("@odata.nextLink")

    def delta(
        self,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> "DeltaRound":
        """Start a delta round from an initial delta URL or a saved delta link."""
        return DeltaRound(self, url, params, headers)

    def download(
        self, url: str, target: BinaryIO, *, headers: Mapping[str, str] | None = None
    ) -> int:
        """Stream the content at ``url`` into ``target`` and return its size in bytes.

        ``target`` must be seekable: an interrupted download starts again from the
        position ``target`` had at the beginning.
        """
        start = target.tell()

        def read(response: requests.Response) -> int:
            target.seek(start)
            target.truncate()
            for chunk in response.iter_content(CHUNK_SIZE):
                self._check_stopped()
                target.write(chunk)
            return target.tell() - start

        # "identity": store the bytes as they are, never transparently decompressed.
        return self._get(
            url, read, headers={"Accept-Encoding": "identity", **(headers or {})}, stream=True
        )

    def download_file(self, item_url: str, target: DownloadTarget, *, resume: bool = True) -> None:
        """Stream the content of a drive item into ``target``.

        If the connection breaks, the transfer continues where it stopped. The caller must check
        the content with a hash, because the file may have been edited in between; without a hash,
        ``resume=False`` starts again instead. Gives up after several attempts in a row that
        brought nothing.
        """
        content_url = f"{item_url}/content"
        shown_url = safe_url(self._resolve(content_url))
        address: str | None = None
        failures = 0

        def read(response: requests.Response) -> None:
            self._receive(response, target)

        while True:
            before = target.size
            identity = {"Accept-Encoding": "identity"}
            try:
                if address is None:
                    self._get(content_url, read, headers=identity, stream=True)
                else:
                    self._get(
                        address,
                        read,
                        headers={**identity, "Range": f"bytes={target.size}-"},
                        stream=True,
                        address_of=shown_url,
                    )
                return
            except _Interrupted as problem:
                reason = str(problem)
                if not resume:
                    target.restart()
            except GraphError as error:
                if address is None or error.status not in _EXPIRED:
                    raise
                reason = f"HTTP {error.status}"  # the address is valid only for a short time
                if error.status == 416:  # the file has become shorter
                    target.restart()
            failures = 0 if target.size > before else failures + 1
            if failures >= MAX_ATTEMPTS:
                log.warning("%s: %s; giving up", shown_url, reason)
                raise GraphError(shown_url, 0, reason)
            log.warning("%s: %s; continuing after %d bytes", shown_url, reason, target.size)
            if failures:
                self._sleep(_backoff(failures))
            # Ranges work only at the address itself, not at ".../content".
            address = None
            if target.size:
                address = self.get_json(item_url).get("@microsoft.graph.downloadUrl")

    def _receive(self, response: requests.Response, target: DownloadTarget) -> None:
        """Append what ``target`` does not have yet."""
        start, total = 0, None
        if response.status_code == 206:
            match = _CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
            start = int(match[1]) if match else -1
            total = int(match[2]) if match and match[2] != "*" else None
            if not 0 <= start <= target.size:
                target.restart()
                raise _Interrupted("unexpected range")
        skip = target.size - start  # the server may ignore the range and send everything
        try:
            for chunk in response.iter_content(FILE_CHUNK):
                self._check_stopped()
                new = chunk[skip:]
                skip -= len(chunk) - len(new)
                if new:
                    target.write(new)
        except requests.RequestException as problem:
            raise _Interrupted(type(problem).__name__) from None
        if skip:  # the file has become shorter
            target.restart()
            raise _Interrupted("the file has changed")
        if total is not None and target.size < total:
            raise _Interrupted("incomplete answer")

    def _get[T](
        self,
        url: str,
        read: Callable[[requests.Response], T],
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        stream: bool = False,
        address_of: str | None = None,
    ) -> T:
        """GET ``url`` and pass the response to ``read``, retrying temporary failures.

        With ``address_of``, ``url`` is the download address of that item, on another host. It
        works like a password: it is never shown, and the token is not sent there.
        """
        full_url = url if address_of else self._resolve(url)
        shown_url = address_of or safe_url(full_url)
        if urlsplit(full_url).scheme != urlsplit(self._base_url).scheme:
            raise GraphError(shown_url, 0, "Refused insecure download address")
        token_renewed = False
        attempt = 1
        while True:
            if self._pause:
                self._pause.wait(self._sleep)
            self._check_stopped()
            retry_after: float | None = None
            ids = ""
            try:
                with self._session().get(
                    full_url,
                    params=params,
                    headers=headers,
                    auth=None if address_of else _BearerAuth(self._tokens.get_token()),
                    stream=stream,
                    timeout=TIMEOUT,
                ) as response:
                    if response.ok:
                        return read(response)
                    error = _graph_error(shown_url, response)
                    retry_after = _retry_after(response)
                    if self._pause and error.status in (429, 503) and retry_after:
                        self._pause.extend(retry_after)
                    ids = _request_ids(response)
                if error.status == 401 and not token_renewed and not address_of:
                    log.warning("%s%s; renewing the token", error, ids)
                    token_renewed = True
                    self._tokens.discard_token()
                    continue
                if error.status not in RETRY_STATUSES:
                    log.warning("%s%s", error, ids)
                    raise error
            except SignInUnavailable:
                if attempt >= MAX_ATTEMPTS:
                    raise
                error = GraphError(shown_url, 0, "SignInUnavailable")
            except requests.RequestException as problem:
                # Only the type: the text of these exceptions contains the whole URL.
                error = GraphError(shown_url, 0, type(problem).__name__)
            if attempt >= MAX_ATTEMPTS:
                log.warning("%s%s; attempt %d of %d, giving up", error, ids, attempt, MAX_ATTEMPTS)
                raise error
            wait = _backoff(attempt) if retry_after is None else retry_after
            log.warning(
                "%s%s; attempt %d of %d, waiting %.0f s", error, ids, attempt, MAX_ATTEMPTS, wait
            )
            self._sleep(wait)
            attempt += 1

    def _resolve(self, url: str) -> str:
        """Make ``url`` absolute, refusing links that would send the token elsewhere."""
        if url.startswith("/"):
            return self._base_url + url
        if urlsplit(url)[:2] != urlsplit(self._base_url)[:2]:
            raise GraphError(safe_url(url), 0, "Refused link to a host other than Graph")
        return url

    def _session(self) -> requests.Session:
        """Return this thread's session; ``requests`` sessions are not thread-safe."""
        session: requests.Session | None = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers["User-Agent"] = USER_AGENT
            self._local.session = session
        return session


class DeltaRound:
    """The items of one delta round; iterate over it once.

    ``delta_link`` becomes available after the last item. Save it only when everything in
    the round has been stored successfully.
    """

    def __init__(
        self,
        client: GraphClient,
        url: str,
        params: Mapping[str, str] | None,
        headers: Mapping[str, str] | None,
    ) -> None:
        self._client = client
        self._url = url
        self._params = params
        self._headers = headers
        self._delta_link: str | None = None

    @property
    def delta_link(self) -> str:
        """Where the next round starts."""
        if self._delta_link is None:
            raise RuntimeError("the delta round has not been read to the end")
        return self._delta_link

    def __iter__(self) -> Iterator[dict[str, Any]]:
        url, params = self._url, self._params
        while True:
            try:
                page = self._client.get_json(url, params=params, headers=self._headers)
            except GraphError as error:
                if _needs_resync(error):
                    raise ResyncRequired(
                        error.url, error.status, error.code, error.message
                    ) from None
                raise
            yield from page.get("value", [])
            params = None  # nextLink already contains them
            next_url = page.get("@odata.nextLink")
            if next_url is None:
                break
            url = next_url
        link = page.get("@odata.deltaLink")
        if not link:
            raise GraphError(safe_url(url), 200, "missingDeltaLink")
        self._delta_link = link


class _BearerAuth(AuthBase):
    """Sets the Authorization header; ``requests`` drops it on redirects to other hosts."""

    def __init__(self, token: str) -> None:
        self._token = token

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        request.headers["Authorization"] = f"Bearer {self._token}"
        return request


def safe_url(url: str) -> str:
    """Return ``url`` without its query string, which may contain tokens."""
    return url.partition("?")[0].partition("#")[0]


def _graph_error(url: str, response: requests.Response) -> GraphError:
    """Build the error for a failed response."""
    try:
        details = response.json()["error"]
        code, message = str(details["code"]), str(details.get("message", ""))
    except (requests.JSONDecodeError, KeyError, TypeError, AttributeError):
        code, message = "unknownError", ""
    return GraphError(url, response.status_code, code, message)


def _request_ids(response: requests.Response) -> str:
    """Return Microsoft's IDs for support cases, to log after the error."""
    request_id = response.headers.get("request-id", "-")
    client_request_id = response.headers.get("client-request-id", "-")
    return f" (request-id {request_id}, client-request-id {client_request_id})"


def _needs_resync(error: GraphError) -> bool:
    code = error.code.lower()
    return error.status == 410 or (
        error.status == 400 and (code == "syncstatenotfound" or code.startswith("resync"))
    )


def _retry_after(response: requests.Response) -> float | None:
    """Return the ``Retry-After`` delay in seconds; the header is a number or a date."""
    value = response.headers.get("Retry-After", "").strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _backoff(attempt: int) -> float:
    """Return an exponentially growing delay, randomised so that threads spread out."""
    return min(2.0**attempt, MAX_BACKOFF) * random.uniform(0.5, 1.0)
