"""Graph client behaviour against the fake Graph server."""

import io
import logging
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
from fake_graph import FakeGraph, Reply, graph_error

from onpremvault.graph.auth import USER_AGENT, AuthError, SignInUnavailable
from onpremvault.graph.client import MAX_ATTEMPTS, GraphClient, GraphError, ResyncRequired


class FakeTokens:
    """Hands out secret-token-1, then -2 after a discard, and so on."""

    def __init__(self) -> None:
        self.number = 1
        self.failures: list[AuthError] = []

    def get_token(self) -> str:
        if self.failures:
            raise self.failures.pop(0)
        return f"secret-token-{self.number}"

    def discard_token(self) -> None:
        self.number += 1


@pytest.fixture
def tokens() -> FakeTokens:
    return FakeTokens()


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def client(fake_graph: FakeGraph, tokens: FakeTokens, sleeps: list[float]) -> GraphClient:
    return GraphClient(tokens, base_url=f"{fake_graph.url}/v1.0", sleep=sleeps.append)


# --- requests and paging


def test_request_headers(fake_graph: FakeGraph, client: GraphClient) -> None:
    fake_graph.on("/v1.0/me", Reply(json={"id": "1"}))

    assert client.get_json("/me", headers={"Prefer": "x"}) == {"id": "1"}

    headers = fake_graph.received[0].headers
    assert headers["user-agent"] == USER_AGENT
    assert headers["authorization"] == "Bearer secret-token-1"
    assert headers["prefer"] == "x"


def test_paging(fake_graph: FakeGraph, client: GraphClient) -> None:
    next_link = f"{fake_graph.url}/v1.0/users?$skiptoken=abc"
    fake_graph.on(
        "/v1.0/users", Reply(json={"value": [{"id": 1}, {"id": 2}], "@odata.nextLink": next_link})
    )
    fake_graph.on("/v1.0/users?$skiptoken=abc", Reply(json={"value": [{"id": 3}]}))

    items = client.iter_items("/users", params={"$select": "id"}, headers={"Prefer": "x"})

    assert [item["id"] for item in items] == [1, 2, 3]
    assert [request.query for request in fake_graph.received] == [
        {"$select": ["id"]},
        {"$skiptoken": ["abc"]},
    ]
    assert all(request.headers["prefer"] == "x" for request in fake_graph.received)


def test_next_link_to_another_host_is_refused(fake_graph: FakeGraph, client: GraphClient) -> None:
    with FakeGraph() as other:
        fake_graph.on(
            "/v1.0/users", Reply(json={"value": [], "@odata.nextLink": f"{other.url}/x?t=1"})
        )

        with pytest.raises(GraphError, match="Refused link"):
            list(client.iter_items("/users"))

        assert other.received == []


def test_invalid_json(fake_graph: FakeGraph, client: GraphClient) -> None:
    fake_graph.on("/v1.0/me", Reply(body=b"<html>"))

    with pytest.raises(GraphError, match="invalidJson"):
        client.get_json("/me")


# --- throttling, retries and errors


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_temporary_errors_are_retried(
    fake_graph: FakeGraph, client: GraphClient, sleeps: list[float], status: int
) -> None:
    fake_graph.on(
        "/v1.0/me", graph_error(status, "busy", Retry_After="17"), Reply(json={"id": "1"})
    )

    assert client.get_json("/me") == {"id": "1"}
    assert sleeps == [17.0]


def test_each_failed_attempt_is_logged_once(
    fake_graph: FakeGraph, client: GraphClient, caplog: pytest.LogCaptureFixture
) -> None:
    busy = graph_error(503, "busy", request_id="r-1", client_request_id="c-1")
    fake_graph.on("/v1.0/me", *[busy] * MAX_ATTEMPTS)

    with pytest.raises(GraphError):
        client.get_json("/me")

    lines = [record.getMessage() for record in caplog.records]
    assert len(lines) == MAX_ATTEMPTS
    assert all("request-id r-1, client-request-id c-1" in line for line in lines)
    assert all(f"attempt {n} of {MAX_ATTEMPTS}" in line for n, line in enumerate(lines, start=1))


