"""The admin and its workers: it trusts only the right ones, and not even those blindly."""

import io
import json
import logging
import os
import re
import socket
import sqlite3
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fake_smtp import FakeSmtp
from test_history import Past
from web_tools import browser, serve_page, token
from worker_tools import ARCHIVE, Running, other_env, pair, paired_worker, running_worker

from onpremvault.admin import client as client_module
from onpremvault.admin import copy as copy_module
from onpremvault.admin.client import (
    NOT_ACCEPTED,
    NOT_REACHED,
    NOT_UNDERSTOOD,
    OTHER_CERTIFICATE,
    OTHER_WORKER,
    Unusable,
)
from onpremvault.admin.copy import Copy
from onpremvault.admin.fleet import Fleet, update
from onpremvault.admin.pairing import WorkerStore, make_worker
from onpremvault.cli import main
from onpremvault.history import History, Recorder
from onpremvault.history import reader as reader_module
from onpremvault.notify import smtp
from onpremvault.notify.command import run_notify
from onpremvault.notify.settings import MailStore, SmtpSettings
from onpremvault.notify.state import load_state
from onpremvault.worker.identity import ensure_certificate, new_token

SECOND = "bbbbbbbb-0000-4000-8000-000000000002"
NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)


@pytest.fixture
def state() -> Path:
    return Path(os.environ["OPV_STATE_DIR"])


@pytest.fixture
def copy(tmp_path: Path) -> Copy:
    return Copy(tmp_path / "copy")


def problem_of(call: Callable[[], object]) -> str:
    with pytest.raises(Unusable) as error:
        call()
    return str(error.value)


def content(folder: Path) -> list[Any]:
    """Everything that the pages can show of a history."""
    history = History(folder)
    found: list[Any] = []
    for attempt in history.attempts():
        found.append(replace(attempt, pid=None, process=None))
        found += [history.parts(attempt.id), history.messages(attempt.id)]
    return [*found, history.sign_in(), history.system()]


# --- which worker is trusted


class Listener:
    """A server that is not the right worker; it keeps everything it receives."""

    def __init__(self, folder: Path, answer: Callable[[], Iterator[bytes]] | bytes) -> None:
        self.received = b""
        self.answer = answer
        cert_file, key_file = ensure_certificate(folder)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(cert_file, key_file)
        from onpremvault.worker.identity import fingerprint

        self.fingerprint = fingerprint(cert_file)
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.port = self.socket.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                raw, _ = self.socket.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(raw,), daemon=True).start()

    def _serve(self, raw: socket.socket) -> None:
        try:
            with self.context.wrap_socket(raw, server_side=True) as connection:
                self.received += connection.recv(10_000)
                answer = self.answer
                for part in [answer] if isinstance(answer, bytes) else answer():
                    connection.sendall(part)
        except OSError:
            pass


def http(body: bytes, status: str = "200 OK", *more: str) -> bytes:
    head = [f"HTTP/1.1 {status}", f"Content-Length: {len(body)}", "Connection: close", *more]
    return "\r\n".join([*head, "", ""]).encode() + body


def worker_at(listener: Listener, fingerprint: str | None = None) -> Any:  # noqa: ANN401
    data = {
        "archive_id": ARCHIVE,
        "tenant_id": "tenant",
        "address": "127.0.0.1",
        "port": listener.port,
        "fingerprint": fingerprint or listener.fingerprint,
        "name": "x",
    }
    return make_worker(data, "T" * 43)


def test_wrong_certificate_gets_no_token(tmp_path: Path) -> None:
    listener = Listener(tmp_path, http(b"{}"))
    client = client_module.WorkerClient(worker_at(listener, "0" * 64))
    for call in (client.info, client.start, lambda: client.change_settings("x", {})):
        assert problem_of(call) == OTHER_CERTIFICATE
    assert listener.received == b""
    client = client_module.WorkerClient(worker_at(listener))
    problem_of(client.info)
    assert b"T" * 43 in listener.received  # the check of this test works


def test_token_address_and_port() -> None:
    with running_worker() as running:
        assert running.client.info()["host"] == socket.gethostname()
        new_token(Path(os.environ["OPV_CONFIG_DIR"]) / "secrets")
        assert problem_of(running.client.info) == NOT_ACCEPTED
    with running_worker(admin="192.0.2.5") as running:
        assert problem_of(running.client.info) == NOT_ACCEPTED
    assert problem_of(running.client.info) == NOT_REACHED


