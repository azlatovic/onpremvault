"""Who may see the status page: password, sessions, waiting after wrong passwords."""

import io
import json
import logging
import os
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import requests
from archive_tools import Clock
from web_tools import PASSWORD, browser, cheap_hashes, log_in, serve, token

from onpremvault.cli import main
from onpremvault.config import ConfigError
from onpremvault.local import config_folder, secrets_folder, write_private
from onpremvault.web import login
from onpremvault.web.login import Login, Password

PAGES = ("/", "/history", "/runs/1", "/system", "/progress", "/missing", "/static/app.js")
BUTTONS = ("/start", "/stop", "/logout")


@pytest.fixture
def password() -> Iterator[Password]:
    with cheap_hashes():
        yield Password(secrets_folder(os.environ))


# --- the pages


def test_nothing_without_a_session(caplog: pytest.LogCaptureFixture) -> None:
    with serve() as url:
        good = token(url)
        for headers in ({}, {"Cookie": f"opv-session-{url.rpartition(':')[2]}=guess"}):
            for page in PAGES:
                answer = requests.get(
                    url + page, headers=headers, allow_redirects=False, timeout=10
                )
                if page == "/progress":
                    assert answer.status_code == 401
                else:
                    assert (answer.status_code, answer.headers["Location"]) == (303, "/login")
            for button in BUTTONS:
                answer = requests.post(
                    url + button,
                    data={"token": good},
                    headers={"Origin": url} | headers,
                    allow_redirects=False,
                    timeout=10,
                )
                assert (answer.status_code, answer.headers["Location"]) == (303, "/login")
        answer = requests.get(f"{url}/login", timeout=10)
        assert answer.status_code == 200 and "token" not in answer.text
        assert "Log out" not in answer.text and "/history" not in answer.text
        assert requests.get(f"{url}/static/style.css", timeout=10).status_code == 200


def test_cookie_and_logout() -> None:
    with serve() as url:
        cookie = log_in(url).headers["Set-Cookie"]
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/" in cookie
        assert browser.get(f"{url}/login", allow_redirects=False, timeout=10).status_code == 303
        saved = dict(browser.cookies)
        assert browser.get(f"{url}/system", timeout=10).status_code == 200

        wrong = browser.post(
            f"{url}/logout", data={"token": "x"}, headers={"Origin": url}, timeout=10
        )
        assert wrong.status_code == 403
        browser.post(
            f"{url}/logout", data={"token": token(url)}, headers={"Origin": url}, timeout=10
        )
        answer = requests.get(f"{url}/system", cookies=saved, allow_redirects=False, timeout=10)
        assert answer.headers["Location"] == "/login"  # a copy of the cookie is worthless, too


