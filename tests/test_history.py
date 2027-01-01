"""Which attempts are recorded, and that recording never disturbs a backup."""

import gzip
import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from archive_tools import read_tree
from backup_tools import ALL, Setup, command_setup, grant, two_mailboxes
from fake_graph import Reply, graph_error
from fake_mailbox import FakeTenant

from onpremvault import backup_command
from onpremvault.backup import _Backup
from onpremvault.cli import main
from onpremvault.config import ConfigError, state_folder
from onpremvault.graph.auth import AuthError
from onpremvault.history import Attempt, History, PartKey, Recorder, public_text
from onpremvault.history import recorder as recorder_module
from onpremvault.processes import is_locked, process_identity, terminate
from onpremvault.storage import RunSummary, ScopeSummary
from onpremvault.storage.lock import WriterLock

DAY = timedelta(hours=24)
LIMIT = timedelta(hours=26)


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


def last(state: Path) -> Attempt:
    return History(state).attempts(limit=1)[0]


# --- attempts


def test_successful_backup(setup: Setup, state: Path) -> None:
    assert main(["backup", "--trigger", "scheduled"]) == 0
    attempt = last(state)
    assert (attempt.trigger, attempt.outcome, attempt.exit_code) == ("scheduled", "ok", 0)
    assert (attempt.items, attempt.size, attempt.added, attempt.errors) == (2, 3000, 2, 0)
    assert (setup.data / "runs" / str(attempt.run) / "run.json").exists()
    assert attempt.finished and attempt.finished >= attempt.started
    parts = {part.name: part for part in History(state).parts(attempt.id)}
    assert set(parts) == {"ana@example.com", "biro@example.com"}
    ana = parts["ana@example.com"]
    assert (ana.state, ana.complete, ana.items, ana.size, ana.added) == ("done", True, 1, 1500, 1)


