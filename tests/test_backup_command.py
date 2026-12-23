"""``opv backup`` as a command."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from backup_tools import Setup, command_setup, grant, two_mailboxes
from fake_graph import graph_error
from fake_mailbox import FakeTenant

from onpremvault import backup_command
from onpremvault.backup import _Backup
from onpremvault.cli import main
from onpremvault.graph.auth import AuthError


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    with two_mailboxes() as tenant:
        yield tenant


@pytest.fixture
def setup(tmp_path: Path, tenant: FakeTenant, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    with command_setup(tmp_path, tenant, monkeypatch) as setup:
        setup.create()
        yield setup


def table(output: str) -> dict[str, list[str]]:
    lines = output.splitlines()
    start = next(n for n, line in enumerate(lines) if line.startswith("Mailbox")) + 1
    return {line.split()[0]: line.split()[1:] for line in lines[start : lines.index("", start)]}


def test_summary(setup: Setup, tenant: FakeTenant, capsys: pytest.CaptureFixture[str]) -> None:
    tenant.mailboxes["u0"].archive_id = "MBX:x"
    assert main(["backup"]) == 0
    output = capsys.readouterr().out
    assert table(output) == {
        "ana@example.com": ["1", "1,500", "1", "0", "0", "0"],
        "biro@example.com": ["1", "1,500", "1", "0", "0", "0"],
        "Total": ["2", "3,000", "2", "0", "0", "0"],
    }
    assert "NOTE: ana@example.com: has an online archive" in output
    assert "Tajn" not in output
    settings = json.loads((setup.data / ".system/config/settings.json").read_text())
    assert settings["OPV_MAILBOXES"] == "all"


def test_errors_are_counted_per_mailbox(
    setup: Setup, tenant: FakeTenant, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant.failures[r"messages/m1/\$value"] = graph_error(403, "ErrorAccessDenied")
    assert main(["backup"]) == 1
    captured = capsys.readouterr()
    assert table(captured.out)["biro@example.com"] == ["0", "0", "0", "0", "0", "1"]
    assert "Finished with 1 errors" in captured.out
    assert "Tajn" not in captured.out + captured.err


def test_one_mailbox_has_no_total(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPV_MAILBOXES", "ana@example.com")
    assert main(["backup"]) == 0
    assert set(table(capsys.readouterr().out)) == {"ana@example.com"}


def test_no_mailbox_at_all(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPV_MAILBOXES", "missing@example.com")
    assert main(["backup"]) == 1
    assert "ERROR: missing@example.com: there is no such mailbox" in capsys.readouterr().out


def test_missing_permissions(
    setup: Setup,
    tenant: FakeTenant,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    grant(monkeypatch, "Mail.Read", "User.Read.All")
    assert main(["backup"]) == 1
    output = capsys.readouterr().out
    assert "WARNING: calendar is skipped: Calendars.Read is not granted" in output
    assert "sharepoint" not in output
    assert tenant.requests("calendars|contacts") == []

    grant(monkeypatch, "Mail.Read")
    assert main(["backup"]) == 2
    assert "User.Read.All" in capsys.readouterr().err
    grant(monkeypatch, "User.Read.All")
    assert main(["backup"]) == 2
    assert "nothing to back up" in capsys.readouterr().err


def test_problems_before_the_run(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPV_MAILBOXES", "")
    assert main(["backup"]) == 2
    assert "OPV_MAILBOXES is not set" in capsys.readouterr().err

    monkeypatch.setenv("OPV_MAILBOXES", "all")

    def fail(config: object) -> None:
        raise AuthError("Sign-in failed")

    monkeypatch.setattr(backup_command, "sign_in", fail)
    assert main(["backup"]) == 2
    assert list((setup.data / "runs").iterdir()) == []


def test_ctrl_c(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupt(self: object, mailboxes: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(_Backup, "run", interrupt)
        assert main(["backup"]) == 2
    assert "Interrupted" in capsys.readouterr().err
    assert not list(setup.data.glob("runs/*/run.json"))
