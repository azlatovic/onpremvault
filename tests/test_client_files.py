"""Downloading files that may be large: continuing, expired addresses, shared pauses."""

import logging
import threading
import time
from collections.abc import Iterator

import pytest
from backup_tools import Tokens
from fake_graph import FakeGraph, Received, Reply, graph_error

from onpremvault.graph import client as client_module
from onpremvault.graph.client import MAX_ATTEMPTS, ClientStopped, GraphClient, GraphError

CONTENT = bytes(range(251)) * 40 + b"end"
ITEM = "/drives/d/items/i"


class Target:
    def __init__(self) -> None:
        self.data = b""
        self.restarts = 0

    @property
    def size(self) -> int:
        return len(self.data)

    def write(self, chunk: bytes) -> None:
        self.data += chunk

    def restart(self) -> None:
        self.data = b""
        self.restarts += 1


class FileServer:
    """Graph and a download host. ``cuts`` are the bytes sent before each connection breaks."""

    def __init__(self, graph: FakeGraph, host: FakeGraph) -> None:
        self.graph, self.host = graph, host
        self.content = CONTENT
        self.cuts: list[int | None] = []
        self.ranges = True
        self.answers: list[Reply] = []  # sent first by the download host
        self.addresses = 0
        host._default = self._download
        graph._default = self._answer

    def _answer(self, request: Received) -> Reply:
        self.addresses += 1
        address = f"{self.host.url}/file?tempauth=secret-{self.addresses}"
        if request.path.endswith("/content"):
            return Reply(302, headers={"Location": address})
        return Reply(json={"id": "i", "@microsoft.graph.downloadUrl": address})

    def _download(self, request: Received) -> Reply:
        if self.answers:
            return self.answers.pop(0)
        cut = self.cuts.pop(0) if self.cuts else None
        wanted = request.headers.get("range")
        if not wanted or not self.ranges:
            return Reply(body=self.content, cut_after=cut)
        start = int(wanted.removeprefix("bytes=").removesuffix("-"))
        if start >= len(self.content):
            return Reply(416)
        end = len(self.content)
        headers = {"Content-Range": f"bytes {start}-{end - 1}/{end}"}
        return Reply(206, body=self.content[start:], headers=headers, cut_after=cut)

    def asked_ranges(self) -> list[str | None]:
        return [request.headers.get("range") for request in self.host.received]


@pytest.fixture(autouse=True)
def exact_positions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "FILE_CHUNK", 1)


@pytest.fixture
def server(fake_graph: FakeGraph) -> Iterator[FileServer]:
    with FakeGraph() as host:
        yield FileServer(fake_graph, host)


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def client(server: FileServer, sleeps: list[float]) -> GraphClient:
    return GraphClient(Tokens(), base_url=server.graph.url, sleep=sleeps.append)


def download(client: GraphClient, **options: bool) -> Target:
    target = Target()
    client.download_file(ITEM, target, **options)
    return target


def test_whole_file(server: FileServer, client: GraphClient) -> None:
    assert download(client).data == CONTENT
    assert len(server.graph.received) == 1


def test_empty_file(server: FileServer, client: GraphClient) -> None:
    server.content = b""
    assert download(client).data == b""


def test_continues_after_several_interruptions(
    server: FileServer, client: GraphClient, sleeps: list[float]
) -> None:
    server.cuts = [1000, 500, 1]
    target = download(client)

    assert target.data == CONTENT
    assert target.restarts == 0
    assert server.asked_ranges() == [None, "bytes=1000-", "bytes=1500-", "bytes=1501-"]
    assert sleeps == []  # there was progress every time


def test_server_ignores_the_range(server: FileServer, client: GraphClient) -> None:
    server.cuts, server.ranges = [1000, 1200], False
    assert download(client).data == CONTENT


def test_expired_address_is_replaced(server: FileServer, client: GraphClient) -> None:
    server.answers = [Reply(body=CONTENT, cut_after=1000), Reply(401), Reply(403), Reply(404)]
    assert download(client).data == CONTENT
    assert server.addresses == 5


def test_only_attempts_without_progress_count(server: FileServer, client: GraphClient) -> None:
    server.cuts = [100] * (3 * MAX_ATTEMPTS)
    assert download(client).data == CONTENT