def test_wrong_passwords(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    with serve() as url:
        browser.cookies.clear()
        answer = log_in(url, "my wrong guess <b>")
        assert answer.status_code == 403 and "The password is wrong" in answer.text
        assert "guess" not in answer.text + caplog.text
        for origin in ("null", "https://evil.example"):
            assert "Not accepted" in log_in(url, Origin=origin).text
        for _ in range(4):
            answer = log_in(url, "wrong")
        assert "Try again in 1 min" in answer.text
        answer = log_in(url)  # even the right one has to wait
        assert answer.status_code == 403 and "Set-Cookie" not in answer.headers
        assert PASSWORD not in caplog.text


def test_page_without_a_password() -> None:
    with serve(logged_in=False) as url:
        answer = browser.get(url, timeout=10)
        assert "opv web-password" in answer.text and "<form" not in answer.text
        assert log_in(url, "").status_code == 403
        assert log_in(url, "anything").status_code == 403


def test_new_password_ends_sessions(password: Password) -> None:
    with serve() as url:
        assert browser.get(f"{url}/system", timeout=10).url.endswith("/system")
        password.save("another password")
        assert browser.get(f"{url}/system", timeout=10).url.endswith("/login")
        assert log_in(url).status_code == 403
        assert log_in(url, "another password").status_code == 303
        password.path.write_text("{}")  # damaged: closed, not open
        assert "opv web-password" in browser.get(url, timeout=10).text


# --- sessions and waiting


def test_sessions_end_after_12_hours(password: Password) -> None:
    clock = Clock()
    password.save(PASSWORD)
    visitors = Login(password, clock)
    secret, _ = visitors.try_password(PASSWORD)
    assert secret and visitors.session(secret)
    clock.advance(hours=11, minutes=59)
    assert visitors.session(secret)
    clock.advance(minutes=1)
    assert visitors.session(secret) is None
    assert Login(password, clock).session(secret) is None  # after a restart


def test_waiting_grows_and_ends(password: Password) -> None:
    clock = Clock()
    password.save(PASSWORD)
    visitors = Login(password, clock)
    waits = []
    for _ in range(12):
        _, problem = visitors.try_password("wrong")
        minutes = 0
        while "Try again in" in problem:
            clock.advance(minutes=1)
            minutes += 1
            if visitors._waiting() is None:
                break
        waits.append(minutes)
    assert waits == [0, 0, 0, 0, 1, 2, 4, 8, 15, 15, 15, 15]
    assert visitors.try_password(PASSWORD)[0]
    assert visitors.try_password("wrong")[1] == login.WRONG  # counted from the beginning


def test_no_hash_while_waiting(password: Password, monkeypatch: pytest.MonkeyPatch) -> None:
    password.save(PASSWORD)
    visitors = Login(password, Clock())
    for _ in range(5):
        visitors.try_password("wrong")
    monkeypatch.setattr(password, "is_right", lambda text: pytest.fail("checked"))
    assert "Try again" in visitors.try_password(PASSWORD)[1]


def test_one_check_at_a_time(password: Password, monkeypatch: pytest.MonkeyPatch) -> None:
    """Many tries at once must not get around the limit."""
    password.save(PASSWORD)
    visitors = Login(password, lambda: datetime.now(UTC))
    running, most, checked = [0], [0], [0]

    def slowly(text: str) -> bool:
        running[0] += 1
        checked[0] += 1
        most[0] = max(most[0], running[0])
        threading.Event().wait(0.01)
        running[0] -= 1
        return False

    monkeypatch.setattr(password, "is_right", slowly)
    threads = [threading.Thread(target=visitors.try_password, args=("x",)) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert (most[0], checked[0]) == (1, 5)


# --- the command and the files


def test_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], password: Password
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("too short\n"))
    assert main(["web-password"]) == 2
    assert "12 to 1000" in capsys.readouterr().err and not password.path.exists()
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    assert main(["web-password"]) == 0
    assert PASSWORD not in capsys.readouterr().out
    assert PASSWORD not in password.path.read_text()
    assert password.path.stat().st_mode & 0o777 == 0o600
    assert password.path.parent.stat().st_mode & 0o777 == 0o700
    assert password.is_right(PASSWORD) and not password.is_right(PASSWORD + " ")

    first = json.loads(password.path.read_text())
    password.save(PASSWORD)
    assert json.loads(password.path.read_text())["hash"] != first["hash"]  # another salt


def test_command_with_a_terminal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], password: Password
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    answers = iter([PASSWORD, PASSWORD + "x", PASSWORD, PASSWORD])
    monkeypatch.setattr("onpremvault.web.password_command.getpass", lambda _: next(answers))
    assert main(["web-password"]) == 2
    assert "different" in capsys.readouterr().err and not password.path.exists()
    assert main(["web-password"]) == 0


def test_real_cost(tmp_path: Path) -> None:
    password = Password(tmp_path)
    password.save(PASSWORD)
    assert json.loads(password.path.read_text())["n"] == 2**17
    assert password.is_right(PASSWORD)


def test_interrupted_save_keeps_the_old_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "secrets" / "x.json"
    write_private(path, {"a": 1})

    def fail(*args: object) -> None:
        raise OSError("full")

    monkeypatch.setattr("os.replace", fail)
    with pytest.raises(OSError):
        write_private(path, {"a": 2})
    assert json.loads(path.read_text()) == {"a": 1}
    assert [each.name for each in path.parent.iterdir()] == ["x.json"]


def test_folders_must_be_outside_the_archive() -> None:
    env = {"OPV_DATA_DIR": "/data", "OPV_CONFIG_DIR": "/data/x"}
    for function in (config_folder, secrets_folder):
        with pytest.raises(ConfigError, match="OPV_DATA_DIR"):
            function(env)
    with pytest.raises(ConfigError, match="OPV_SECRETS_DIR"):
        secrets_folder({"OPV_DATA_DIR": "/data", "OPV_SECRETS_DIR": "/data"})
    with pytest.raises(ConfigError, match="absolute"):
        config_folder({"OPV_CONFIG_DIR": "x"})
    assert secrets_folder({"OPV_CONFIG_DIR": "/etc/x"}) == Path("/etc/x/secrets")


def test_command_refuses_a_folder_in_the_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPV_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPV_SECRETS_DIR", str(tmp_path / "secrets"))
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    assert main(["web-password"]) == 2
    assert main(["web"]) == 2
    assert capsys.readouterr().err.count("must not be inside") == 2
    assert list(tmp_path.iterdir()) == []