def test_retry_after_date(fake_graph: FakeGraph, client: GraphClient, sleeps: list[float]) -> None:
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=60), usegmt=True)
    fake_graph.on("/v1.0/me", graph_error(429, "busy", Retry_After=when), Reply(json={}))

    client.get_json("/me")

    assert 50 < sleeps[0] <= 60


@pytest.mark.parametrize("headers", [{}, {"Retry_After": "soon"}])
def test_backoff_grows_and_attempts_are_limited(
    fake_graph: FakeGraph, client: GraphClient, sleeps: list[float], headers: dict[str, str]
) -> None:
    fake_graph.on("/v1.0/me", *[graph_error(503, "busy", **headers)] * (MAX_ATTEMPTS + 1))

    with pytest.raises(GraphError) as exc_info:
        client.get_json("/me")

    assert exc_info.value.status == 503
    assert len(fake_graph.received) == MAX_ATTEMPTS
    assert len(sleeps) == MAX_ATTEMPTS - 1
    assert all(
        min(2**n, 120) / 2 <= wait <= min(2**n, 120) for n, wait in enumerate(sleeps, start=1)
    )


def test_not_found_is_not_retried(
    fake_graph: FakeGraph, client: GraphClient, sleeps: list[float]
) -> None:
    fake_graph.on("/v1.0/users/x", graph_error(404, "Request_ResourceNotFound"))

    with pytest.raises(GraphError) as exc_info:
        client.get_json("/users/x")

    assert (exc_info.value.status, exc_info.value.code) == (404, "Request_ResourceNotFound")
    assert sleeps == []


def test_expired_token_is_renewed_once(fake_graph: FakeGraph, client: GraphClient) -> None:
    expired = graph_error(401, "InvalidAuthenticationToken")
    fake_graph.on("/v1.0/me", expired, Reply(json={"id": "1"}))
    fake_graph.on("/v1.0/other", expired, expired, expired)

    assert client.get_json("/me") == {"id": "1"}
    assert fake_graph.received[1].headers["authorization"] == "Bearer secret-token-2"

    with pytest.raises(GraphError, match="401"):
        client.get_json("/other")
    assert len(fake_graph.received) == 4


def test_connection_errors_are_retried(tokens: FakeTokens, sleeps: list[float]) -> None:
    with FakeGraph() as stopped:
        url = stopped.url
    client = GraphClient(tokens, base_url=url, sleep=sleeps.append)

    with pytest.raises(GraphError, match="ConnectionError") as exc_info:
        client.get_json("/me?token=secret-query")

    assert exc_info.value.status == 0
    assert "secret-query" not in str(exc_info.value)
    assert len(sleeps) == MAX_ATTEMPTS - 1


def test_sign_in_outage_is_retried(
    fake_graph: FakeGraph, client: GraphClient, tokens: FakeTokens, sleeps: list[float]
) -> None:
    tokens.failures = [SignInUnavailable("down")]
    fake_graph.on("/v1.0/me", Reply(json={"id": "1"}))

    assert client.get_json("/me") == {"id": "1"}
    assert len(sleeps) == 1


def test_refused_sign_in_is_not_retried(
    client: GraphClient, tokens: FakeTokens, sleeps: list[float]
) -> None:
    tokens.failures = [AuthError("refused")]

    with pytest.raises(AuthError, match="refused"):
        client.get_json("/me")
    assert sleeps == []


# --- delta


def test_delta_round(fake_graph: FakeGraph, client: GraphClient) -> None:
    base = f"{fake_graph.url}/v1.0/delta"
    fake_graph.on(
        "/v1.0/delta", Reply(json={"value": [{"id": 1}], "@odata.nextLink": f"{base}?s=1"})
    )
    fake_graph.on(
        "/v1.0/delta?s=1", Reply(json={"value": [{"id": 2}], "@odata.deltaLink": f"{base}?d=1"})
    )
    fake_graph.on("/v1.0/delta?d=1", Reply(json={"value": [], "@odata.deltaLink": f"{base}?d=2"}))

    first = client.delta("/delta")
    items = iter(first)
    next(items)
    with pytest.raises(RuntimeError):
        _ = first.delta_link
    assert [item["id"] for item in items] == [2]

    second = client.delta(first.delta_link)
    assert list(second) == []
    assert second.delta_link == f"{base}?d=2"