@pytest.mark.parametrize("resume", [True, False])
def test_gives_up_without_progress(
    server: FileServer, client: GraphClient, sleeps: list[float], resume: bool
) -> None:
    server.cuts = [0 if resume else 100] * 100
    with pytest.raises(GraphError) as exc_info:
        download(client, resume=resume)
    assert exc_info.value.status == 0
    assert len(server.host.received) == MAX_ATTEMPTS
    assert len(sleeps) == MAX_ATTEMPTS - 1


def test_without_resume_it_starts_again(server: FileServer, client: GraphClient) -> None:
    server.cuts = [1000]
    target = download(client, resume=False)
    assert (target.data, target.restarts) == (CONTENT, 1)
    assert server.asked_ranges() == [None, None]


@pytest.mark.parametrize("ranges", [True, False])
@pytest.mark.parametrize("size", [1000, 999, 10, 0])
def test_file_became_shorter(
    server: FileServer, client: GraphClient, ranges: bool, size: int
) -> None:
    server.ranges = ranges
    server.answers = [Reply(body=CONTENT, cut_after=1000)]
    server.content = CONTENT[1:][:size]
    data = download(client).data
    # Without ranges nobody can tell if the length is the same; that is what the hash is for.
    assert data == (server.content if size < 1000 or ranges else CONTENT[:1000])


def test_wrong_ranges_are_not_used(server: FileServer, client: GraphClient) -> None:
    server.answers = [
        Reply(body=CONTENT, cut_after=1000),
        Reply(206, body=b"xx", headers={"Content-Range": "bytes 1001-1002/10043"}),
        Reply(body=CONTENT, cut_after=1000),
        Reply(206, body=CONTENT),
        Reply(body=CONTENT, cut_after=1000),
        Reply(206, body=CONTENT[900:1100], headers={"Content-Range": "bytes 900-1099/10043"}),
    ]
    assert download(client).data == CONTENT


def test_errors_of_graph_are_not_hidden(server: FileServer, client: GraphClient) -> None:
    server.graph.on(f"{ITEM}/content", graph_error(404, "itemNotFound"))
    with pytest.raises(GraphError) as exc_info:
        download(client)
    assert exc_info.value.status == 404


def test_neither_token_nor_address_leaks(
    server: FileServer, client: GraphClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    busy = Reply(503, headers={"Retry-After": "1"})
    server.answers = [Reply(body=CONTENT, cut_after=1000), busy, Reply(403), Reply(400)]
    with pytest.raises(GraphError) as exc_info:
        download(client)

    assert all("authorization" not in request.headers for request in server.host.received)
    assert len(caplog.records) >= 3
    for text in (caplog.text, str(exc_info.value), exc_info.value.url):
        assert "secret" not in text
        assert server.host.url not in text


def test_insecure_address_is_refused(server: FileServer) -> None:
    client = GraphClient(Tokens(), base_url="https://127.0.0.1:1")
    with pytest.raises(GraphError, match="insecure"):
        client._get(server.host.url, lambda response: None, address_of="x")
    assert server.host.received == []


# --- the shared pause


def test_retry_after_pauses_all_threads_of_a_shared_client(fake_graph: FakeGraph) -> None:
    plain = GraphClient(Tokens(), base_url=fake_graph.url)
    shared = plain.with_shared_pause()
    fake_graph.on("/busy", graph_error(429, "busy", Retry_After="1"), Reply(json={}))
    fake_graph.on("/other", Reply(json={}), Reply(json={}))
    thread = threading.Thread(target=shared.get_json, args=("/busy",))
    start = time.monotonic()
    thread.start()
    while not fake_graph.received:
        time.sleep(0.01)
    time.sleep(0.1)

    plain.get_json("/other")
    assert time.monotonic() - start < 0.9
    shared.get_json("/other")
    assert time.monotonic() - start >= 1.0
    thread.join()


def test_stop_ends_the_pause_of_both(fake_graph: FakeGraph) -> None:
    plain = GraphClient(Tokens(), base_url=fake_graph.url)
    shared = plain.with_shared_pause()
    fake_graph.on("/busy", graph_error(503, "busy", Retry_After="3600"))
    threading.Timer(0.2, plain.stop).start()
    with pytest.raises(ClientStopped):
        shared.get_json("/busy")
    with pytest.raises(ClientStopped):
        shared.get_json("/other")
