"""The status page for other computers: HTTPS, allowed networks, host names."""

import asyncio
import logging
import os
import re
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from ipaddress import ip_network
from pathlib import Path
from typing import Any

import pytest
import requests
from fake_smtp import FakeSmtp
from web_tools import PASSWORD, browser, cheap_hashes, log_in, token
from worker_tools import paired_worker

from onpremvault.cli import main
from onpremvault.config import ConfigError, load_web_config
from onpremvault.local import config_folder, secrets_folder
from onpremvault.web.access import Access, client_group
from onpremvault.web.app import create_app
from onpremvault.web.login import Password

NETWORKS = (ip_network("192.0.2.0/24"), ip_network("2001:db8::/32"))
SERVER = "192.0.2.10"


# --- the rules


@pytest.mark.parametrize(
    ("client", "allowed"),
    [
        ("192.0.2.1", True),
        ("::ffff:192.0.2.1", True),
        ("2001:db8::5", True),
        ("127.0.0.1", True),
        ("::1", True),
        ("192.0.3.1", False),
        ("::ffff:198.51.100.1", False),
        ("2001:db9::1", False),
        ("fe80::1%eth0", False),
        ("", False),
        ("testclient", False),
    ],
)
def test_networks(client: str, allowed: bool) -> None:
    assert Access(NETWORKS).is_allowed(client) is allowed


@pytest.mark.parametrize(
    ("header", "known"),
    [
        ("backup:8443", True),
        ("BACKUP", True),
        ("backup.example.com:8443", True),
        ("localhost:18443", True),
        ("[::1]:8443", True),
        (f"{SERVER}:8443", True),
        (SERVER, True),
        ("192.0.2.11:8443", False),  # an address, but not ours
        ("evil.example:8443", False),
        ("backup.evil.example", False),
        (f"{SERVER}.evil.example", False),
        ("x@backup", False),
        ("backup:x", False),
        ("backup:8443:1", False),
        ("", False),
    ],
)
def test_host_names(header: str, known: bool) -> None:
    access = Access(NETWORKS, ("Backup", "backup.example.com"))
    assert access.is_known_host(header, SERVER) is known
    assert access.is_known_host(header, f"::ffff:{SERVER}") is known


def test_ipv6_host() -> None:
    assert Access().is_known_host("[2001:db8:0::1]:8443", "2001:db8::1")
    assert not Access().is_known_host("[2001:db8::2]:8443", "2001:db8::1")


def test_client_group() -> None:
    assert client_group("::ffff:192.0.2.1") == client_group("192.0.2.1") == "192.0.2.1"
    assert client_group("2001:db8::1") == client_group("2001:db8::ffff") == "2001:db8::/64"


# --- the application, as if the request came from elsewhere


