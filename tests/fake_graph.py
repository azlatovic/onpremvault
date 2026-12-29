"""A small scripted Graph server on 127.0.0.1 for unit tests."""

import json
import threading
from collections import defaultdict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any, Self
from urllib.parse import parse_qs, urlsplit


@dataclass(frozen=True)
class Reply:
    """One scripted answer. ``cut_after`` drops the connection after that many bytes.

    ``chunks`` produces a large body piece by piece; it needs a ``length``.
    """

    status: int = 200
    json: Any = None
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    cut_after: int | None = None
    chunks: Callable[[], Iterable[bytes]] | None = None
    length: int = 0

    def content(self) -> bytes:
        return self.body if self.json is None else json.dumps(self.json).encode()


def graph_error(status: int, code: str, **headers: str) -> Reply:
    """An error in Graph's format; header names are given with ``_`` for ``-``."""
    return Reply(
        status,
        json={"error": {"code": code, "message": f"message for {code}"}},
        headers={name.replace("_", "-"): value for name, value in headers.items()},
    )


@dataclass(frozen=True)
class Received:
    """A request as the server saw it."""

    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]


class FakeGraph:
    """Answers each path with its scripted replies, in order.

    A path may include a query string to tell pages of one collection apart. Anything not
    scripted, or asked for more often than scripted, gets a 404 ``notScripted``.
    """

    def __init__(self, answer: Callable[[Received], Reply] | None = None) -> None:
        """``answer`` replies to every request that has no scripted reply left."""
        self._default = answer or (lambda request: graph_error(404, "notScripted"))
        self.received: list[Received] = []
        self._replies: dict[str, deque[Reply]] = defaultdict(deque)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                fake._answer(self)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: ANN401
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def on(self, path: str, *replies: Reply) -> None:
        """Add replies for ``path`` (with or without a query string)."""
        self._replies[path].extend(replies)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def _answer(self, handler: BaseHTTPRequestHandler) -> None:
        parts = urlsplit(handler.path)
        headers = {name.lower(): value for name, value in handler.headers.items()}
        received = Received(parts.path, parse_qs(parts.query), headers)
        self.received.append(received)
        queue = self._replies.get(handler.path) or self._replies.get(parts.path)
        reply = queue.popleft() if queue else self._default(received)
        content = reply.content()
        handler.send_response(reply.status)
        for name, value in reply.headers.items():
            handler.send_header(name, value)
        handler.send_header("Content-Length", str(reply.length or len(content)))
        handler.end_headers()
        if reply.chunks:
            handler.wfile.writelines(reply.chunks())
        else:
            handler.wfile.write(content[: reply.cut_after])
