"""A scheduled backup waits for another one, and nobody can use this to stop the schedule."""

import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from backup_tools import Setup, command_setup, two_mailboxes
from fake_mailbox import FakeTenant

from onpremvault import waiting
from onpremvault.cli import main
from onpremvault.history import Attempt, History, Recorder
from onpremvault.managed import change_settings
from onpremvault.storage.lock import WriterLock


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    with two_mailboxes() as tenant:
        yield tenant


@pytest.fixture
def setup(tmp_path: Path, tenant: FakeTenant, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    with command_setup(tmp_path, tenant, monkeypatch) as setup:
        setup.create()
        yield setup


@pytest.fixture
def state() -> Path:
    return Path(os.environ["OPV_STATE_DIR"])


class Other:
    """Another backup: a real process with its line in the history, which holds the lock."""

    def __init__(self, setup: Setup, state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.process = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        with monkeypatch.context() as patch:
            patch.setattr("onpremvault.history.recorder.os.getpid", lambda: self.process.pid)
            self.recorder = Recorder(state)
            self.recorder.begin("admin")
        self.lock = WriterLock(setup.data / ".system" / "lock")
        self.lock.acquire()

    def end(self, outcome: str) -> None:
        self.recorder.finish(0, outcome)
        self.recorder.close()
        self.lock.release()
        self.process.kill()
        self.process.communicate()


@pytest.fixture
def other(setup: Setup, state: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Other]:
    other = Other(setup, state, monkeypatch)
    yield other
    other.lock.release()
    other.process.kill()
    other.process.communicate()


class Time:
    """Time that passes only while somebody waits; something may happen then."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 0.0
        self.events: list[tuple[float, Callable[[], object]]] = []
        original = waiting.Waiting
        monkeypatch.setattr(
            "onpremvault.backup_command.Waiting",
            lambda *args: original(*args, clock=lambda: self.now, sleep=self.sleep),
        )

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        while self.events and self.events[0][0] <= self.now:
            self.events.pop(0)[1]()


@pytest.fixture
def time(monkeypatch: pytest.MonkeyPatch) -> Time:
    return Time(monkeypatch)


def last(state: Path) -> Attempt:
    return History(state).attempts(limit=1)[0]


def scheduled() -> int:
    return main(["backup", "--trigger", "scheduled"])


def test_nobody_in_the_way(setup: Setup, state: Path, time: Time) -> None:
    assert scheduled() == 0
    assert time.now == 0 and last(state).outcome == "ok"


def test_other_one_was_complete(setup: Setup, state: Path, time: Time, other: Other) -> None:
    time.events = [(600, lambda: other.end("ok"))]
    assert scheduled() == 0
    assert last(state).outcome == "busy" and "not needed" in last(state).message
    assert not list(setup.data.glob("runs/*"))


@pytest.mark.parametrize("outcome", ["stopped", "failed", "problem"])
def test_other_one_was_not_complete(
    setup: Setup, state: Path, time: Time, other: Other, outcome: str
) -> None:
    time.events = [(3600, lambda: other.end(outcome))]
    assert scheduled() == 0
    assert last(state).outcome == "ok" and len(list(setup.data.glob("runs/*/run.json"))) == 1


def test_other_one_had_other_settings(setup: Setup, state: Path, time: Time, other: Other) -> None:
    """Otherwise a backup of one mailbox could take the place of the scheduled one."""
    change_settings(os.environ, {"mailboxes": ["ana@example.com"]}, by="x")
    time.events = [(60, lambda: other.end("ok"))]
    assert scheduled() == 0
    assert last(state).outcome == "ok"


def finished_run(setup: Setup) -> None:
    folder = setup.data / "runs" / "2026-01-01_0000"
    folder.mkdir(parents=True)
    (folder / "run.json").write_text("{}")


@pytest.mark.parametrize("first", [True, False])
def test_too_long(
    setup: Setup,
    state: Path,
    time: Time,
    other: Other,
    first: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """For the first full backup this is only information."""
    if not first:
        finished_run(setup)
    assert scheduled() == (0 if first else 2)
    assert time.now == 7200
    attempt = last(state)
    if first:
        assert (attempt.outcome, attempt.cause) == ("busy", None)
        assert "the first full backup" in attempt.message
    else:
        assert (attempt.outcome, attempt.cause) == ("failed", "busy")
    assert other.process.poll() is None  # not disturbed


def test_limit_is_a_setting(
    setup: Setup, state: Path, time: Time, other: Other, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPV_BACKUP_WAIT_MINUTES", "3")
    scheduled()
    assert time.now == 180 and "after 3 minutes" in last(state).message


def test_wrong_limit_does_not_prevent_the_backup(
    setup: Setup, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPV_BACKUP_WAIT_MINUTES", "soon")
    assert scheduled() == 0 and last(state).outcome == "ok"


def test_waits_for_other_commands(setup: Setup, state: Path, time: Time) -> None:
    lock = WriterLock(setup.data / ".system" / "lock")  # such as opv reindex
    lock.acquire()
    time.events = [(300, lock.release)]
    assert scheduled() == 0
    assert last(state).outcome == "ok" and time.now == 300


def test_lock_that_cannot_be_seen(
    setup: Setup, state: Path, time: Time, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some network filesystems do not list their locks."""
    monkeypatch.setattr(waiting, "is_locked", lambda path: False)
    lock = WriterLock(setup.data / ".system" / "lock")
    lock.acquire()
    time.events = [(150, lock.release)]
    assert scheduled() == 0
    assert last(state).outcome == "ok" and time.now == 180


def test_others_do_not_wait(setup: Setup, state: Path, time: Time, other: Other) -> None:
    for trigger in ("manual", "admin"):
        assert main(["backup", "--trigger", trigger]) == 2
        assert last(state).outcome == "busy"
    assert time.now == 0


def test_stopped_while_waiting(setup: Setup, state: Path, time: Time, other: Other) -> None:
    def stop() -> None:
        raise KeyboardInterrupt

    time.events = [(60, stop)]
    assert scheduled() == 2
    assert last(state).outcome == "stopped"


def test_starting_and_stopping_all_the_time(
    setup: Setup, state: Path, time: Time, other: Other, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Several incomplete backups one after the other: the scheduled one still runs."""
    others = [other]

    def again() -> None:
        others[-1].end("stopped")
        if len(others) < 4:
            others.append(Other(setup, state, monkeypatch))

    time.events = [(n * 60, again) for n in range(1, 5)]
    assert scheduled() == 0
    assert last(state).outcome != "busy"
    outcomes = {attempt.trigger: attempt.outcome for attempt in History(state).attempts()}
    assert outcomes["scheduled"] == "ok"


def test_time_of_change(setup: Setup) -> None:
    from onpremvault.managed import changed_at

    assert changed_at(os.environ) is None
    change_settings(os.environ, {"mailboxes": ["ana@example.com"]}, by="x")
    found = changed_at(os.environ)
    assert found and timedelta() <= datetime.now(UTC) - found < timedelta(minutes=1)