@pytest.mark.parametrize("name", ["archive_id", "tenant_id"])
def test_other_archive_or_tenant(name: str, copy: Copy, state: Path) -> None:
    """Such as another customer's worker that has got this address."""
    with running_worker() as running:
        Recorder(state).begin("manual")
        other = replace(running.worker, **{name: SECOND})
        assert update(other, copy, NOW) is None
        assert copy.contact().problem == OTHER_WORKER
        assert History(copy.folder).attempts() == []


def test_no_proxy_and_no_redirect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = Listener(tmp_path / "a", http(b"{}"))
    listener = Listener(
        tmp_path / "b", http(b"", "302 Found", f"Location: https://127.0.0.1:{target.port}/")
    )
    for name in ("https_proxy", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{target.port}")
    client = client_module.WorkerClient(worker_at(listener))
    assert problem_of(client.info) == NOT_UNDERSTOOD
    assert listener.received and not target.received


def good_status(**changes: object) -> dict[str, Any]:
    return {
        "archive_id": ARCHIVE,
        "tenant_id": "tenant",
        "backup": {"active": False, "running": None},
        "disk": {"free": 1, "warn": 1, "min": 1},
        "certificate_expires": None,
        "settings_locked": False,
        **changes,
    }


def test_hostile_status(tmp_path: Path) -> None:
    listener = Listener(tmp_path, b"")
    client = client_module.WorkerClient(worker_at(listener))
    listener.answer = http(json.dumps(good_status()).encode())
    assert client.status().free == 1
    who = {"archive_id": ARCHIVE, "tenant_id": "tenant"}
    deep = b'{"a":' * 100_000 + b"1" + b"}" * 100_000
    for body in (
        b"",
        b"<html>",
        b"[]",
        b"null",
        deep,
        b'{"a": ' + b"9" * 10_000 + b"}",
        json.dumps(who).encode(),
        json.dumps(good_status(disk={"free": -1, "warn": 1, "min": 1})).encode(),
        json.dumps(good_status(disk={"free": 2**70, "warn": 1, "min": 1})).encode(),
        json.dumps(good_status(disk={"free": True, "warn": 1, "min": 1})).encode(),
        json.dumps(good_status(disk={"free": float("nan"), "warn": 1, "min": 1})).encode(),
        json.dumps(good_status(certificate_expires="0001-01-01T00:00:00+00:00")).encode(),
        json.dumps(good_status(certificate_expires="2026-01-01")).encode(),
        json.dumps(good_status(backup={"active": True, "running": {"id": "x"}})).encode(),
        json.dumps(good_status(backup=[])).encode(),
    ):
        listener.answer = http(body)
        assert problem_of(client.status) == NOT_UNDERSTOOD, body[:80]
    listener.answer = http(b"x", "200 OK", "Content-Encoding: gzip")
    assert problem_of(client.status) == NOT_UNDERSTOOD
    listener.answer = b"nonsense\r\n\r\n"
    assert problem_of(client.status) == NOT_REACHED


def test_endless_and_slow_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def endless() -> Iterator[bytes]:
        yield b"HTTP/1.1 200 OK\r\n\r\n"
        while True:
            yield b" " * 60_000

    def drops() -> Iterator[bytes]:
        yield b"HTTP/1.1 200 OK\r\n\r\n"
        while True:
            yield b" "
            time.sleep(0.05)

    monkeypatch.setattr(client_module, "MAX_ANSWER", 1_000_000)
    monkeypatch.setattr(client_module, "WHOLE_SECONDS", 0.5)
    listener = Listener(tmp_path, endless)
    client = client_module.WorkerClient(worker_at(listener))
    assert problem_of(client.status) == NOT_UNDERSTOOD
    listener.answer = drops
    started = time.monotonic()
    assert problem_of(client.status) == NOT_REACHED
    assert time.monotonic() - started < 3


def test_hostile_history(tmp_path: Path, copy: Copy, caplog: pytest.LogCaptureFixture) -> None:
    """Nothing of an answer that is wrong anywhere is stored, and nothing raises."""
    listener = Listener(tmp_path, b"")
    worker = worker_at(listener)
    attempt = {
        "number": 1,
        "id": 1,
        "started": "2026-12-25T00:00:00+00:00",
        "finished": None,
        "trigger": "<script>",
        "outcome": "ok",
        "parts": [],
        "messages": [["error", "../../etc"]],
    }

    def portion(**changes: object) -> dict[str, Any]:
        return {
            "history": "h",
            "last": 1,
            "more": False,
            "attempts": [attempt],
            "samples": [],
            "sign_ins": [],
            "unfinished": [],
            **changes,
        }

    def answer(found: dict[str, Any]) -> None:
        both = json.dumps(good_status() | found).encode()
        listener.answer = http(both)  # the same answer for the status and the history

    for wrong in (
        portion(attempts=[attempt | {"id": "1; DROP TABLE attempts"}]),
        portion(attempts=[attempt | {"outcome": "great"}]),
        portion(attempts=[attempt | {"message": "x" * 5000}]),
        portion(attempts=[attempt | {"message": "\ud800"}]),
        portion(attempts=[attempt | {"items": 2**64}]),
        portion(attempts=[attempt | {"started": "9999-12-31T23:59:59-12:00"}]),
        portion(attempts=[attempt | {"parts": [{"kind": "x"}]}]),
        portion(attempts=[attempt, attempt | {"messages": [["error"]]}]),
        portion(samples=[{"row": 1, "time": "2026-12-25T00:00:00+00:00", "permissions": "{"}]),
        portion(unfinished=[[1, "ok"]]),
        portion(history=5),
        portion(more=True),  # never ends without anything new
    ):
        answer(wrong)
        assert update(worker, copy, NOW) is None, wrong
        assert copy.contact().problem == NOT_UNDERSTOOD
        if not wrong["more"]:
            assert History(copy.folder).attempts() == []
    answer(portion())
    assert update(worker, copy, NOW) is not None
    assert History(copy.folder).attempts()[0].trigger == "<script>"
    assert "DROP TABLE" not in caplog.text


# --- the copy of the history


@pytest.fixture
def past(state: Path) -> Past:
    past = Past(state)
    past.now = NOW - timedelta(days=5)
    for n in range(7):
        past.now += timedelta(hours=1)
        past.attempt({"ana@example.com": n % 2, "biro@example.com": 0}, "ok")
        past.sign_in(None)
    return past


def test_copy_is_equal_and_only_the_new_is_sent(
    past: Past, state: Path, copy: Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []
    original = Copy.apply
    monkeypatch.setattr(
        Copy,
        "apply",
        lambda self, portion: asked.append(len(portion.attempts)) or original(self, portion),
    )
    with running_worker() as running:
        assert update(running.worker, copy, NOW)
        assert content(copy.folder) == content(state)
        past.attempt({"ana@example.com": 0})
        assert update(running.worker, copy, NOW)
        assert content(copy.folder) == content(state)
        assert update(running.worker, copy, NOW)
    assert asked == [7, 1, 0]


@pytest.mark.parametrize("point", range(5))
def test_interrupted_at_any_point(
    past: Past, state: Path, copy: Copy, monkeypatch: pytest.MonkeyPatch, point: int
) -> None:
    monkeypatch.setattr(reader_module, "PORTION", 2)
    calls = [0]
    original = copy_module._insert

    def fail(*args: Any) -> None:  # noqa: ANN401
        original(*args)
        calls[0] += 1
        if calls[0] == point * 3 + 2:  # in the middle of a portion
            raise KeyboardInterrupt

    with running_worker() as running:
        with monkeypatch.context() as patch:
            patch.setattr(copy_module, "_insert", fail)
            with pytest.raises(KeyboardInterrupt):
                update(running.worker, copy, NOW)
        assert update(running.worker, copy, NOW)
    assert content(copy.folder) == content(state)


def test_restored_and_damaged_history(past: Past, state: Path, copy: Copy, tmp_path: Path) -> None:
    recorder = Recorder(state)
    assert recorder.export(tmp_path / "old.sqlite")
    recorder.close()
    past.attempt({"new@example.com": 0})
    with running_worker() as running:
        assert update(running.worker, copy, NOW)
        for ending in ("", "-wal", "-shm"):
            (state / f"history.sqlite{ending}").unlink(missing_ok=True)
        (tmp_path / "old.sqlite").rename(state / "history.sqlite")
        assert update(running.worker, copy, NOW)
        assert content(copy.folder) == content(state)
        assert len(list(copy.folder.glob("history-*.sqlite"))) == 1  # the old copy is kept
        (copy.folder / "history.sqlite").write_bytes(b"x" * 5000)
        assert update(running.worker, copy, NOW)
        assert content(copy.folder) == content(state)


def test_history_restored_from_a_plain_copy(past: Past, state: Path, copy: Copy) -> None:
    """Such as the backup of a whole container: the same ID, but older than what was sent."""
    file = state / "history.sqlite"
    with closing(sqlite3.connect(file)) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    old = file.read_bytes()
    for name in ("lost-1", "lost-2", "lost-3"):
        past.attempt({f"{name}@example.com": 0})
    with running_worker() as running:
        assert update(running.worker, copy, NOW)
        for ending in ("-wal", "-shm"):
            (state / f"history.sqlite{ending}").unlink(missing_ok=True)
        file.write_bytes(old)
        assert update(running.worker, copy, NOW)
    assert content(copy.folder) == content(state)


def test_running_backup_in_the_copy(state: Path, copy: Copy) -> None:
    """What runs is what the worker says: process IDs mean nothing here."""
    recorder = Recorder(state)
    recorder.begin("scheduled")
    with running_worker() as running:
        assert update(running.worker, copy, NOW)
        found = History(copy.folder).running()
        assert found and (found.outcome, found.pid) == ("running", None)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("onpremvault.history.reader.process_identity", lambda pid: None)
            assert update(running.worker, copy, NOW)
        assert History(copy.folder).attempts()[0].outcome == "interrupted"
        assert update(running.worker, copy, NOW)
        assert History(copy.folder).attempts()[0].outcome == "running"
        recorder.finish(0, "ok")
        assert update(running.worker, copy, NOW)
        assert History(copy.folder).attempts()[0].outcome == "ok"


def test_file_of_the_copy_has_a_limit(past: Past, copy: Copy, monkeypatch: Any) -> None:  # noqa: ANN401
    with running_worker() as running:
        assert update(running.worker, copy, NOW)
        monkeypatch.setattr(copy_module, "MAX_PAGES", 1)
        past.attempt({f"{n}@example.com": 0 for n in range(3000)})
        assert update(running.worker, copy, NOW)
        assert not copy.contact().history_ok


# --- several workers


@contextmanager
def two_workers(tmp_path: Path) -> Iterator[tuple[Running, Running]]:
    """Two paired workers with different histories."""
    env = other_env(tmp_path / "second", SECOND)
    for folder, name in ((os.environ["OPV_STATE_DIR"], "first"), (env["OPV_STATE_DIR"], "second")):
        past = Past(Path(folder))
        past.now = datetime.now(UTC) - timedelta(minutes=5)
        past.attempt({f"{name}@example.com": 0})
    with (
        paired_worker(name="alpha") as first,
        running_worker(env, name="beta") as second,
    ):
        pair(second)
        yield first, second


def test_two_workers_are_never_mixed_up(tmp_path: Path) -> None:
    with two_workers(tmp_path) as (first, second):
        with serve_page() as url:
            page = browser.get(url, timeout=10).text
            assert "first@example.com" in page and "second@example.com" not in page
            assert "alpha" in page and "beta" in page
            page = browser.get(f"{url}/?worker={SECOND}", timeout=10).text
            assert "second@example.com" in page and "first@example.com" not in page
            assert f"/runs/1?worker={SECOND}" in page
            run = browser.get(f"{url}/runs/1?worker={SECOND}", timeout=10).text
            assert "second@example.com" in run and f"/history?worker={SECOND}" in run
            for path in ("/history", "/system", "/progress"):
                assert browser.get(f"{url}{path}?worker={SECOND}", timeout=10).status_code == 200

            # They exchange their addresses: neither is used, and nothing is shown as the other's.
            store = WorkerStore.from_env(os.environ)
            one, two = first.worker, second.worker
            swap = {"address": two.address, "port": two.port}
            store.save(replace(one, **swap))
            store.save(replace(two, address=one.address, port=one.port))
            page = browser.get(url, timeout=10).text
            assert OTHER_CERTIFICATE in page and "first@example.com" in page
            assert "second@example.com" not in page
            # Even with the certificate and token of the other one.
            store.save(replace(one, **swap, fingerprint=two.fingerprint, token=two.token))
            page = browser.get(url, timeout=10).text
            assert OTHER_WORKER in page and "second@example.com" not in page


def test_buttons_go_to_the_right_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pressed: list[str] = []
    monkeypatch.setattr(
        client_module.WorkerClient, "start", lambda self: pressed.append(self.worker.archive_id)
    )
    with two_workers(tmp_path), serve_page() as url:
        for worker, goes_to in ((SECOND, SECOND), (ARCHIVE, ARCHIVE)):
            answer = browser.post(
                f"{url}/start",
                data={"token": token(url), "worker": worker},
                headers={"Origin": url},
                allow_redirects=False,
                timeout=10,
            )
            assert answer.headers["location"] == f"/?notice=started&worker={goes_to}"
    assert pressed == [SECOND, ARCHIVE]


def test_slow_worker_does_not_delay_the_page(tmp_path: Path) -> None:
    def never() -> Iterator[bytes]:
        time.sleep(30)
        yield b""

    listener = Listener(tmp_path / "slow", never)
    slow = replace(worker_at(listener), archive_id=SECOND, name="slow")
    Past(Path(os.environ["OPV_STATE_DIR"])).attempt({"first@example.com": 0})
    with paired_worker(name="fast"):
        WorkerStore.from_env(os.environ).save(slow)
        fleet = Fleet(os.environ)
        started = time.monotonic()
        workers = fleet.workers()
        fleet.refresh(workers, wait=1.5)
        assert time.monotonic() - started < 3
        good = {worker.name: fleet.status(worker) is not None for worker in workers}
        assert good == {"fast": True, "slow": False}
        assert fleet.history(workers[0]).attempts()


# --- pages without a worker


def test_page_while_the_worker_is_off(state: Path) -> None:
    past = Past(state)
    past.now = datetime.now(UTC) - timedelta(minutes=5)
    past.attempt({"ana@example.com": 0})
    with serve_page() as url:
        page = browser.get(url, timeout=10)
        assert page.status_code == 503 and "opv worker-token | opv pair" in page.text
        with paired_worker() as running:
            assert "ana@example.com" in browser.get(url, timeout=10).text
        for path in ("/", "/history", "/runs/1", "/system"):
            page = browser.get(url + path, timeout=10)
            assert page.status_code == 200 and NOT_REACHED in page.text
            assert "What you see here is from" in page.text
        page = browser.get(url, timeout=10).text
        assert "ana@example.com" in page and "<button disabled>Run now" in page
        answer = browser.post(
            f"{url}/start", data={"token": token(url)}, headers={"Origin": url}, timeout=10
        )
        assert "Nothing was done" in answer.text
        assert running.worker.token not in page


# --- mails


@pytest.fixture
def mails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSmtp]:
    with FakeSmtp(tmp_path) as server:
        monkeypatch.setattr(smtp, "tls_context", server.context)
        MailStore.from_env(os.environ).save(
            SmtpSettings(
                *("127.0.0.1", server.port, "starttls", FakeSmtp.USER, "opv@example.com"),
                *(("ana@example.com",), "Office"),
            ),
            FakeSmtp.PASSWORD,
        )
        yield server


def notify(server: FakeSmtp, now: datetime, code: int = 0) -> list[str]:
    before = len(server.mails)
    assert run_notify(os.environ, lambda: now) == code
    return [f"{m['Subject']}\n{m.get_content()}" for m in server.mails[before:]]


def test_worker_that_is_off(mails: FakeSmtp, state: Path) -> None:
    past = Past(state)
    past.now = NOW
    past.attempt({"ana@example.com": 2}, "problem")
    with paired_worker():
        assert "ana@example.com, 2 errors" in notify(mails, NOW)[0]
    later = NOW + timedelta(minutes=10)
    assert notify(mails, later) == []
    assert notify(mails, later + timedelta(minutes=29)) == []
    (mail,) = notify(mails, later + timedelta(minutes=30))
    assert "The worker cannot be used since" in mail and NOT_REACHED in mail
    assert "olved" not in mail.replace("until it is solved", "")
    assert ARCHIVE not in mail
    assert notify(mails, later + timedelta(hours=40)) == []  # not also "overdue"
    past.now = NOW + timedelta(hours=41)
    past.attempt({"ana@example.com": 0})
    with paired_worker():
        (mail,) = notify(mails, NOW + timedelta(hours=41))
    assert "2 solved" in mail


def test_new_worker_is_not_overdue(tmp_path: Path) -> None:
    def shown() -> str:
        text = browser.get(f"{url}/?worker={SECOND}", timeout=20).text
        return " ".join(re.findall(r'<span class="status \w+">[^<]*', text))

    path = Path(os.environ["OPV_CONFIG_DIR"]) / f"workers/{SECOND}.json"
    env = other_env(tmp_path / "second", SECOND)
    with paired_worker(), running_worker(env, name="new") as second, serve_page() as url:
        pair(second)
        past = Past(Path(env["OPV_STATE_DIR"]))
        past.now = datetime.now(UTC)
        assert 'warning">No complete backup yet' in shown() and "critical" not in shown()

        data = json.loads(path.read_text())
        old = (past.now - timedelta(hours=27)).isoformat()
        path.write_text(json.dumps(data | {"added": old}))
        assert 'critical">Overdue' in shown() and "No backup has ended" in shown()
        with past.running({"ana@example.com"}):
            text = shown()
            assert 'warning">First backup, running' in text and "critical" not in text
            assert "The first backup is running" in text
        pair(second)  # again, as an upgrade can do
        assert json.loads(path.read_text())["added"] == old
        past.attempt({"ana@example.com": 0})
        assert "critical" not in shown() and "first" not in shown().lower()


def test_worker_of_an_earlier_version_has_a_date(tmp_path: Path) -> None:
    with running_worker() as worker:
        pair(worker)
    path = Path(os.environ["OPV_CONFIG_DIR"]) / f"workers/{ARCHIVE}.json"
    data = json.loads(path.read_text())
    del data["added"]
    path.write_text(json.dumps(data))
    os.utime(path, (NOW.timestamp(),) * 2)
    store = WorkerStore.from_env(os.environ)
    assert store.load()[0].added == NOW
    store.save(worker.worker)
    assert store.load()[0].added == NOW


def test_one_worker_does_not_hold_up_the_others(mails: FakeSmtp, tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with two_workers(tmp_path) as (_, second):
        assert notify(mails, now) == []
        past = Past(Path(second.env["OPV_STATE_DIR"]))
        past.now = now
        past.attempt({"second@example.com": 1}, "problem")
        WorkerStore.from_env(os.environ).save(replace(_.worker, fingerprint="0" * 64))
        (mail,) = notify(mails, now + timedelta(minutes=1))
        assert mail.startswith("[OnPremVault] Office, beta: 1 new problem\n")
        (mail,) = notify(mails, now + timedelta(minutes=32))
        assert mail.startswith("[OnPremVault] Office, alpha:") and OTHER_CERTIFICATE in mail


def test_mails_sent_before_there_were_workers(mails: FakeSmtp, state: Path) -> None:
    """After the upgrade, nothing is sent twice, and what is solved is reported."""
    past = Past(state)
    past.now = NOW
    past.attempt({"ana@example.com": 2}, "problem")
    key = f"errors:mailbox:{History(state).parts(1)[0].key}"
    old = {"since": (NOW - timedelta(days=9)).isoformat(), "checked": NOW.isoformat()}
    (state / "notify.json").write_text(json.dumps(old | {"sent": {key: "text", "space": "text"}}))
    with paired_worker() as running:
        running.env["OPV_DATA_DIR"] = ""  # nothing is known about the disk
        assert notify(mails, NOW) == []
        assert set(load_state(state).sent) == {f"{ARCHIVE}/{key}", f"{ARCHIVE}/space"}
        past.now += timedelta(hours=1)
        past.attempt({"ana@example.com": 0})
        assert "1 solved" in notify(mails, past.now)[0]


def test_first_full_backup_that_takes_long_is_no_problem(mails: FakeSmtp, state: Path) -> None:
    recorder = Recorder(state, clock=lambda: NOW)
    recorder.begin("admin")
    second = Recorder(state, clock=lambda: NOW + timedelta(hours=2))
    second.begin("scheduled")
    second.finish(0, "busy", "the first full backup is still running")
    with paired_worker():
        assert notify(mails, NOW + timedelta(hours=2)) == []
        third = Recorder(state, clock=lambda: NOW + timedelta(hours=3))
        third.begin("scheduled")
        third.finish(2, "failed", "too long", "busy")
        (mail,) = notify(mails, NOW + timedelta(hours=3))
    assert "another backup is still running" in mail


def test_no_mail_about_a_removed_worker(mails: FakeSmtp, tmp_path: Path, state: Path) -> None:
    with two_workers(tmp_path):
        assert notify(mails, NOW) == []
    later = NOW + timedelta(minutes=10)
    notify(mails, later)
    assert main(["unpair", SECOND.upper()]) == 0
    found = notify(mails, later + timedelta(minutes=40))
    assert len(found) == 1 and "beta" not in found[0]  # only the other one, which is off as well
    assert SECOND not in (state / "notify.json").read_text()


# --- the commands


def test_unpair(tmp_path: Path, state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with two_workers(tmp_path) as (first, second):
        assert main(["workers"]) == 0
        copies = state / "workers"
        folders = [Path(os.environ[name]) for name in ("OPV_CONFIG_DIR", "OPV_SECRETS_DIR")]
        assert main(["unpair", SECOND]) == 0
        assert not [path for folder in folders for path in folder.rglob(f"{SECOND}*")]
        assert (copies / SECOND).is_dir()  # in case it comes back
        with serve_page() as page:
            text = browser.get(f"{page}/", timeout=20).text
            assert "second@example.com" not in text and "first@example.com" in text
        assert main(["unpair", SECOND, "--forget-history"]) == 0  # again
        assert "not connected" in capsys.readouterr().out
        assert not (copies / SECOND).exists() and (copies / ARCHIVE).is_dir()
        assert main(["workers"]) == 0
        pair(second)
        assert main(["workers"]) == 0
    for wrong in ("../x", "x", ""):
        assert main(["unpair", wrong, "--forget-history"]) == 2
    assert (copies / ARCHIVE).is_dir()


def test_pair_and_workers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["workers"]) == 2
    with running_worker() as running:
        monkeypatch.setenv("OPV_WORKER_PORT", str(running.worker.port))
        assert main(["worker-token"]) == 0
        printed = capsys.readouterr()
        found = json.loads(printed.out)
        assert found["fingerprint"] == running.worker.fingerprint
        assert found["token"] not in printed.err
        monkeypatch.setattr("sys.stdin", io.StringIO(printed.out))
        assert main(["pair"]) == 0
        shown = capsys.readouterr()
        assert "Connected with" in shown.out and found["token"] not in shown.out + shown.err
        assert main(["workers"]) == 0
        assert capsys.readouterr().out.rstrip().endswith("OK")
        files = [*Path(os.environ["OPV_CONFIG_DIR"]).rglob(f"{ARCHIVE}.json")]
        assert [path.stat().st_mode & 0o777 for path in files] == [0o600] * 2
        assert sum(found["token"] in path.read_text() for path in files) == 1
        main(["worker-token"])  # not given to the admin
        assert main(["workers"]) == 1
        assert NOT_ACCEPTED in capsys.readouterr().out


@pytest.mark.parametrize(
    "change",
    [
        {"archive_id": "../../etc/passwd"},
        {"fingerprint": "x"},
        {"token": "short"},
        {"port": "443"},
        {"address": "example.com"},
        {"fingerprint": "0" * 64},  # nothing is stored if it does not work
        {"archive_id": SECOND},
    ],
)
def test_wrong_pairing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: dict[str, str]
) -> None:
    with running_worker() as running:
        worker = running.worker
        data = {
            name: getattr(worker, name)
            for name in ("archive_id", "tenant_id", "address", "port", "fingerprint", "token")
        }
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(data | change)))
        assert main(["pair"]) == 2
        assert "ERROR" in capsys.readouterr().err
    assert not list(Path(os.environ["OPV_CONFIG_DIR"]).glob("workers/*"))


def test_input_that_is_no_pairing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for text in ("", "{", "[]", "5"):
        monkeypatch.setattr("sys.stdin", io.StringIO(text))
        assert main(["pair"]) == 2
        assert "ERROR" in capsys.readouterr().err


def test_token_is_not_logged(caplog: pytest.LogCaptureFixture, copy: Copy) -> None:
    caplog.set_level(logging.DEBUG)
    with running_worker() as running:
        update(running.worker, copy, NOW)
        update(replace(running.worker, fingerprint="0" * 64), copy, NOW)
    assert running.worker.token not in caplog.text
    assert running.worker.token not in repr(running.worker)
    assert not any(running.worker.token.encode() in p.read_bytes() for p in copy.folder.iterdir())


def test_copy_is_a_normal_history_file(past: Past, copy: Copy) -> None:
    with running_worker() as running:
        update(running.worker, copy, NOW)
    with closing(sqlite3.connect(copy.folder / "history.sqlite")) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT count(*) FROM attempts").fetchone() == (7,)
