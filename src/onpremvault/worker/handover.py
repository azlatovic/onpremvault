"""Sending the file of an export, whole or in parts, and noticing what has been sent."""

import re
from collections.abc import AsyncIterator, Callable, Mapping
from typing import BinaryIO

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

CHUNK = 256 << 10

_RANGE = re.compile(r"bytes=(\d{0,18})-(\d{0,18})")


class WrongRange(ValueError):
    """Nothing of the file is in the range."""


def find_range(text: str, size: int) -> tuple[int, int] | None:
    """Return start and end (not included) of a ``Range``; None if the whole file is meant.

    Several ranges at once are not supported, and a server may then send everything.
    """
    match = _RANGE.fullmatch(text.strip())
    if not match or match.group(1, 2) == ("", ""):
        return None
    first, last = match.groups()
    if not first:  # the last so many bytes
        start, end = max(0, size - int(last)), size
    else:
        start, end = int(first), min(size, int(last) + 1) if last else size
        if last and int(last) < start:
            return None
    if start >= end:
        raise WrongRange
    return start, end


def send_file(
    request: Request,
    file: BinaryIO,
    name: str,
    headers: Mapping[str, str],
    sent: Callable[[int, int], None],
) -> Response:
    """Answer with the file. ``sent`` gets the bytes that were handed over, also in parts."""
    size = file.seek(0, 2)
    # Not the hash of the file: whoever confirms an export must take that from the saved one.
    tag = f'"{name}-{size}"'
    common = dict(headers) | {"ETag": tag, "Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    text = request.headers.get("range", "")
    if request.headers.get("if-range", tag) != tag:
        text = ""
    try:
        found = find_range(text, size)
    except WrongRange:
        file.close()
        return Response(status_code=416, headers=common | {"Content-Range": f"bytes */{size}"})
    start, end = found or (0, size)
    if found:
        common["Content-Range"] = f"bytes {start}-{end - 1}/{size}"

    common["Content-Length"] = str(end - start)
    if request.method == "HEAD":  # its body would be thrown away, but counted as handed over
        file.close()
        return Response(
            status_code=206 if found else 200, headers=common, media_type="application/zip"
        )
    return _FileResponse(file, start, end, 206 if found else 200, common, sent)


class _FileResponse(StreamingResponse):
    """Reads in pieces, closes the file in any case, and reports what was passed on."""

    def __init__(
        self,
        file: BinaryIO,
        start: int,
        end: int,
        status: int,
        headers: Mapping[str, str],
        sent: Callable[[int, int], None],
    ) -> None:
        super().__init__(self._read(), status, headers, "application/zip")
        self._file, self._start, self._end, self._sent = file, start, end, sent
        self._position = start

    async def _read(self) -> AsyncIterator[bytes]:
        await run_in_threadpool(self._file.seek, self._start)
        while self._position < self._end:
            length = min(CHUNK, self._end - self._position)
            chunk = await run_in_threadpool(self._file.read, length)
            if not chunk:
                raise OSError("the file of an export has become shorter")
            yield chunk
            self._position += len(chunk)  # only reached once the chunk was passed on

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Not in the loop: if the other side goes away, that is ended in the middle.
            self._file.close()
            if self._position > self._start:
                self._sent(self._start, self._position)