def ask(
    client: str, host: str, path: str = "/login", *, scheme: str = "https", method: str = "GET"
) -> tuple[int, dict[str, str], str]:
    """Send one request with a made-up address; return status, headers and text."""
    app = create_app(
        os.environ,
        Path(os.environ["OPV_STATE_DIR"]),
        timedelta(hours=26),
        config_dir=config_folder(os.environ),
        secrets_dir=secrets_folder(os.environ),
        access=Access(NETWORKS, ("backup",)),
    )
    sent: list[Any] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:  # noqa: ANN401
        sent.append(message)

    scope = {
        **{"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method},
        **{"scheme": scheme, "path": path, "raw_path": path.encode(), "query_string": b""},
        **{"root_path": "", "headers": [(b"host", host.encode())]},
        **{"client": (client, 50000) if client else None, "server": (SERVER, 8443)},
    }
    asyncio.run(app(scope, receive, send))
    headers = {name.decode(): value.decode() for name, value in sent[0]["headers"]}
    body = b"".join(message.get("body", b"") for message in sent[1:])
    return sent[0]["status"], headers, body.decode()


def test_other_addresses_do_not_reach_the_login(caplog: pytest.LogCaptureFixture) -> None:
    assert ask("192.0.2.7", f"{SERVER}:8443")[0] == 200
    for path in ("/login", "/", "/static/style.css", "/missing"):
        for client in ("198.51.100.1", ""):
            status, headers, text = ask(client, f"{SERVER}:8443", path)
            assert status == 403 and "opv" not in text.lower() and "Location" not in headers
    assert ask("198.51.100.1", "localhost", "/login", method="POST")[0] == 403
    assert "refused 198.51.100.1" in caplog.text


def test_foreign_names_are_refused() -> None:
    status, _, text = ask("192.0.2.7", "evil.example")
    assert status == 400 and "evil" not in text and "OPV_WEB_HOSTS" in text


def test_hsts_only_for_https_and_not_for_localhost() -> None:
    name = "strict-transport-security"
    assert ask("192.0.2.7", "backup:8443")[1][name] == "max-age=31536000"
    assert ask("198.51.100.1", "backup:8443")[1][name]
    assert name not in ask("192.0.2.7", "backup:8080", scheme="http")[1]
    # It would break every other page on localhost, whatever its port.
    for host in ("localhost:8443", "127.0.0.1:8443", "[::1]:8443", "LOCALHOST"):
        assert name not in ask("127.0.0.1", host)[1]


# --- the real command


def free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        return listener.getsockname()[1]


@pytest.fixture
def pem(tmp_path: Path) -> Path:
    """A file with a key and a certificate for 127.0.0.1."""
    server = FakeSmtp(tmp_path)
    server._listener.close()
    return server.certificate


@contextmanager
def command(**settings: str) -> Iterator[tuple[int, str]]:
    """Run ``opv web`` as a process; yield its port and what it said."""
    port = free_port()
    process = subprocess.Popen(
        [sys.executable, "-m", "onpremvault", "web", "--port", str(port)],
        env={**os.environ, **settings},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert process.stdout
        line = process.stdout.readline()
        assert line.startswith("Status page"), line + process.stdout.read()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.05)
        yield port, line
    finally:
        process.terminate()
        process.wait(15)


def https_settings(pem: Path, **more: str) -> dict[str, str]:
    return {
        "OPV_WEB_HOST": "0.0.0.0",
        "OPV_WEB_ALLOW": "192.0.2.0/24",
        "OPV_WEB_CERT_FILE": str(pem),
        "OPV_WEB_KEY_FILE": str(pem),
        **more,
    }


def test_https(pem: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with cheap_hashes():
        Password(secrets_folder(os.environ)).save(PASSWORD)
    monkeypatch.setattr(browser, "verify", str(pem))
    browser.cookies.clear()
    with command(**https_settings(pem)) as (port, line):
        assert f"https://{socket.gethostname()}:{port}/" in line
        url = f"https://127.0.0.1:{port}"
        answer = log_in(url)
        assert answer.status_code == 303
        cookie = answer.headers["Set-Cookie"]
        assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=strict" in cookie
        good = token(url)
        for origin, status in ((url.replace("https", "http"), 403), (url, 303)):
            answer = browser.post(
                f"{url}/logout",
                data={"token": good},
                headers={"Origin": origin},
                allow_redirects=False,
                timeout=10,
            )
            assert answer.status_code == status
        assert "Secure" in answer.headers["Set-Cookie"]
        with pytest.raises(requests.ConnectionError):  # no answer without encryption
            requests.get(f"http://127.0.0.1:{port}/login", timeout=5)
        old = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        old.check_hostname, old.verify_mode = False, ssl.CERT_NONE
        with pytest.warns(DeprecationWarning):
            old.maximum_version = ssl.TLSVersion.TLSv1_1
        with socket.create_connection(("127.0.0.1", port)) as raw, pytest.raises(OSError):
            old.wrap_socket(raw)


def test_loopback_without_https_as_before() -> None:
    browser.cookies.clear()
    with cheap_hashes():
        Password(secrets_folder(os.environ)).save(PASSWORD)
    with command() as (port, line):
        assert f"http://127.0.0.1:{port}/" in line
        answer = log_in(f"http://127.0.0.1:{port}")
        assert answer.status_code == 303 and "Secure" not in answer.headers["Set-Cookie"]
        assert "Strict-Transport-Security" not in answer.headers


# --- settings


def test_config(pem: Path) -> None:
    config = load_web_config(
        https_settings(
            pem, OPV_WEB_ALLOW="192.0.2.0/24, 2001:DB8::/32,198.51.100.7", OPV_WEB_HOSTS="B.example"
        )
    )
    assert config.https and config.port == 8443 and config.hosts == ("b.example",)
    assert [str(network) for network in config.allow] == [
        *("192.0.2.0/24", "2001:db8::/32", "198.51.100.7/32"),
    ]
    assert load_web_config({}).port == 8080 and not load_web_config({}).https


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"OPV_WEB_CERT_FILE": ""}, "must be set together"),
        ({"OPV_WEB_KEY_FILE": ""}, "must be set together"),
        ({"OPV_WEB_CERT_FILE": "", "OPV_WEB_KEY_FILE": ""}, "only with HTTPS"),
        ({"OPV_WEB_ALLOW": ""}, "OPV_WEB_ALLOW must list"),
        ({"OPV_WEB_ALLOW": " , "}, "OPV_WEB_ALLOW must list"),
        ({"OPV_WEB_ALLOW": "192.0.2.5/24"}, "has host bits set"),
        ({"OPV_WEB_ALLOW": "all"}, "not a network"),
        ({"OPV_WEB_HOSTS": "a.example:8443"}, "OPV_WEB_HOSTS"),
        ({"OPV_WEB_HOSTS": "https://a.example"}, "OPV_WEB_HOSTS"),
        ({"OPV_WEB_KEY_FILE": "key.pem"}, "absolute path"),
        ({"OPV_DATA_DIR": "/", "OPV_WEB_HOSTS": ""}, "must not be inside OPV_DATA_DIR"),
    ],
)
def test_wrong_settings(pem: Path, change: dict[str, str], problem: str) -> None:
    with pytest.raises(ConfigError, match=re.escape(problem)):
        load_web_config(https_settings(pem, **change))


def test_unusable_certificate(
    pem: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    protected = tmp_path / "protected.pem"
    subprocess.run(
        ["openssl", "pkey", "-aes256", "-passout", "pass:secret", "-in", pem, "-out", protected],
        check=True,
    )
    for name, value in https_settings(pem).items():
        monkeypatch.setenv(name, value)
    for file in (tmp_path / "missing.pem", protected, Path("/etc/hosts")):
        monkeypatch.setenv("OPV_WEB_KEY_FILE", str(file))
        assert main(["web"]) == 2
        assert "cannot use OPV_WEB_CERT_FILE" in capsys.readouterr().err


def test_page_settings_do_not_stop_the_mails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR)
    monkeypatch.setenv("OPV_WEB_ALLOW", "nonsense")
    with paired_worker():
        assert main(["notify"]) == 0
