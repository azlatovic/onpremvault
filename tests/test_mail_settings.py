"""The settings page for mails, the stored password, and sending to a fake mail server."""

import json
import logging
import os
import socket
from collections.abc import Iterator
from pathlib import Path

import pytest
import requests
from backup_tools import Setup, command_setup, two_mailboxes
from fake_mailbox import FakeTenant
from fake_smtp import FakeSmtp
from web_tools import browser, serve, token

from onpremvault.cli import main
from onpremvault.notify import smtp
from onpremvault.notify.settings import MailStore, SmtpSettings, parse_settings
from onpremvault.notify.smtp import MailError, send

SECRET = FakeSmtp.PASSWORD


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSmtp]:
    with FakeSmtp(tmp_path) as server:
        monkeypatch.setattr(smtp, "tls_context", server.context)
        yield server


@pytest.fixture
def store() -> MailStore:
    return MailStore.from_env(os.environ)


@pytest.fixture
def url() -> Iterator[str]:
    with serve() as url:
        yield url


def form(server: FakeSmtp | None = None, **values: str) -> dict[str, str]:
    return {
        "host": "127.0.0.1",
        "port": str(server.port if server else 587),
        "tls": "starttls",
        "user": FakeSmtp.USER,
        "password": SECRET,
        "sender": "opv@example.com",
        "recipients": "ana@example.com, biro@example.com",
        **values,
    }


def settings(server: FakeSmtp, **values: str) -> SmtpSettings:
    found, problems = parse_settings(form(server, **values))
    assert found, problems
    return found


def post(url: str, path: str, **data: str) -> requests.Response:
    return browser.post(
        url + path, data={"token": token(url), **data}, headers={"Origin": url}, timeout=30
    )


# --- the page


def test_save_and_send_a_test(
    url: str, server: FakeSmtp, store: MailStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    page = browser.get(f"{url}/settings", timeout=10).text
    assert "No password is stored" in page and "Send test mail" not in page
    page = post(url, "/settings", **form(server)).text
    assert "Saved." in page and "A password is stored" in page
    assert "biro@example.com" in page and 'value="127.0.0.1"' in page
    assert SECRET not in page

    page = post(url, "/settings/test").text
    assert "accepted the test mail" in page and SECRET not in page
    (mail,) = server.mails
    assert mail["Subject"] == f"[OnPremVault] {socket.gethostname()}: test mail"
    assert mail["Auto-Submitted"] == "auto-generated"
    assert server.recipients == [["ana@example.com", "biro@example.com"]]
    assert server.logins == 1
    assert b"".join(server.plain).split()[0::2] == [b"ehlo", b"STARTTLS"]  # nothing else
    assert SECRET not in caplog.text


def test_label_and_names(url: str, server: FakeSmtp, store: MailStore) -> None:
    checked = '<input type="checkbox" name="names" value="yes" checked>'
    assert checked in browser.get(f"{url}/settings", timeout=10).text  # the default
    page = post(url, "/settings", **form(server, label=" Client A ", names="yes")).text
    saved = store.load()
    assert saved and (saved.label, saved.names) == ("Client A", True)
    assert checked in page and 'value="Client A"' in page
    post(url, "/settings/test")
    assert server.mails[-1]["Subject"] == "[OnPremVault] Client A: test mail"
    page = post(url, "/settings", **form(server)).text  # browsers leave out an empty checkbox
    saved = store.load()
    assert saved and (saved.label, saved.names) == ("", False) and checked not in page

    path = Path(os.environ["OPV_CONFIG_DIR"], "smtp.json")
    older = {k: v for k, v in json.loads(path.read_text()).items() if k not in ("label", "names")}
    path.write_text(json.dumps(older))
    saved = store.load()
    assert saved and (saved.label, saved.names) == ("", True)


def test_password_belongs_to_one_server(url: str, server: FakeSmtp, store: MailStore) -> None:
    post(url, "/settings", **form(server))
    kept = post(url, "/settings", **form(server, password="", sender="new@example.com"))
    assert "Saved." in kept.text
    found = store.load()
    assert found and found.sender == "new@example.com" and store.password(found) == SECRET
    for change in (
        {"host": "localhost"},
        {"port": "2525"},
        {"tls": "tls"},
        {"user": "other@example.com"},
    ):
        answer = post(url, "/settings", **form(server, password="", **change))
        assert answer.status_code == 400 and "Password: enter it" in answer.text
        assert store.load() == found  # nothing was saved
    # Whoever changes the file by hand does not get the password to another server either.
    path = Path(os.environ["OPV_CONFIG_DIR"], "smtp.json")
    path.write_text(path.read_text().replace("127.0.0.1", "localhost"))
    assert "password for the mail server is missing" in post(url, "/settings/test").text
    assert server.logins == 0


def test_files(url: str, server: FakeSmtp, store: MailStore) -> None:
    post(url, "/settings", **form(server))
    config = Path(os.environ["OPV_CONFIG_DIR"])
    assert SECRET not in (config / "smtp.json").read_text()
    password = config / "secrets/smtp-password.json"
    assert password.stat().st_mode & 0o777 == 0o600
    assert password.parent.stat().st_mode & 0o777 == 0o700
    post(url, "/settings", **form(server, user="", password="ignored"))
    assert not password.exists() and store.load()
    post(url, "/settings", **form(server))
    page = post(url, "/settings/off").text
    assert "turned off" in page and "Send test mail" not in page
    assert store.load() is None and not password.exists()


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"host": ""}, "Mail server"),
        ({"host": "mail.example.com:25"}, "Mail server"),
        ({"host": "a b"}, "Mail server"),
        ({"host": "x\r\ny"}, "Mail server"),
        ({"port": "0"}, "Port"),
        ({"port": "70000"}, "Port"),
        ({"port": "٣"}, "Port"),
        ({"tls": "none"}, "Encryption"),
        ({"user": "a\nb"}, "User"),
        ({"sender": "Me <a@example.com>"}, "Sender"),
        ({"sender": "a@example.com\nBcc: b@example.com"}, "Sender"),
        ({"recipients": ""}, "Recipients: enter"),
        ({"recipients": "a@example.com, <script>"}, "Recipients: not"),
        ({"recipients": " ".join(f"a{n}@example.com" for n in range(21))}, "at most 20"),
        ({"password": "a\nb"}, "Password"),
        ({"password": "x" * 501}, "Password"),
    ],
)
def test_wrong_values(url: str, store: MailStore, change: dict[str, str], problem: str) -> None:
    answer = post(url, "/settings", **form(None, **change))
    assert answer.status_code == 400 and problem in answer.text
    assert "<script>" not in answer.text and SECRET not in answer.text
    assert store.load() is None


