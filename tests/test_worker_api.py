"""The API of a worker: who gets an answer, what it says, and what it refuses to do."""

import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import requests
from backup_tools import Setup, command_setup, two_mailboxes
from fake_graph import Reply, graph_error
from fake_mailbox import FakeTenant
from fake_sharepoint import FakeSharePoint
from test_sites import join
from test_web import NoLauncher
from web_tools import browser, serve_page
from worker_tools import ARCHIVE, Running, paired_worker, running_worker

from onpremvault import backup_command
from onpremvault.admin.answers import Settings
from onpremvault.admin.client import Declined
from onpremvault.cli import main
from onpremvault.graph.auth import AuthError
from onpremvault.history import Cursor, History, Recorder
from onpremvault.local import secrets_folder
from onpremvault.managed import is_locked
from onpremvault.worker import api, identity
from onpremvault.worker import launcher as launch
from onpremvault.worker.launcher import Launcher

SCRIPT = Path(__file__).with_name("backup_process.py")
READS = ("info", "status", "history", "settings", "certificate", "onedrive/sizes")
CALLS = (
    *(("GET", name) for name in READS),
    *(("POST", name) for name in ("check", "backup/start", "backup/stop", "onedrive/sizes")),
    ("PUT", "settings"),
)


@pytest.fixture(autouse=True)
def quiet() -> None:
    logging.getLogger("urllib3").setLevel(logging.WARNING)


@pytest.fixture
def state() -> Path:
    return Path(os.environ["OPV_STATE_DIR"])


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    with two_mailboxes() as tenant:
        yield tenant