def test_failed_delta_round_has_no_delta_link(fake_graph: FakeGraph, client: GraphClient) -> None:
    next_link = f"{fake_graph.url}/v1.0/delta?s=1"
    fake_graph.on("/v1.0/delta", Reply(json={"value": [{"id": 1}], "@odata.nextLink": next_link}))
    fake_graph.on("/v1.0/delta?s=1", graph_error(403, "accessDenied"))
    delta = client.delta("/delta")

    with pytest.raises(GraphError, match="accessDenied"):
        list(delta)
    with pytest.raises(RuntimeError):
        _ = delta.delta_link


@pytest.mark.parametrize(
    ("status", "code"),
    [(410, "resyncRequired"), (410, "gone"), (400, "SyncStateNotFound"), (400, "resyncRequired")],
)
def test_expired_delta_link_requires_resync(
    fake_graph: FakeGraph, client: GraphClient, status: int, code: str
) -> None:
    fake_graph.on("/v1.0/delta", graph_error(status, code))

    with pytest.raises(ResyncRequired):
        list(client.delta(f"{fake_graph.url}/v1.0/delta?d=old"))


def test_other_bad_request_is_not_a_resync(fake_graph: FakeGraph, client: GraphClient) -> None:
    fake_graph.on("/v1.0/delta", graph_error(400, "BadRequest"))

    with pytest.raises(GraphError) as exc_info:
        list(client.delta("/delta"))
    assert not isinstance(exc_info.value, ResyncRequired)


# --- downloads


def test_download_follows_redirect_without_token(
    fake_graph: FakeGraph, client: GraphClient
) -> None:
    with FakeGraph() as storage:
        location = {"Location": f"{storage.url}/file?tempauth=secret-download"}
        fake_graph.on("/v1.0/content", Reply(302, headers=location))
        storage.on("/file", Reply(body=b"data"))
        target = io.BytesIO()

        assert client.download("/content", target) == 4

        assert target.getvalue() == b"data"
        assert "authorization" not in storage.received[0].headers
        assert storage.received[0].headers["user-agent"] == USER_AGENT


def test_interrupted_download_starts_again(
    fake_graph: FakeGraph, client: GraphClient, sleeps: list[float]
) -> None:
    fake_graph.on("/v1.0/content", Reply(body=b"old long content", cut_after=8), Reply(body=b"new"))
    target = io.BytesIO()
    target.write(b"prefix ")

    assert client.download("/content", target) == 3
    assert target.getvalue() == b"prefix new"
    assert len(sleeps) == 1


def test_download_is_not_decompressed(fake_graph: FakeGraph, client: GraphClient) -> None:
    fake_graph.on("/v1.0/content", Reply(body=b"data"))

    client.download("/content", io.BytesIO())

    assert fake_graph.received[0].headers["accept-encoding"] == "identity"


# --- logging


def test_request_ids_are_logged(
    fake_graph: FakeGraph, client: GraphClient, caplog: pytest.LogCaptureFixture
) -> None:
    fake_graph.on(
        "/v1.0/me", graph_error(403, "accessDenied", request_id="r-1", client_request_id="c-1")
    )

    with pytest.raises(GraphError):
        client.get_json("/me")

    assert "HTTP 403 accessDenied" in caplog.text
    assert "request-id r-1, client-request-id c-1" in caplog.text


def test_logs_and_errors_contain_no_secrets(
    fake_graph: FakeGraph, client: GraphClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with FakeGraph() as storage:
        location = {"Location": f"{storage.url}/file?tempauth=secret-download"}
        fake_graph.on(
            "/v1.0/content", *[Reply(302, headers=location)] * 3, graph_error(401, "expired")
        )
        storage.on("/file", graph_error(503, "busy"), Reply(body=b"data", cut_after=1))
        storage.on("/file", graph_error(403, "accessDenied"))

        with pytest.raises(GraphError) as exc_info:
            client.download("/content?$deltatoken=secret-delta", io.BytesIO())

    assert len(caplog.records) >= 3
    assert "secret" not in caplog.text
    assert "secret" not in str(exc_info.value)
