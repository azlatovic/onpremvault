"""``opv notify``: which problems cause a mail, and that each causes only one."""

import json
import logging
import os
import shutil
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from archive_tools import Clock, open_archive
from certs import write_certificate
from fake_smtp import FakeSmtp
from test_history import Past
from web_tools import browser, serve
from worker_tools import paired_worker

from onpremvault.cli import main
from onpremvault.history.recorder import Recorder
from onpremvault.notify import smtp
from onpremvault.notify.command import run_notify
from onpremvault.notify.settings import MailStore, SmtpSettings
from onpremvault.notify.state import load_state, only_one

GIGABYTE = 1 << 30


class World:
    """An archive, its history, and a mail server; ``notify`` returns the mails it caused."""

    def __init__(self, tmp_path: Path, server: FakeSmtp, monkeypatch: pytest.MonkeyPatch) -> None:
        self.server = server
        self.state = Path(os.environ["OPV_STATE_DIR"])
        self.past = Past(self.state)
        self.data = tmp_path / "data"
        self.data.mkdir()
        self.free = 500 * GIGABYTE
        self.monkeypatch = monkeypatch
        open_archive(self.data, tmp_path / "index").close()
        marker = json.loads((self.data / ".system/install.json").read_text())
        for name, value in {
            "OPV_DATA_DIR": str(self.data),
            "OPV_INDEX_DIR": str(tmp_path / "index"),
            "OPV_ARCHIVE_ID": marker["archive_id"],
            "OPV_ALLOW_UNMOUNTED": "1",
            "OPV_CERT_FILE": "",
            "OPV_FREE_WARN": "50G",
        }.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=self.free))
        self.store = MailStore.from_env(os.environ)
        self.settings = SmtpSettings(
            *("127.0.0.1", server.port, "starttls", FakeSmtp.USER, "opv@example.com"),
            ("ana@example.com",),
        )
        self.store.save(self.settings, FakeSmtp.PASSWORD)

    def notify(self, exit_code: int = 0, **later: float) -> list[str]:
        self.past.now += timedelta(**later)
        before = len(self.server.mails)
        assert run_notify(os.environ, lambda: self.past.now) == exit_code
        return [f"{m['Subject']}\n{m.get_content()}" for m in self.server.mails[before:]]

    def one(self, **later: float) -> str:
        (mail,) = self.notify(**later)
        return mail


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    with FakeSmtp(tmp_path) as server:
        monkeypatch.setattr(smtp, "tls_context", server.context)
        world = World(tmp_path, server, monkeypatch)
        with paired_worker():
            yield world


def test_one_mail_per_problem_and_one_when_solved(world: World) -> None:
    world.past.attempt({"ana@example.com": 0})
    assert world.notify() == []
    world.past.attempt({"ana@example.com": 3, "biro@example.com": 0}, "problem")
    mail = world.one(minutes=10)
    assert "1 new problem\n" in mail and "ana@example.com, 3 errors" in mail
    assert "biro" not in mail
    for _ in range(5):
        world.past.now += timedelta(hours=1)
        world.past.attempt({"ana@example.com": 7, "biro@example.com": 0}, "problem")
        assert world.notify() == []
    world.past.now += timedelta(hours=1)
    world.past.attempt({"ana@example.com": 0, "biro@example.com": 1}, "problem")
    mail = world.one()  # another mailbox is another problem
    assert "1 new problem, 1 solved" in mail and "biro@example.com, 1 errors" in mail
    world.past.now += timedelta(hours=1)
    world.past.attempt({"ana@example.com": 0, "biro@example.com": 0})
    assert "1 solved" in world.one()
    assert world.notify() == []
    world.past.now += timedelta(hours=1)
    world.past.attempt({"ana@example.com": 1, "biro@example.com": 0}, "problem")
    assert "1 new problem" in world.one()  # came back


def test_failed_backup(world: World) -> None:
    world.past.attempt({"ana@example.com": 0})
    world.past.now += timedelta(hours=1)
    world.past.attempt(None, "failed")
    assert "failed (exit code 0)" in world.one()
    for outcome in ("stopped", "busy"):  # neither a new problem nor a solution
        world.past.now += timedelta(minutes=10)
        world.past.attempt(None, outcome)
        assert world.notify() == []
    world.past.now += timedelta(minutes=10)
    world.past.attempt({"ana@example.com": 0})
    assert "Solved" in world.one()


