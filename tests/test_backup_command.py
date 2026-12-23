"""``opv backup`` as a command."""

import base64
import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from backup_tools import Setup
from fake_graph import graph_error
from fake_mailbox import FakeTenant

from onpremvault import backup_command
from onpremvault.backup import _Backup
from onpremvault.cli import main
from onpremvault.graph.auth import AuthError
from onpremvault.graph.client import GraphClient

ALL = ("Mail.Read", "Calendars.Read", "Contacts.Read", "User.Read.All", "Sites.Read.All")


class Tokens:
    def __init__(self, *roles: str) -> None:
        claims = base64.urlsafe_b64encode(json.dumps({"roles": roles}).encode()).decode()
        self.token = f"x.{claims}.x"

    def get_token(self) -> str:
        return self.token

    def discard_token(self) -> None:
        pass


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    tenant = FakeTenant()
    for n, name in enumerate(("ana", "biro")):
        box = tenant.add_mailbox(f"u{n}", f"{name}@example.com")
        box.add_folder(f"in{n}", "Tajna mapa")
        box.add(f"m{n}", f"in{n}", "Tajni predmet", mime=b"x" * 1500)
    with tenant.server:
        yield tenant


@pytest.fixture
def setup(tmp_path: Path, tenant: FakeTenant, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    for name in ("cert.pem", "key.pem"):
        (tmp_path / name).write_text("placeholder")
    settings = {
        "OPV_TENANT_ID": "tenant",
        "OPV_CLIENT_ID": "client",
        "OPV_CERT_FILE": str(tmp_path / "cert.pem"),
        "OPV_KEY_FILE": str(tmp_path / "key.pem"),
        "OPV_FEATURES": "",
        "OPV_MAILBOXES": "all",
        "OPV_MAILBOX_EXCLUDE": "",
        "OPV_DATA_DIR": str(tmp_path / "data"),
        "OPV_INDEX_DIR": str(tmp_path / "index"),
        "OPV_HARDLINKS": "",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    grant(monkeypatch, *ALL)
    monkeypatch.setattr(
        backup_command,
        "connect",
        lambda tokens: GraphClient(tokens, base_url=tenant.server.url, sleep=lambda _: None),
    )
    level = logging.getLogger("onpremvault").level
    yield Setup(tmp_path, tenant)
    logging.getLogger("onpremvault").setLevel(level)


def grant(monkeypatch: pytest.MonkeyPatch, *roles: str) -> None:
    monkeypatch.setattr(backup_command, "sign_in", lambda config: Tokens(*roles))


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
    assert not (setup.data / "runs").exists()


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