@pytest.fixture
def setup(tmp_path: Path, tenant: FakeTenant, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    with command_setup(tmp_path, tenant, monkeypatch) as setup:
        setup.create()
        monkeypatch.setenv("FAKE_GRAPH", tenant.server.url)
        yield setup


@pytest.mark.filterwarnings("ignore::urllib3.exceptions.InsecureRequestWarning")
def ask(running: Running, method: str, path: str, token: str | None, **more: Any) -> Any:  # noqa: ANN401
    headers = {} if token is None else {"Authorization": token}
    url = f"{running.worker.url}/v1/{path}"
    return requests.request(method, url, headers=headers, verify=False, timeout=20, **more)


def right(running: Running) -> str:
    return f"Bearer {running.worker.token}"


pytestmark = pytest.mark.filterwarnings("ignore::urllib3.exceptions.InsecureRequestWarning")


# --- who gets an answer


@pytest.mark.parametrize(("method", "path"), CALLS)
def test_nothing_without_the_token(method: str, path: str) -> None:
    with running_worker() as worker:
        for token in (None, "", "Bearer", "Bearer x", f"Basic {worker.worker.token}", "Bearer ž"):
            answer = ask(worker, method, path, token and token.encode())
            assert answer.status_code == 401
            assert answer.json() == {"error": "token"}  # not even whose worker it is


def test_new_token_replaces_the_old_one() -> None:
    with running_worker() as worker:
        secrets = secrets_folder(os.environ)
        new = identity.new_token(secrets)
        assert ask(worker, "GET", "info", right(worker)).status_code == 401
        assert ask(worker, "GET", "info", f"Bearer {new}").status_code == 200
        file = secrets / "worker-token.json"
        assert new not in file.read_text() and file.stat().st_mode & 0o777 == 0o600


def test_tokens_are_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only ``hmac.compare_digest`` decides, with values of the same length."""
    seen: list[tuple[bytes, bytes]] = []
    result = [False]

    def compare(a: bytes, b: bytes) -> bool:
        seen.append((a, b))
        return result[0]

    with running_worker() as worker:
        monkeypatch.setattr(identity.hmac, "compare_digest", compare)
        assert ask(worker, "GET", "info", right(worker)).status_code == 401
        result[0] = True
        assert ask(worker, "GET", "info", "Bearer wrong").status_code == 200
    assert [len(value) for pair in seen for value in pair] == [64] * 4
    assert seen[0][0] == seen[0][1] != seen[1][0]


def test_other_addresses(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    looked: list[object] = []
    with running_worker(admin="192.0.2.5") as worker:
        monkeypatch.setattr(api, "is_token", lambda *args: looked.append(args))
        for _ in range(3):
            answer = ask(worker, "GET", "info", right(worker))
            assert (answer.status_code, answer.json()) == (403, {"error": "address"})
    assert looked == []  # refused before the token is looked at
    assert caplog.text.count("which is not the admin") == 1
    with running_worker(admin="127.0.0.1") as worker:
        monkeypatch.undo()
        assert ask(worker, "GET", "info", right(worker)).status_code in (200, 401)


def test_many_wrong_tokens() -> None:
    now = [1000.0]
    with running_worker(clock=lambda: now[0]) as worker:
        for _ in range(9):
            assert ask(worker, "GET", "info", "Bearer x").status_code == 401
        assert ask(worker, "GET", "info", right(worker)).status_code == 200
        assert ask(worker, "GET", "info", "Bearer x").status_code == 401
        assert ask(worker, "GET", "info", "Bearer x").status_code == 429
        assert ask(worker, "GET", "info", right(worker)).status_code == 429
        now[0] += 61
        assert ask(worker, "GET", "info", right(worker)).status_code == 200
        for _ in range(20):  # slowly: no block
            now[0] += 120
            assert ask(worker, "GET", "info", "Bearer x").status_code == 401


def test_there_is_no_other_call() -> None:
    with running_worker() as worker:
        for path in ("keys", "token", "gc", "reindex", "init", "archive", "files", "../v1/info/x"):
            for method in ("GET", "POST", "PUT", "DELETE"):
                assert ask(worker, method, path, right(worker)).status_code == 404
        for method, path in (("DELETE", "history"), ("POST", "settings"), ("GET", "backup/start")):
            assert ask(worker, method, path, right(worker)).status_code == 405


# --- what it says


def test_answers_name_archive_and_tenant(setup: Setup) -> None:
    with running_worker() as worker:
        for name in ("info", "status", "history", "settings"):
            answer = ask(worker, "GET", name, right(worker)).json()
            assert answer["archive_id"] == os.environ["OPV_ARCHIVE_ID"]
            assert answer["tenant_id"] == "tenant"
        assert ask(worker, "GET", "info", right(worker)).json()["api"] == 1
        answer = ask(worker, "GET", "certificate", right(worker))  # a file that is none
        assert answer.status_code == 503 and answer.json()["archive_id"]


def test_public_certificate_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime, timedelta

    from certs import write_certificate

    cert, key = write_certificate(tmp_path, datetime.now(UTC) + timedelta(days=100))
    cert.write_text(key.read_text() + cert.read_text())  # both in one file
    monkeypatch.setenv("OPV_CERT_FILE", str(cert))
    with running_worker() as worker:
        answer = ask(worker, "GET", "certificate", right(worker))
        assert answer.status_code == 200
        assert answer.json()["certificate"].startswith("-----BEGIN CERTIFICATE-----")
        assert "PRIVATE" not in answer.text
        assert ask(worker, "GET", "status", right(worker)).json()["certificate_expires"]


def test_nothing_private_in_answers_and_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with FakeSharePoint() as sharepoint, two_mailboxes() as tenant:
        drive = sharepoint.site("/sites/Prodaja").drive("d1", "Geheim-library")
        folder = drive.folder("f", "Geheim-folder")
        drive.file("a", "Geheim.docx", b"announced", folder, sent=b"received")
        box = tenant.mailboxes["u0"]
        box.add_folder("g", "Geheim")
        for n in range(3):
            box.add(f"x{n}", "g", f"Geheim {n}", mime=b"From: geheim@example.com\r\n\r\nx")
        tenant.failures[r"messages/x1/\$value"] = graph_error(400, "Geheim: is the subject")
        join(tenant, sharepoint)
        with command_setup(tmp_path, tenant, monkeypatch) as setup:
            monkeypatch.setenv("OPV_FEATURES", "")
            monkeypatch.setenv("OPV_SITES", "all")
            setup.create()
            (tmp_path / "key.pem").write_text("KEYMATERIAL")
            assert main(["backup"]) == 1
            caplog.clear()  # the log of a backup itself is another matter
            with running_worker() as worker:
                shown = "".join(ask(worker, "GET", name, right(worker)).text for name in READS)
                ask(worker, "GET", "info", "Bearer wrong-token-value")
                body = {"revision": "x", "settings": {"mailboxes": ["all"]}}
                shown += ask(worker, "PUT", "settings", right(worker), json=body).text
                token = worker.worker.token
    assert "/sites/Prodaja" in shown and "ana@example.com" in shown
    for private in ("Geheim", "geheim", "Tajn", "KEYMATERIAL", "key.pem", token):
        assert private not in shown
        assert private not in caplog.text
    assert "wrong-token-value" not in caplog.text


def test_disk_that_is_not_there(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    with running_worker() as worker:
        assert worker.client.status().free is not None
        monkeypatch.setenv("OPV_ARCHIVE_ID", ARCHIVE)
        answer = ask(worker, "GET", "status", right(worker)).json()
        assert answer["disk"] is None


ENTRA = (
    "Sign-in failed: unauthorized_client: AADSTS700038: 11111111-2222-3333-4444-555555555555 is "
    "not a valid application identifier. Trace ID: 0a0a0a0a-1111-2222-3333-444444444444 "
    "Correlation ID: 0b0b0b0b-1111-2222-3333-444444444444 Timestamp: 2026-12-31 10:00:00Z"
)


def test_message_of_microsoft_is_only_in_the_log(
    setup: Setup, state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pages, the API and both history files get a fixed text and the code, also for old rows."""

    def refuse(config: object) -> None:
        raise AuthError(ENTRA)

    monkeypatch.setattr(backup_command, "sign_in", refuse)
    assert main(["backup"]) == 2
    assert ENTRA in capsys.readouterr().err
    expected = "the sign-in to Microsoft 365 failed (AADSTS700038)"
    with closing(sqlite3.connect(state / "history.sqlite")) as db, db:
        assert db.execute("SELECT message FROM attempts").fetchall() == [(expected,)]
        db.execute(
            "INSERT INTO attempts (started, finished, trigger, exit_code, outcome, message,"
            " cause) SELECT started, finished, trigger, 2, 'failed', ?, cause FROM attempts",
            (ENTRA,),
        )
    with paired_worker() as worker, serve_page() as url:
        shown = ask(worker, "GET", "history", right(worker)).text
        for path in ("/", "/history", "/runs/1", "/runs/2", "/system"):
            answer = browser.get(url + path, timeout=10)
            assert answer.status_code == 200
            assert expected in answer.text or path == "/system"
            shown += answer.text
    assert shown.count(expected) >= 6
    for private in (
        "Trace",
        "Correlation",
        "11111111-2222",
        "0a0a0a0a",
        "0b0b0b0b",
        "unauthorized",
    ):
        assert private not in shown


# --- settings


def put(worker: Running, **settings: object) -> Settings:
    revision = worker.client.settings().revision
    return worker.client.change_settings(revision, settings)


def recorded(setup: Setup) -> list[dict[str, Any]]:
    path = setup.data / ".system" / "settings-changes.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_change_settings(setup: Setup, tenant: FakeTenant) -> None:
    with running_worker() as worker:
        answer = put(worker, mailboxes=["ana@example.com"])
        assert answer.lists["mailboxes"] == ["ana@example.com"]
        assert worker.client.settings().revision == answer.revision
    (line,) = recorded(setup)
    assert (line["by"], line["new"]) == ("127.0.0.1", {"mailboxes": ["ana@example.com"]})
    assert main(["backup"]) == 0
    assert not tenant.requests("/users/u1/")


@pytest.mark.parametrize(
    ("settings", "status"),
    [
        ({"tenant_id": "x"}, 422),
        ({"archive_id": "x"}, 422),
        ({"retention": ["1"]}, 422),
        ({"mailboxes": ["ana@example.com"], "OPV_DATA_DIR": "/x"}, 422),
        ({"features": ["users"]}, 422),
        ({"mailboxes": ["a@example.com"], "mailboxes_excluded": ["a@example.com"]}, 422),
        ({"client_id": "11111111-2222-3333-4444-555555555555"}, 422),
    ],
)
def test_refused_settings(setup: Setup, settings: dict[str, object], status: int) -> None:
    def sign_in(env: Mapping[str, str]) -> None:
        raise AuthError("unknown client")

    with running_worker(sign_in=sign_in) as worker:
        before = worker.client.settings()
        with pytest.raises(Declined) as error:
            put(worker, **settings)
        assert error.value.status == status and error.value.reasons
        assert worker.client.settings() == before
    assert recorded(setup) == []


def test_requests_that_are_not_valid(setup: Setup) -> None:
    with running_worker() as worker:
        good = worker.client.settings().revision
        for body in (
            b"",
            b"{",
            b"[]",
            b"[" * 100_000,
            json.dumps({"settings": {}}).encode(),
            json.dumps({"revision": good, "settings": [], "more": 1}).encode(),
            json.dumps({"revision": good, "settings": {"mailboxes": ["x" * 3_000_000]}}).encode(),
        ):
            answer = ask(worker, "PUT", "settings", right(worker), data=body)
            assert answer.status_code == 400
        for query in ("change=-1", "change=x", "sample=" + "9" * 30):
            assert ask(worker, "GET", f"history?{query}", right(worker)).status_code == 400
    assert recorded(setup) == []


def test_settings_changed_in_the_meantime(setup: Setup) -> None:
    with running_worker() as worker:
        old = worker.client.settings().revision
        put(worker, mailboxes=["ana@example.com"])
        with pytest.raises(Declined) as error:
            worker.client.change_settings(old, {"mailboxes": ["all"]})
        assert (error.value.status, error.value.error) == (409, "conflict")


def test_locked_settings(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPV_WORKER_SETTINGS_LOCKED", "1")
    with running_worker() as worker:
        before = worker.client.settings()
        assert before.locked and worker.client.status().settings_locked
        for settings in ({"mailboxes": ["ana@example.com"]}, {}, {"unknown": 1}):
            with pytest.raises(Declined) as error:
                put(worker, **settings)
            assert (error.value.status, error.value.error) == (409, "locked")
            assert "OPV_WORKER_SETTINGS_LOCKED" in error.value.reasons[0]
        assert worker.client.settings() == before and recorded(setup) == []
        assert main(["settings", "mailboxes=ana@example.com"]) == 0  # inside the worker
        assert worker.client.settings().lists["mailboxes"] == ["ana@example.com"]
    assert recorded(setup)[0]["by"] == "local"


@pytest.fixture
def env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "opv.env"
    monkeypatch.setenv("OPV_ENV_FILE", str(path))
    return path


@pytest.mark.parametrize(
    ("text", "locked"),
    [
        ("OPV_WORKER_SETTINGS_LOCKED=1\n", True),
        ('A="x"\nOPV_WORKER_SETTINGS_LOCKED="1"', True),
        ("OPV_WORKER_SETTINGS_LOCKED=0\nexport OPV_WORKER_SETTINGS_LOCKED='yes' \n", True),
        ("OPV_WORKER_SETTINGS_LOCKED=1\nOPV_WORKER_SETTINGS_LOCKED=0\n", False),
        ('OPV_WORKER_SETTINGS_LOCKED=""\n', False),
        ("# OPV_WORKER_SETTINGS_LOCKED=1\n", False),
        (None, True),  # it is there and cannot be read
    ],
)
def test_lock_in_the_file_of_the_service(env_file: Path, text: str | None, locked: bool) -> None:
    assert not is_locked(os.environ)  # there is no such file
    if text is None:
        env_file.mkdir()
    else:
        env_file.write_text(text)
    assert is_locked(os.environ) == locked


def test_lock_during_a_change(setup: Setup, env_file: Path) -> None:
    def sign_in(env: Mapping[str, str]) -> None:
        env_file.write_text("OPV_WORKER_SETTINGS_LOCKED=1\n")

    with running_worker(sign_in=sign_in) as worker:
        before = worker.client.settings()
        with pytest.raises(Declined) as error:
            put(worker, client_id="11111111-2222-3333-4444-555555555555")
        assert (error.value.status, error.value.error) == (409, "locked")
        after = worker.client.settings()
        assert after.locked and after.client_id == before.client_id
    assert recorded(setup) == []


def test_no_call_changes_locked_settings(setup: Setup, state: Path, env_file: Path) -> None:
    config = Path(os.environ["OPV_CONFIG_DIR"])
    body = json.dumps({"revision": "x", "settings": {"mailboxes": ["ana@example.com"]}}).encode()
    calls = ("info", "status", "history", "settings", "check", "certificate", "onedrive/sizes")
    launcher = NoLauncher(os.environ, state, History(state))
    with running_worker(launcher=launcher) as worker:
        before = worker.client.settings()
        env_file.write_text("OPV_WORKER_SETTINGS_LOCKED=1\n")
        for call in (*calls, "backup/start", "backup/stop"):
            for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                ask(worker, method, call, right(worker), data=body)
        after = worker.client.settings()
    assert after == replace(before, locked=True)
    assert recorded(setup) == [] and not (config / "worker.json").exists()


def test_no_change_without_the_disk(setup: Setup) -> None:
    setup.data.rename(setup.data.with_name("gone"))
    with running_worker() as worker:
        before = worker.client.settings()
        with pytest.raises(Declined) as error:
            put(worker, mailboxes=["ana@example.com"])
        assert error.value.status == 503 and worker.client.settings() == before


# --- check, start and stop


def test_check_at_most_once_a_minute(setup: Setup, state: Path) -> None:
    now = [1000.0]
    with running_worker(clock=lambda: now[0]) as worker:
        answer = ask(worker, "POST", "check", right(worker))  # the certificate is no certificate
        assert answer.status_code == 200
        assert (answer.json()["ok"], answer.json()["cause"]) == (False, "certificate")
        answer = ask(worker, "POST", "check", right(worker))
        assert (answer.status_code, answer.json()["error"]) == (429, "too-often")
        now[0] += 60
        assert ask(worker, "POST", "check", right(worker)).status_code == 200
    found = History(state).sign_in()
    assert found and found.cause == "certificate"


@pytest.fixture
def launcher(setup: Setup, state: Path) -> Launcher:
    """Starts real processes that back up the fake tenant."""
    launcher = Launcher(os.environ, state, History(state))
    launcher.command = [sys.executable, str(SCRIPT), "backup", "--trigger", launch.TRIGGER]
    return launcher


def scheduled(**env: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, str(SCRIPT), "backup", "--trigger", "scheduled"],
        env={**os.environ, **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def wait_for(condition: Callable[[], object]) -> None:
    end = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.02)


def declined(call: Callable[[], object]) -> str:
    with pytest.raises(Declined) as error:
        call()
    assert error.value.status == 409
    return error.value.error


def slow(tenant: FakeTenant) -> Callable[[], None]:
    """Let a download hang until the returned function is called."""
    import threading

    go_on = threading.Event()

    def chunks() -> Iterator[bytes]:
        yield b"x" * 1000
        go_on.wait(20)
        yield b"x" * 1000

    tenant.failures[r"messages/m1/\$value"] = Reply(chunks=chunks, length=2000)
    return go_on.set


def count(state: Path) -> int:
    return History(state).count()


def test_scheduled_backup_cannot_be_stopped(
    setup: Setup, launcher: Launcher, tenant: FakeTenant, state: Path
) -> None:
    go_on = slow(tenant)
    process = scheduled()
    with running_worker(launcher=launcher) as worker:
        wait_for(lambda: History(state).running())
        running = worker.client.status().running
        assert running and running.trigger == "scheduled" and not running.stoppable
        assert declined(worker.client.stop) == launch.PROTECTED
        assert declined(worker.client.start) == launch.ACTIVE
        go_on()
        assert process.wait(20) == 0
    assert History(state).attempts()[0].outcome == "ok"


def test_admin_cannot_block_the_schedule(
    setup: Setup, launcher: Launcher, tenant: FakeTenant, state: Path
) -> None:
    """It starts a backup before the scheduled one, stops it, and tries to start another."""
    go_on = slow(tenant)
    with running_worker(launcher=launcher) as worker:
        worker.client.start()
        process = scheduled()
        wait_for(lambda: count(state) == 2)
        assert declined(worker.client.start) == launch.ACTIVE  # while the scheduled one waits
        worker.client.stop()
        tenant.failures.clear()
        go_on()
        while process.poll() is None:
            for call in (worker.client.start, worker.client.stop):
                try:
                    call()
                except Declined:
                    pass
            time.sleep(0.05)
        assert process.returncode == 0
    by_trigger = {a.trigger: a.outcome for a in reversed(History(state).attempts())}
    assert by_trigger["scheduled"] in ("ok", "busy")
    assert any(a.outcome == "ok" for a in History(state).attempts())


@pytest.mark.parametrize("first", [True, False])
def test_no_stop_after_the_schedule_gave_up(
    setup: Setup, launcher: Launcher, state: Path, monkeypatch: pytest.MonkeyPatch, first: bool
) -> None:
    """The running backup takes the place of the scheduled one from then on."""
    ended: list[int] = []
    monkeypatch.setattr(launch, "terminate", lambda pid, process: ended.append(pid) or True)
    running, other = Recorder(state), Recorder(state)
    running.begin(launch.TRIGGER)
    with running_worker(launcher=launcher) as worker:
        found = worker.client.status().running
        assert found and found.stoppable
        time.sleep(0.01)
        other.begin("scheduled")
        worker.client.stop()  # still waiting: it would run itself then
        assert len(ended) == 1
        other.finish(*((0, "busy") if first else (2, "failed")), "", None if first else "busy")
        found = worker.client.status().running
        assert found and not found.stoppable
        assert declined(worker.client.stop) == launch.PROTECTED
        running.finish(0, "ok")
        assert declined(worker.client.stop) == launch.NOT_RUNNING
    assert len(ended) == 1


def test_backups_work_without_any_admin(setup: Setup, state: Path) -> None:
    """No worker API, no pairing, no status page: the schedule does not need them."""
    assert main(["backup", "--trigger", "scheduled"]) == 0
    assert History(state).attempts()[0].outcome == "ok"
    assert not list(Path(os.environ["OPV_CONFIG_DIR"]).rglob("*"))


def test_log_of_a_started_backup(launcher: Launcher, state: Path) -> None:
    """It can contain the full text of an error, so it is private. Only the last ten stay."""
    launcher.command = [sys.executable, "-c", "print('text')"]
    for _ in range(12):
        launcher._launch().wait(20)
    logs = sorted((state / "logs").iterdir())
    assert len(logs) == 10
    assert all(log.read_text() == "text\n" for log in logs)
    assert {log.stat().st_mode & 0o777 for log in logs} == {0o600}


def test_history_call(setup: Setup, state: Path) -> None:
    assert main(["backup"]) == 0
    with running_worker() as worker:
        portion = worker.client.history(Cursor())
        assert [a["outcome"] for a in portion.attempts] == ["ok"] and not portion.more
        last = Cursor(portion.last, 10**6, 10**6)
        assert worker.client.history(last).attempts == []


# --- the commands


@pytest.mark.parametrize(
    ("name", "value", "problem"),
    [
        ("OPV_WORKER_HOST", "0.0.0.0", "OPV_WORKER_ADMIN"),
        ("OPV_WORKER_HOST", "example.com", "OPV_WORKER_HOST must be"),
        ("OPV_WORKER_ADMIN", "192.0.2.0/24", "OPV_WORKER_ADMIN must be one address"),
        ("OPV_WORKER_PORT", "0", "OPV_WORKER_PORT"),
        ("OPV_ARCHIVE_ID", "", "OPV_ARCHIVE_ID is not set"),
    ],
)
def test_wrong_worker_settings(
    setup: Setup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    value: str,
    problem: str,
) -> None:
    monkeypatch.setenv(name, value)
    for command in ("worker", "worker-token"):
        assert main([command]) == 2
        assert problem in capsys.readouterr().err


def test_certificate_is_created_only_once(tmp_path: Path) -> None:
    for n in range(10):
        together = threading.Barrier(4)

        def create(folder: Path = tmp_path / str(n), start: threading.Barrier = together) -> str:
            start.wait(10)
            return identity.fingerprint(identity.ensure_certificate(folder)[0])

        with ThreadPoolExecutor(4) as pool:
            found = [pool.submit(create) for _ in range(4)]
            assert len({future.result() for future in found}) == 1