def test_stopped_or_busy_is_no_problem(world: World) -> None:
    for outcome in ("stopped", "busy"):
        world.past.attempt(None, outcome)
        assert world.notify(minutes=1) == []


def test_interrupted_and_running(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder(world.state, clock=lambda: world.past.now)
    recorder.begin("scheduled")
    assert world.notify(minutes=1) == []  # still running
    monkeypatch.setattr("onpremvault.history.reader.process_identity", lambda pid: None)
    assert "was interrupted" in world.one(minutes=1)
    recorder.close()


def test_no_mail_during_the_first_backup(world: World) -> None:
    assert world.notify() == []
    with world.past.running({"ana@example.com"}):
        assert world.notify(hours=27) == world.notify(hours=48) == []
    mail = world.one(minutes=5)  # it was stopped, and there still is no backup
    assert "No successful backup for more than 26 hours: ana@example.com" in mail
    with world.past.running({"ana@example.com"}):
        assert world.notify(hours=1) == []  # neither solved nor new
    world.past.attempt({"ana@example.com": 0})
    assert "1 solved" in world.one(minutes=5)


def test_failure_keeps_older_errors(world: World) -> None:
    world.past.attempt({"ana@example.com": 1}, "problem")
    world.one()
    world.past.now += timedelta(hours=1)
    world.past.attempt(None, "failed")
    mail = world.one()
    assert "1 new problem\n" in mail and "still open: 1" in mail


def test_problem_without_a_name(world: World) -> None:
    world.past.attempt({"ana@example.com": 0}, "problem")
    assert "ended with a problem" in world.one()


def test_refused_sign_in_is_one_problem(world: World) -> None:
    """The regular check and the backup both find it, in any order."""
    world.past.attempt({"ana@example.com": 0})
    world.past.sign_in("sign-in")
    mail = world.one(minutes=1)
    assert "1 new problem\n" in mail
    assert "The sign-in to Microsoft 365 failed (checked" in mail and "Backups cannot run" in mail
    world.past.now += timedelta(hours=1)
    world.past.sign_in("sign-in")
    world.past.attempt(None, "failed", cause="sign-in")
    assert world.notify() == []
    world.past.sign_in("network")  # not solved, and not another problem
    assert world.notify(minutes=1) == []
    world.past.sign_in(None)
    assert world.notify(minutes=1) == []  # there is still no backup
    world.past.now += timedelta(hours=1)
    world.past.sign_in(None)
    world.past.attempt({"ana@example.com": 0})
    assert "1 solved" in world.one()


def test_failed_check_without_a_failed_backup(world: World) -> None:
    world.past.attempt({"ana@example.com": 0})
    world.past.sign_in("network")
    assert "could not be reached" in world.one(minutes=1)
    world.past.now += timedelta(hours=6)
    world.past.sign_in(None)
    assert "1 solved" in world.one()


@pytest.mark.parametrize(
    ("cause", "text"),
    [
        ("sign-in", "the sign-in to Microsoft 365 failed"),
        ("certificate", "the certificate or its key cannot be used"),
        ("disk-missing", "the disk of the archive is missing"),
        ("disk-full", "the disk of the archive is full"),
        ("wrong-archive", "the disk does not contain the expected archive"),
    ],
)
def test_mail_says_what_kind_of_problem(world: World, cause: str, text: str) -> None:
    world.past.attempt(None, "failed", cause=cause)
    mail = world.one()
    assert "1 new problem\n" in mail and f"failed (exit code 0): {text}" in mail


def test_missing_permission(world: World) -> None:
    """It makes every mailbox incomplete, but is one problem."""
    world.past.sign_in("permission")
    names = {"ana@example.com": 0, "biro@example.com": 0}
    world.past.attempt(names, "problem", skipped=True, cause="permission")
    mail = world.one()
    assert "1 new problem\n" in mail and "A permission in Microsoft 365 is missing" in mail
    world.past.sign_in("sign-in")  # nobody knows the permissions now
    assert "1 new problem\n" in world.one(minutes=1)
    world.past.now += timedelta(hours=1)
    world.past.sign_in(None)
    world.past.attempt(names)
    assert "2 solved" in world.one()


def test_errors_beside_a_missing_permission(world: World) -> None:
    world.past.sign_in("permission")
    names = {"ana@example.com": 2, "biro@example.com": 0}
    world.past.attempt(names, "problem", skipped=True, cause="permission")
    mail = world.one()
    assert "2 new problems" in mail and "ana@example.com, 2 errors" in mail and "biro" not in mail


def test_label_and_no_names(world: World) -> None:
    names = {f"user{n}@example.com": 1 for n in range(3)}
    world.past.attempt(names, "problem")
    settings = replace(world.settings, label="Client Čakovec")
    world.store.save(settings, "")
    mail = world.one()
    assert mail.startswith("[OnPremVault] Client Čakovec: 3 new problems\n")
    assert "\nOnPremVault: Client Čakovec\r\n" in mail and "user2@example.com, 1 errors" in mail

    # Also the problems that were sent with names are solved without them.
    world.store.save(replace(settings, names=False), "")
    world.past.now += timedelta(hours=1)
    world.past.attempt({name: 0 for name in names} | {"x@example.com": 1}, "problem")
    mail = world.one()
    assert "1 new problem, 3 solved" in mail and "example.com" not in mail
    assert "- 1 mailbox: errors" in mail and "- 3 mailboxes: errors" in mail
    mail = world.one(hours=27)
    assert "- 4 mailboxes: no successful backup for too long" in mail
    assert "example.com" not in mail


def test_overdue(world: World) -> None:
    world.past.attempt({"ana@example.com": 0, "biro@example.com": 0})
    assert world.notify(hours=26) == []
    mail = world.one(minutes=1)
    assert "2 new problems" in mail and mail.count("more than 26 hours") == 2
    assert world.notify(hours=24) == []
    world.monkeypatch.setenv("OPV_STATUS_MAX_AGE_HOURS", "100")
    assert "2 solved" in world.one()


def test_backup_that_never_ran(world: World) -> None:
    assert world.notify() == []
    assert world.notify(hours=26) == []
    assert "no successful backup for more than 26 hours" in world.one(minutes=1)
    world.past.attempt({"ana@example.com": 0})
    assert "Solved" in world.one()


def test_free_space(world: World) -> None:
    world.free = 49 * GIGABYTE
    mail = world.one()
    assert "49.0 GB" in mail and str(world.data) not in mail
    world.free = 51 * GIGABYTE  # hardly better: neither solved nor new
    assert world.notify() == []
    world.free = 49 * GIGABYTE
    assert world.notify() == []
    world.free = 56 * GIGABYTE
    assert "Solved" in world.one()


def test_missing_data_disk_solves_nothing(world: World) -> None:
    world.free = GIGABYTE
    world.one()
    world.free = 900 * GIGABYTE  # of the disk below the empty mount point
    world.data.rename(world.data.with_name("away"))
    world.data.mkdir()
    assert world.notify() == []
    world.data.rmdir()
    world.data.with_name("away").rename(world.data)
    assert "Solved" in world.one()


def test_certificate(world: World, tmp_path: Path) -> None:
    now = datetime.now(UTC)
    world.past.now = now
    path, _ = write_certificate(tmp_path, now + timedelta(days=31))
    world.monkeypatch.setenv("OPV_CERT_FILE", str(path))
    assert world.notify() == []
    assert "expires on" in world.one(days=1, minutes=1)
    path.rename(tmp_path / "x")  # unreadable is not solved
    assert world.notify() == []
    write_certificate(tmp_path, now + timedelta(days=300))
    assert "Solved" in world.one()
    assert not any("26 hours" in str(m) for m in world.server.mails)


def test_unreadable_history(world: World) -> None:
    world.past.attempt({"ana@example.com": 1}, "problem")
    world.one()
    file = world.state / "history.sqlite"
    good = file.read_bytes()
    file.write_bytes(b"x" * 5000)
    mail = world.one()
    assert "history of backups cannot be read" in mail and "olved" not in mail
    file.write_bytes(good)
    assert "1 solved" in world.one()


def test_mail_server_down(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    world.past.attempt({"ana@example.com": 1}, "problem")
    world.server.refuse_all = True
    assert world.notify(1) == []
    assert "refused the sender" in load_state(world.state).error
    assert world.notify(1, minutes=10) == []
    world.server.refuse_all = False
    assert "1 new problem" in world.one(minutes=10)
    assert load_state(world.state).error == "" and world.notify() == []
    assert FakeSmtp.PASSWORD not in caplog.text


def test_problem_that_ends_before_the_mail_is_sent(world: World) -> None:
    world.past.attempt({"ana@example.com": 1}, "problem")
    world.server.refuse_all = True
    world.notify(1)
    world.server.refuse_all = False
    world.past.now += timedelta(hours=1)
    world.past.attempt({"ana@example.com": 0})
    assert world.notify() == [] and load_state(world.state).error == ""


def test_no_mail_if_it_cannot_be_remembered(world: World) -> None:
    world.past.attempt({"ana@example.com": 1}, "problem")

    def fail(*args: object) -> None:
        raise OSError("No space left on device")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("onpremvault.notify.command.save_state", fail)
        assert world.notify(2) == []


def test_mails_off_and_on(world: World) -> None:
    world.past.attempt({"ana@example.com": 1}, "problem")
    world.one()
    world.store.remove()
    assert world.notify() == [] and load_state(world.state).sent == {}
    world.store.save(world.settings, FakeSmtp.PASSWORD)
    assert "1 new problem" in world.one()


def test_only_one_at_a_time(world: World) -> None:
    world.past.attempt({"ana@example.com": 1}, "problem")
    with only_one(world.state) as alone:
        assert alone and world.notify() == []


@pytest.mark.parametrize("text", ["{", "[]", '{"since": "x"}', '{"since": 5}', '{"sent": []}'])
def test_damaged_state(world: World, text: str) -> None:
    (world.state / "notify.json").write_text(text)
    world.past.attempt({"ana@example.com": 1}, "problem")
    assert "1 new problem" in world.one()


def test_many_problems_in_one_mail(world: World) -> None:
    world.past.attempt({f"a{n:03}@example.com": 1 for n in range(120)}, "problem")
    mail = world.one()
    assert "120 new problems" in mail and "and 70 more" in mail
    assert world.notify() == []


def test_nothing_private_in_mails(world: World) -> None:
    """Messages of a run can contain paths and IDs, and a name can contain line breaks."""
    recorder = Recorder(world.state, clock=lambda: world.past.now)
    recorder.begin("scheduled")
    recorder.message("error", "Secret subject")
    recorder.finish(2, "failed", "/data/store/Secret.eml of archive 1234")
    recorder.close()
    mail = world.one()
    assert "exit code 2" in mail
    assert "Secret" not in mail and "1234" not in mail and "/data" not in mail
    world.past.attempt({"Site\nBcc: x@example.com": 1}, "problem")
    assert "Site Bcc: x@example.com, 1 errors" in world.one(minutes=1)


def test_system_page(world: World) -> None:
    clock = Clock(world.past.now)
    with serve(with_worker=False, clock=clock) as url:

        def shown() -> str:
            page = browser.get(f"{url}/system", timeout=10).text
            return page.partition("Mails about problems")[2].partition("</tr>")[0]

        assert "has not run for an hour" in shown()
        assert "Sign-in and permissions OK" not in browser.get(f"{url}/system", timeout=10).text
        world.past.sign_in("sign-in")
        assert "Problem: the sign-in to" in browser.get(f"{url}/system", timeout=10).text
        assert "No backup can run: the sign-in" in browser.get(url, timeout=10).text
        world.past.sign_in(None)
        assert "Sign-in and permissions OK" in browser.get(f"{url}/system", timeout=10).text
        assert "No backup can run" not in browser.get(url, timeout=10).text
        world.past.attempt({"ana@example.com": 1}, "problem")
        world.notify()
        assert "On, 1 open problem<" in shown()
        world.server.refuse_all = True
        world.past.attempt({"ana@example.com": 1, "b@example.com": 1}, "problem")
        world.notify(1)
        assert "Not sent" in shown()
        clock.advance(hours=2)
        assert "has not run for an hour" in shown()
        world.store.remove()
        assert "Off" in shown()


def test_command(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["notify"]) == 0
    assert "nothing new" in capsys.readouterr().out
    world.monkeypatch.setenv("OPV_STATUS_MAX_AGE_HOURS", "x")
    assert main(["notify"]) == 2