def test_foreign_forms(url: str, server: FakeSmtp, store: MailStore) -> None:
    good = token(url)
    for path in ("/settings", "/settings/test", "/settings/off"):
        for sent, origin in (("wrong", url), (good, "https://evil.example")):
            answer = browser.post(
                url + path,
                data={**form(server), "token": sent},
                headers={"Origin": origin},
                timeout=10,
            )
            assert answer.status_code == 403
        visitor = requests.post(
            url + path,
            data={**form(server), "token": good},
            headers={"Origin": url},
            allow_redirects=False,
            timeout=10,
        )
        assert visitor.headers["Location"] == "/login"
    assert store.load() is None and server.mails == []


def test_damaged_settings(url: str) -> None:
    path = Path(os.environ["OPV_CONFIG_DIR"], "smtp.json")
    for text in ("{", "[]", '{"host": "x"}'):
        path.write_text(text)
        assert "smtp.json" in browser.get(f"{url}/settings", timeout=10).text


# --- sending


@pytest.mark.parametrize("mode", ["starttls", "tls"])
def test_both_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    with FakeSmtp(tmp_path, mode) as server:
        monkeypatch.setattr(smtp, "tls_context", server.context)
        send(settings(server, tls=mode), SECRET, "Naslov č", "Tekst š\n.\n")
    assert server.mails[0]["Subject"] == "Naslov č"
    assert server.mails[0].get_content().replace("\r\n", "\n") == "Tekst š\n.\n"


def failure(server: FakeSmtp, password: str | None = SECRET, **values: str) -> str:
    with pytest.raises(MailError) as error:
        send(settings(server, **values), password, "s", "t")
    assert "geheim" not in str(error.value) and SECRET not in str(error.value)
    assert error.value.__cause__ is None
    return str(error.value)


def test_failures(server: FakeSmtp) -> None:
    assert "code 535" in failure(server, "wrong")
    server.refused = {"biro@example.com"}
    assert "refused 1 of the recipients" in send(settings(server), SECRET, "s", "t")
    assert server.recipients == [["ana@example.com"]]
    server.refused.add("ana@example.com")
    assert "refused all recipients" in failure(server)
    server.refuse_all = True
    assert "refused the sender (code 550)" in failure(server)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        free = str(listener.getsockname()[1])
    assert "refused the connection" in failure(server, port=free)


def test_never_without_encryption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with FakeSmtp(tmp_path, "plain") as server:
        monkeypatch.setattr(smtp, "tls_context", server.context)
        assert "STARTTLS" in failure(server)
        monkeypatch.setattr(smtp, "TIMEOUT", 2.0)
        assert "encrypt" in failure(server, tls="tls")
    assert not any(line.upper().startswith((b"AUTH", b"MAIL")) for line in server.plain)


def test_certificate_is_checked(tmp_path: Path) -> None:
    with FakeSmtp(tmp_path) as server:
        assert "not trusted" in failure(server)  # with the real checks


def test_certificate_for_another_name(server: FakeSmtp) -> None:
    assert "not trusted" in failure(server, host="localhost")
    assert server.logins == 0


# --- the copy in the archive


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    with two_mailboxes() as tenant:
        yield tenant


@pytest.fixture
def setup(tmp_path: Path, tenant: FakeTenant, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    with command_setup(tmp_path, tenant, monkeypatch) as setup:
        setup.create()
        yield setup


def test_backup_copies_the_settings(
    setup: Setup, store: MailStore, caplog: pytest.LogCaptureFixture
) -> None:
    copy = setup.data / ".system/config/smtp.json"
    assert main(["backup"]) == 0
    assert not copy.exists()

    found, _ = parse_settings(form())
    assert found
    store.save(found, SECRET)
    assert not copy.exists()  # only a backup writes to the archive
    assert main(["backup"]) == 0
    assert json.loads(copy.read_text()) == {
        **{"host": "127.0.0.1", "port": 587, "tls": "starttls", "user": FakeSmtp.USER},
        "sender": "opv@example.com",
        "recipients": ["ana@example.com", "biro@example.com"],
    }
    everything = b"".join(path.read_bytes() for path in setup.data.rglob("*") if path.is_file())
    assert SECRET.encode() not in everything and b"smtp-password" not in everything

    Path(os.environ["OPV_CONFIG_DIR"], "smtp.json").write_text("{")  # damaged: no harm
    assert main(["backup"]) == 0
    assert "mail settings are not copied" in caplog.text and json.loads(copy.read_text())["host"]
    store.remove()
    assert main(["backup"]) == 0
    assert json.loads(copy.read_text()) == {}
