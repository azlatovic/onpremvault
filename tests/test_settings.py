"""Changing settings while opv is in use: what is accepted, and the record in the archive."""

import json
import os
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from backup_tools import Setup, command_setup, two_mailboxes
from fake_mailbox import FakeTenant

from onpremvault.cli import main
from onpremvault.config import ConfigError
from onpremvault.graph.auth import AuthError, SignInUnavailable
from onpremvault.managed import (
    Conflict,
    Refused,
    Unavailable,
    change_settings,
    current_settings,
    effective_env,
    revision_of,
)

CLIENT = "11111111-2222-3333-4444-555555555555"
SITE = "https://example.sharepoint.com/sites/a"


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    with two_mailboxes() as tenant:
        yield tenant


@pytest.fixture
def setup(tmp_path: Path, tenant: FakeTenant, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    with command_setup(tmp_path, tenant, monkeypatch) as setup:
        setup.create()
        yield setup


def works(env: Mapping[str, str]) -> None:
    pass


def change(sign_in: Any = works, **changes: object) -> dict[str, Any]:  # noqa: ANN401
    return change_settings(os.environ, changes, by="192.0.2.1", sign_in=sign_in)


def log(setup: Setup) -> list[dict[str, Any]]:
    path = setup.data / ".system" / "settings-changes.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_change_is_recorded_and_used(setup: Setup, tenant: FakeTenant) -> None:
    before = current_settings(os.environ)
    assert before["mailboxes"] == ["all"] and before["client_id"] == "client"
    after = change(mailboxes=["ANA@example.com "], mailboxes_excluded=[])
    assert after == before | {"mailboxes": ["ANA@example.com"]} == current_settings(os.environ)
    (line,) = log(setup)
    assert (line["by"], line["old"]) == ("192.0.2.1", {"mailboxes": ["all"]})
    assert line["new"] == {"mailboxes": ["ANA@example.com"]}  # only what is different
    assert datetime.fromisoformat(line["time"]).tzinfo == UTC
    assert main(["backup"]) == 0
    assert tenant.requests("/users/u0/") and not tenant.requests("/users/u1/")
    saved = json.loads((setup.data / ".system/config/settings.json").read_text())
    assert saved["OPV_MAILBOXES"] == "ANA@example.com"

    change(mailboxes=["all"])
    assert len(log(setup)) == 2
    change(mailboxes=["all"])  # nothing new
    assert len(log(setup)) == 2
    assert (setup.data / ".system/settings-changes.jsonl").stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"tenant_id": "x"}, "Only these settings"),
        ({"OPV_DATA_DIR": "/"}, "Only these settings"),
        ({"mailboxes": ["all"], "retention": ["1"]}, "Only these settings"),
        ({"mailboxes": "all"}, "a list"),
        ({"mailboxes": [1]}, "a list"),
        ({"mailboxes": ["a@example.com,b@example.com"]}, "without commas"),
        ({"mailboxes": ["a@example.com\nOPV_X=1"]}, "a list"),
        ({"mailboxes": [""]}, "a list"),
        ({"client_id": ["x"]}, "a text"),
        ({"client_id": "x"}, "not an ID"),
        ({"features": ["mail", "everything"]}, "unknown feature"),
        ({"features": []}, "at least one"),
        ({"mailboxes": ["not-an-address"]}, "not an address"),
        ({"mailboxes": []}, "OPV_MAILBOXES is not set"),
        ({"features": ["sharepoint"], "sites": ["http://x"]}, "not the address of a site"),
        ({"features": ["sharepoint"], "sites": []}, "OPV_SITES is not set"),
    ],
)
def test_refused(setup: Setup, changes: dict[str, object], reason: str) -> None:
    before = current_settings(os.environ)
    with pytest.raises(Refused, match=reason):
        change(**changes)
    assert current_settings(os.environ) == before and log(setup) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"mailboxes": ["a@example.com"], "mailboxes_excluded": ["A@example.com"]},
        {"features": ["users"]},
        {"features": ["mail"]},  # nobody can be found without "users"
        {"features": ["todo"]},
        {"features": ["sharepoint"], "sites": [SITE], "sites_excluded": [SITE + "/"]},
        {"features": ["sharepoint"], "sites": [SITE + "/b"], "sites_excluded": [SITE]},
    ],
)
def test_nothing_left_to_back_up(setup: Setup, changes: dict[str, object]) -> None:
    with pytest.raises(Refused, match="Nothing would be backed up"):
        change(**changes)
    assert log(setup) == []


