"""Fixtures shared by all unit tests."""

import logging
import socket
from collections.abc import Iterator
from typing import Any

import pytest
from fake_graph import FakeGraph


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any test that tries to connect to something other than this machine."""
    real_connect = socket.socket.connect

    def connect(self: socket.socket, address: Any) -> None:  # noqa: ANN401
        if self.family != socket.AF_UNIX and address[0] not in ("127.0.0.1", "::1"):
            raise AssertionError(f"unit test tried to connect to {address[0]}")
        real_connect(self, address)

    def getaddrinfo(host: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"unit test tried to resolve {host}")
        return real_getaddrinfo(host, *args, **kwargs)

    real_getaddrinfo = socket.getaddrinfo
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture(autouse=True)
def any_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the commands use a temporary folder, wherever it is and however full its disk is."""
    monkeypatch.setenv("OPV_ALLOW_UNMOUNTED", "1")
    monkeypatch.setenv("OPV_FREE_WARN", "0")
    monkeypatch.setenv("OPV_FREE_MIN", "0")


@pytest.fixture(autouse=True)
def own_history(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Keep the tests away from the real history, settings and secrets."""
    monkeypatch.setenv("OPV_STATE_DIR", str(tmp_path_factory.mktemp("state")))
    monkeypatch.setenv("OPV_CONFIG_DIR", str(tmp_path_factory.mktemp("config")))
    monkeypatch.setenv("OPV_SECRETS_DIR", "")
    monkeypatch.setenv("OPV_ENV_FILE", "/nonexistent/opv.env")


@pytest.fixture(autouse=True)
def log_level() -> Iterator[None]:
    """Undo what the commands set."""
    logger = logging.getLogger("onpremvault")
    level = logger.level
    yield
    logger.setLevel(level)


@pytest.fixture
def fake_graph() -> Iterator[FakeGraph]:
    """A running fake Graph server."""
    with FakeGraph() as server:
        yield server