def test_errors_and_missing_permission(
    setup: Setup, tenant: FakeTenant, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant.failures[r"messages/m1/\$value"] = graph_error(403, "ErrorAccessDenied")
    grant(monkeypatch, *(role for role in ALL if role != "Contacts.Read"))
    assert main(["backup"]) == 1
    attempt = last(state)
    assert (attempt.trigger, attempt.outcome, attempt.exit_code) == ("manual", "problem", 1)
    assert attempt.message == "1 errors, contacts skipped"
    assert [message.text for message in History(state).messages(attempt.id)] == [
        "contacts is skipped: Contacts.Read is not granted",
        "biro@example.com: 1 × HTTP 403 ErrorAccessDenied",
    ]
    assert not any(part.complete for part in History(state).parts(attempt.id))


@pytest.mark.parametrize("problem", ["disk", "archive ID", "setting", "sign-in", "crash"])
def test_failures_before_a_run(
    setup: Setup, state: Path, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    expected = {
        "disk": "the disk of the archive is missing",
        "archive ID": "the disk does not contain the expected archive",
        "setting": "the settings are not complete or not valid",
        "sign-in": "the sign-in to Microsoft 365 failed",
        "crash": "the reason is in the log on the server",
    }[problem]

    def fail(config: object) -> None:
        raise AuthError("Sign-in failed\ndetails") if problem == "sign-in" else KeyError("Tajna")

    if problem == "disk":
        setup.data.rename(setup.data.with_name("gone"))
    elif problem == "archive ID":
        monkeypatch.setenv("OPV_ARCHIVE_ID", "00000000-0000-4000-8000-000000000000")
    elif problem == "setting":
        monkeypatch.setenv("OPV_MAILBOXES", "")
    else:
        monkeypatch.setattr(backup_command, "sign_in", fail)
    if problem == "crash":
        with pytest.raises(KeyError):
            main(["backup"])
    else:
        assert main(["backup"]) == 2
    attempt = last(state)
    assert (attempt.outcome, attempt.exit_code, attempt.run) == ("failed", 2, None)
    assert attempt.message == expected


def test_second_backup_at_the_same_time(setup: Setup, state: Path) -> None:
    lock = WriterLock(setup.data / ".system" / "lock")
    assert not is_locked(setup.data / ".system" / "lock")
    lock.acquire()
    try:
        assert is_locked(setup.data / ".system" / "lock")
        assert main(["backup"]) == 2
    finally:
        lock.release()
    assert not is_locked(setup.data / ".system" / "lock")
    assert last(state).outcome == "busy"


def test_ctrl_c(setup: Setup, state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(*args: object, **more: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(_Backup, "run", interrupt)
    assert main(["backup"]) == 2
    assert (last(state).outcome, last(state).message) == ("stopped", "stopped by Ctrl+C")


def test_ended_process(state: Path) -> None:
    Recorder(state).begin("manual")
    assert last(state).outcome == "running"
    assert History(state).running() is not None
    with sqlite3.connect(state / "history.sqlite") as db:
        db.execute("UPDATE attempts SET process = 'an earlier process with this number'")
    assert last(state).outcome == "interrupted"
    assert History(state).running() is None


# --- processes


def test_terminate_only_the_right_process() -> None:
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as process:
        identity = process_identity(process.pid)
        assert identity
        assert not terminate(process.pid, identity + "0")
        assert process.poll() is None
        assert terminate(process.pid, identity)
        assert process.wait(10) == -signal.SIGTERM
        assert process_identity(process.pid) is None
        assert not terminate(process.pid, identity)


def test_sigterm_during_a_download(
    setup: Setup, tenant: FakeTenant, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloading, go_on = threading.Event(), threading.Event()

    def slowly() -> Iterator[bytes]:
        yield b"x" * 100_000
        downloading.set()
        go_on.wait(20)
        yield b"x" * 900_000

    tenant.failures[r"messages/m1/\$value"] = Reply(chunks=slowly, length=1_000_000)
    env = os.environ | {"FAKE_GRAPH": tenant.server.url}
    script = Path(__file__).with_name("backup_process.py")
    with subprocess.Popen(
        [sys.executable, str(script), "backup"], env=env, stderr=subprocess.PIPE
    ) as process:
        assert downloading.wait(20)
        attempt = History(state).running()
        assert attempt and attempt.pid == process.pid and attempt.process
        assert terminate(attempt.pid, attempt.process)
        go_on.set()
        assert process.wait(20) == 2
        assert process.stderr and b"Interrupted" in process.stderr.read()
    attempt = last(state)
    assert (attempt.outcome, attempt.message) == ("stopped", "stopped by SIGTERM")
    assert not list(setup.data.glob("runs/*/run.json"))

    tenant.failures.clear()
    assert main(["backup"]) == 0  # the next one recovers
    assert last(state).items == 2


# --- the state file never matters


@pytest.mark.parametrize("problem", ["damaged", "newer", "read-only", "inside", "relative", "full"])
def test_unusable_history(
    setup: Setup,
    state: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    problem: str,
) -> None:
    file = state / "history.sqlite"
    if problem == "damaged":
        file.write_bytes(b"not a database" * 1000)
    elif problem == "newer":
        Recorder(state).close()
        with sqlite3.connect(file) as db:
            db.execute("PRAGMA journal_mode = DELETE")
            db.execute("PRAGMA user_version = 99")
    elif problem == "read-only":
        state.chmod(0o500)
    elif problem == "inside":
        monkeypatch.setenv("OPV_STATE_DIR", str(setup.data / "state"))
    elif problem == "relative":
        monkeypatch.setenv("OPV_STATE_DIR", "state")
    else:
        Recorder(state).close()
        with sqlite3.connect(file) as db:
            for table, event in (
                ("attempts", "UPDATE"),
                ("results", "INSERT"),
                ("samples", "INSERT"),
            ):
                db.execute(
                    f"CREATE TRIGGER full_{table} BEFORE {event} ON {table}"
                    " BEGIN SELECT RAISE(FAIL, 'database or disk is full'); END"
                )
    before = file.read_bytes() if file.exists() else None
    try:
        assert main(["backup"]) == 0
    finally:
        state.chmod(0o700)
    assert len(list(setup.data.glob("runs/*/run.json"))) == 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("recorded" in r.message or "cannot be written" in r.message for r in warnings)
    assert not (setup.data / "state").exists()
    if problem in ("damaged", "newer"):
        assert file.read_bytes() == before


def test_state_folder(tmp_path: Path) -> None:
    assert state_folder({"XDG_STATE_HOME": "/x"}) == Path("/x/onpremvault")
    assert state_folder({}) == Path.home() / ".local/state/onpremvault"
    (tmp_path / "link").symlink_to(tmp_path / "data")
    for inside in ("data", "data/state", "link/state"):
        env = {"OPV_DATA_DIR": str(tmp_path / "data"), "OPV_STATE_DIR": str(tmp_path / inside)}
        with pytest.raises(ConfigError, match="must not be inside"):
            state_folder(env)
    assert state_folder(
        {"OPV_DATA_DIR": str(tmp_path / "data"), "OPV_STATE_DIR": str(tmp_path / "data2")}
    )


def test_permissions_of_the_file(state: Path) -> None:
    folder = state / "new"
    Recorder(folder).close()
    assert folder.stat().st_mode & 0o777 == 0o700
    assert (folder / "history.sqlite").stat().st_mode & 0o777 == 0o600


# --- the copy in the archive


def test_copies_in_the_archive(setup: Setup, state: Path, tmp_path: Path) -> None:
    for _ in range(9):
        assert main(["backup"]) == 0
    folder = setup.data / ".system/history"
    runs = sorted(path.name for path in (setup.data / "runs").iterdir())
    assert {path.name for path in folder.iterdir()} == {
        f"history-{run}.sqlite.gz" for run in runs[-7:]
    }

    restored = tmp_path / "restored"
    restored.mkdir()
    (restored / "history.sqlite").write_bytes(
        gzip.decompress((folder / f"history-{runs[-1]}.sqlite.gz").read_bytes())
    )
    assert History(restored).attempts() == History(state).attempts()  # with the last result
    assert not (state / "copy.tmp").exists()


def test_failing_copy(
    setup: Setup, state: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (setup.data / ".system/history").write_text("in the way")
    assert main(["backup"]) == 0
    assert last(state).outcome == "ok"
    assert "the history was not copied" in caplog.text
    assert "the history was not copied" in History(state).messages(last(state).id)[-1].text


def test_archive_without_history(setup: Setup, state: Path) -> None:
    """A lost history gets the totals of all runs again from the index."""
    for _ in range(2):
        assert main(["backup"]) == 0
    before = [(a.run, a.items, a.added, a.outcome) for a in History(state).attempts()]
    (state / "history.sqlite").unlink()
    assert main(["backup"]) == 0
    attempts = History(state).attempts()
    assert [(a.run, a.items, a.added, a.outcome) for a in attempts[1:]] == before
    assert [a.trigger for a in attempts] == ["manual", "unknown", "unknown"]
    assert main(["backup"]) == 0
    assert History(state).count() == 4  # nothing is imported twice


def test_attempt_that_ended_after_its_run(setup: Setup, state: Path) -> None:
    assert main(["backup"]) == 0
    with sqlite3.connect(state / "history.sqlite") as db:
        db.execute("UPDATE attempts SET outcome = NULL, items = NULL, process = 'gone'")
    assert last(state).outcome == "interrupted"
    assert main(["backup"]) == 0
    first = History(state).attempts()[1]
    assert (first.outcome, first.items) == ("ok", 2)
    assert "the run was complete" in first.message


def test_numbers_of_an_older_version_are_corrected(setup: Setup, state: Path) -> None:
    """It counted .ics and .vcf files as items, and imported runs without their size."""
    for _ in range(3):
        assert main(["backup"]) == 0
    right = [(a.items, a.size, a.added, a.outcome) for a in History(state).attempts()]
    with sqlite3.connect(state / "history.sqlite") as db:
        db.execute("DELETE FROM results WHERE attempt = 1")
        db.execute("UPDATE attempts SET trigger = 'unknown', size = NULL WHERE id = 1")
        db.execute("UPDATE attempts SET items = 99, added = 99")
    assert main(["backup"]) == 0
    attempts = History(state).attempts()[1:]
    assert [(a.items, a.size, a.added, a.outcome) for a in attempts] == right


def test_file_from_before_a_column(setup: Setup, state: Path) -> None:
    """It can be read as it is, and the next backup adds the column."""
    assert main(["backup"]) == 0
    with sqlite3.connect(state / "history.sqlite") as db:
        db.execute("ALTER TABLE results DROP COLUMN unhashed")
    history = History(state)
    assert [(part.items, part.unhashed) for part in history.parts(1)] == [(1, None)] * 2
    now = datetime.now(UTC)
    assert {status.level for status in history.statuses(now, LIMIT)} == {"good"}
    assert main(["backup"]) == 0
    assert [(part.items, part.unhashed) for part in history.parts(1)] == [(1, None)] * 2
    assert [(part.items, part.unhashed) for part in history.parts(2)] == [(1, 0)] * 2


# What the version before M7 writes; it must still work after a rollback.
OLD_WRITES = """
INSERT INTO attempts (started, trigger, pid, process)
    VALUES ('2099-01-01T00:00:00+00:00', 'x', 1, 'y');
UPDATE attempts SET finished = '2099-01-01T00:01:00+00:00', exit_code = 0, outcome = 'ok',
    message = '' WHERE trigger = 'x';
INSERT INTO messages VALUES (1, 'note', 'old');
INSERT INTO samples VALUES ('2099-01-01T00:00:00+00:00', 'backup', 5, 5, 'd', NULL, NULL);
"""


def test_file_works_with_the_version_before_and_after(setup: Setup, state: Path) -> None:
    assert main(["backup"]) == 0
    with sqlite3.connect(state / "history.sqlite") as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        db.executescript(OLD_WRITES)
    history = History(state)
    assert (last(state).trigger, last(state).cause, history.system().values["free"]) == (
        "x",
        None,
        5,
    )

    with sqlite3.connect(state / "history.sqlite") as db:  # a file of that version
        db.execute("ALTER TABLE attempts DROP COLUMN cause")
        db.execute("DROP TABLE sign_ins")
    assert last(state).cause is None and history.sign_in() is None
    assert main(["backup"]) == 0
    sign_in = history.sign_in()
    assert sign_in and sign_in.cause is None


# --- the system


def test_system_values(setup: Setup, state: Path, tenant: FakeTenant) -> None:
    assert main(["backup"]) == 0
    tenant.mailboxes["u0"].add("m9", "in0", mime=b"y" * 500)
    assert main(["backup"]) == 0
    values = History(state).system().values
    assert (
        values["archive_size"]
        == 3500
        == sum(path.stat().st_size for path in (setup.data / "store").rglob("*") if path.is_file())
    )
    assert values["free"] > 0
    assert "mounted at" in values["disk"]
    assert {p.permission: p.state for p in values["permissions"]} == {
        "Mail.Read": "granted",
        "Calendars.Read": "granted",
        "Contacts.Read": "granted",
        "User.Read.All": "granted",
        "Sites.Read.All": "not needed",
    }
    since = datetime.now(UTC) - DAY
    assert [size for _, size in History(state).series("archive_size", since)] == [3000, 3500]


def test_progress(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recorder_module, "PROGRESS_SECONDS", 0.01)
    recorder, part = Recorder(state), PartKey("mailbox", "u")
    recorder.begin("manual")
    recorder.run_started("r", {part: "ana@example.com"})
    seen = threading.Event()
    calls = 0

    def progress() -> dict[PartKey, tuple[int, int]]:
        nonlocal calls
        calls += 1
        if calls > 3:
            seen.set()
        return {part: (min(calls, 2), 50)}

    with recorder.following(progress):
        assert seen.wait(5)
    found = History(state).parts(last(state).id)[0]
    assert (found.state, found.stored, found.stored_size) == ("waiting", 2, 50)


# --- the state of every mailbox and site


class Past:
    """Records made-up attempts at any time."""

    def __init__(self, state: Path) -> None:
        self.now = datetime(2026, 12, 1, tzinfo=UTC)
        self.state = state

    def attempt(
        self, errors: dict[str, int] | None = None, outcome: str = "ok", **options: str | bool
    ) -> None:
        recorder = Recorder(self.state, clock=lambda: self.now)
        recorder.begin("scheduled")
        if errors is not None:
            parts = {PartKey("mailbox", name): name for name in errors}
            recorder.coverage(mailboxes=options.get("mailboxes", "complete"), sites="off")
            causes = {
                part: cause
                for cause in ("locked", "departed")
                for part in parts
                if part.key in str(options.get(cause))
            }
            departed = {part for part, cause in causes.items() if cause == "departed"}
            recorder.run_started(f"{self.now:%Y-%m-%d_%H%M}", parts, departed)
            if outcome in ("ok", "problem", "failed"):
                recorder.results(
                    RunSummary("run", 1, 0, 0, 0, sum(errors.values())),
                    {part: (part.key, ScopeSummary(1, 5), errors[part.key]) for part in parts},
                    {"mailbox"} if options.get("skipped") else set(),
                    causes,
                )
        recorder.finish(0, outcome, cause=options.get("cause"))
        recorder.close()

    @contextmanager
    def running(self, names: set[str]) -> Iterator[None]:
        """Record a backup that is still running."""
        recorder = Recorder(self.state, clock=lambda: self.now)
        recorder.begin("scheduled")
        recorder.coverage(mailboxes="complete", sites="off")
        parts = {PartKey("mailbox", name): name for name in names}
        recorder.run_started(f"{self.now:%Y-%m-%d_%H%M}", parts)
        try:
            yield
        finally:
            recorder.finish(2, "stopped")
            recorder.close()

    def sign_in(self, cause: str | None) -> None:
        recorder = Recorder(self.state, clock=lambda: self.now)
        recorder.sign_in("check", cause)
        recorder.close()

    def levels(self, **later: float) -> dict[str, tuple[str, str]]:
        now = self.now + timedelta(**later)
        return {s.name: (s.level, s.text) for s in History(self.state).statuses(now, LIMIT)}


@pytest.fixture
def past(state: Path) -> Past:
    return Past(state)


def test_overdue_after_the_limit(past: Past) -> None:
    past.attempt({"ana": 0})
    assert past.levels(hours=26) == {"ana": ("good", "OK")}
    assert past.levels(hours=26, seconds=1) == {"ana": ("critical", "Overdue")}


def test_one_failing_mailbox(past: Past) -> None:
    past.attempt({"ana": 0, "biro": 0})
    past.now += timedelta(hours=20)
    past.attempt({"ana": 0, "biro": 3}, "problem")
    assert past.levels(hours=1) == {"ana": ("good", "OK"), "biro": ("warning", "Errors")}
    assert past.levels(hours=7) == {"ana": ("good", "OK"), "biro": ("critical", "Overdue")}


def test_never_successful(past: Past) -> None:
    past.attempt({"ana": 1}, "problem")
    assert past.levels(hours=1) == {"ana": ("warning", "Errors")}
    assert past.levels(hours=27) == {"ana": ("critical", "Never succeeded")}


def test_first_backup_is_never_overdue(past: Past) -> None:
    history = History(past.state)
    past.attempt({"ana": 0}, "stopped")
    assert not history.is_first_backup()
    past.now += timedelta(hours=1)
    with past.running({"ana"}):
        assert history.is_first_backup()
        assert past.levels(hours=99) == {"ana": ("warning", "Running")}
    past.now += timedelta(hours=1)
    past.attempt({"ana": 1}, "problem")
    past.now += timedelta(hours=1)
    with past.running({"ana"}):
        assert not history.is_first_backup()  # it had its chance
        assert past.levels(hours=99) == {"ana": ("critical", "Never succeeded")}


def test_unfinished_and_failed_attempts(past: Past) -> None:
    past.attempt({"ana": 0})
    past.now += timedelta(hours=1)
    past.attempt({"ana": 0}, "stopped")
    assert past.levels() == {"ana": ("warning", "Not finished")}
    past.now += timedelta(hours=1)
    past.attempt(None, "failed")
    assert past.levels(hours=25) == {"ana": ("critical", "Overdue")}


def test_crash_after_the_results_is_no_success(past: Past) -> None:
    past.attempt({"ana": 0}, "failed")
    assert past.levels(hours=1) == {"ana": ("warning", "Not finished")}
    assert past.levels(hours=27) == {"ana": ("critical", "Never succeeded")}


def test_missing_permission_is_no_success(past: Past) -> None:
    past.attempt({"ana": 0}, "problem", skipped=True)
    assert past.levels() == {"ana": ("warning", "Incomplete")}
    assert past.levels(hours=27) == {"ana": ("critical", "Never succeeded")}


def test_no_longer_selected(past: Past) -> None:
    past.attempt({"ana": 0, "biro": 0})
    past.now += DAY
    past.attempt({"ana": 0})
    assert past.levels(hours=20) == {"ana": ("good", "OK"), "biro": ("off", "Not selected")}


def test_not_found_is_not_the_same_as_not_selected(past: Past) -> None:
    past.attempt({"ana": 0, "biro": 0})
    past.now += DAY
    past.attempt({"ana": 0}, "problem", mailboxes="incomplete")
    assert past.levels(hours=20) == {"ana": ("good", "OK"), "biro": ("critical", "Overdue")}


def test_kind_that_is_switched_off(setup: Setup, state: Path) -> None:
    assert main(["backup"]) == 0
    recorder = Recorder(state)
    recorder.begin("manual")
    recorder.coverage(mailboxes="off", sites="complete")
    recorder.finish(0, "ok")
    statuses = History(state).statuses(datetime.now(UTC) + 3 * DAY, LIMIT)
    assert {status.level for status in statuses} == {"off"}


# --- texts


def test_public_text() -> None:
    assert public_text("refusing to replace /data/store/mail/a/Tajna.eml") == (
        "refusing to replace /data/store/..."
    )
    assert public_text("one\nTajna") == "one"
    assert len(public_text("x" * 1000)) == 300
    assert public_text("") == ""


def test_check_is_recorded(setup: Setup, state: Path) -> None:
    before = read_tree(setup.data)
    main(["check"])  # the certificate is only a placeholder
    values = History(state).system().values
    assert values["free"] > 0
    assert read_tree(setup.data) == before
    assert json.loads(before[".system/install.json"])