def test_one_kind_is_enough(setup: Setup) -> None:
    change(features=["sharepoint"], sites=[SITE])
    change(features=["mail", "users"], sites=[])


def test_client_id_must_work(setup: Setup) -> None:
    def refused(env: Mapping[str, str]) -> None:
        assert env["OPV_CLIENT_ID"] == CLIENT
        raise AuthError("AADSTS700016")

    def unreachable(env: Mapping[str, str]) -> None:
        raise SignInUnavailable("no network")

    with pytest.raises(Refused, match="does not work"):
        change(refused, client_id=CLIENT)
    with pytest.raises(Unavailable, match="cannot be reached"):
        change(unreachable, client_id=CLIENT)
    assert log(setup) == []
    assert change(client_id=CLIENT)["client_id"] == CLIENT
    change(refused, mailboxes=["ana@example.com"])  # the same client is not tried again


def test_based_on_other_settings(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    old = revision_of(current_settings(os.environ))
    change(mailboxes=["ana@example.com"])
    with pytest.raises(Conflict):
        change_settings(os.environ, {"mailboxes": ["all"]}, by="x", revision=old)
    now = revision_of(current_settings(os.environ))
    monkeypatch.setenv("OPV_SITE_EXCLUDE", SITE)  # changed by hand counts, too
    with pytest.raises(Conflict):
        change_settings(os.environ, {"mailboxes": ["all"]}, by="x", revision=now)


@pytest.mark.parametrize("problem", ["missing", "other archive", "other tenant", "write", "store"])
def test_no_change_without_a_record(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    before = current_settings(os.environ)

    def fail(*args: object, **more: object) -> None:
        raise OSError(5, "Input/output error")

    if problem == "missing":
        setup.data.rename(setup.data.with_name("gone"))
    elif problem == "other archive":
        monkeypatch.setenv("OPV_ARCHIVE_ID", CLIENT)
    elif problem == "other tenant":
        monkeypatch.setenv("OPV_TENANT_ID", CLIENT)
    elif problem == "write":
        monkeypatch.setattr("onpremvault.storage.disk.Disk.append", fail)
    else:
        monkeypatch.setattr("onpremvault.local.tempfile.mkstemp", fail)  # the disk is full
    with pytest.raises(Unavailable, match="nothing was changed"):
        change(mailboxes=["ana@example.com"])
    assert current_settings(os.environ) == before
    assert not (setup.data / ".system/settings-changes.jsonl").exists() or problem == "write"
    if problem == "missing":
        assert not setup.data.exists()  # nothing is created below a missing disk


def test_record_while_a_backup_runs_and_after_a_power_failure(setup: Setup) -> None:
    path = setup.data / ".system" / "settings-changes.jsonl"
    path.write_text('{"time": "half a li')
    with setup.open() as archive:
        archive.begin_run()  # holds the lock of the archive
        change(mailboxes=["ana@example.com"])
    first, second = path.read_text().splitlines()
    assert first == '{"time": "half a li' and json.loads(second)["by"] == "192.0.2.1"


def test_archive_stays_in_order(setup: Setup) -> None:
    change(mailboxes=["ana@example.com"])
    assert main(["backup"]) == 0
    before = (setup.data / ".system/settings-changes.jsonl").read_bytes()
    assert main(["reindex"]) == 0
    assert main(["gc", "--delete", "--yes"]) == 0
    assert (setup.data / ".system/settings-changes.jsonl").read_bytes() == before


def test_damaged_file_stops_the_backup(setup: Setup) -> None:
    file = Path(os.environ["OPV_CONFIG_DIR"], "worker.json")
    for text in ("{", "[]", '{"settings": {}}', '{"changed": "x", "settings": {"a": "b"}}'):
        file.write_text(text)
        with pytest.raises(ConfigError):
            effective_env(os.environ)
        assert main(["backup"]) == 2


def test_command(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPV_WORKER_SETTINGS_LOCKED", "1")  # only for the admin
    assert main(["settings"]) == 0
    shown = capsys.readouterr().out
    assert "all   (from OPV_MAILBOXES)" in shown and "The admin cannot change them" in shown
    assert main(["settings", "mailboxes=ana@example.com, biro@example.com"]) == 0
    assert "ana@example.com,biro@example.com\n" in capsys.readouterr().out
    assert log(setup)[0]["by"] == "local"
    for wrong in ("mailboxes", "mailboxes=", "tenant_id=x"):
        assert main(["settings", wrong]) == 2
        assert "ERROR" in capsys.readouterr().err
