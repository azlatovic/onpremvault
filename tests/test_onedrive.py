"""Backing up OneDrives: whose, what is stored, permissions, and the sizes before turning it on."""

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import archive_tools
import pytest
import test_check
from backup_tools import ALL, RoleTokens, Setup, command_setup, grant, two_mailboxes
from certs import write_certificate
from fake_graph import graph_error
from fake_mailbox import FakeTenant
from fake_onedrive import FakeOneDrives
from sharepoint_tools import SharePointSetup
from test_microsoft import CLIENT, TENANT, accept, form_of, post, settings_file
from web_tools import browser, serve_page
from worker_tools import paired_worker

from onpremvault import backup_command, check, onedrive_command
from onpremvault.cli import main
from onpremvault.config import ConfigError, MailboxConfig, SiteConfig, load_onedrive_config
from onpremvault.entra import make_script
from onpremvault.features import DEFAULT_FEATURES, FEATURES
from onpremvault.graph.client import GraphClient
from onpremvault.graph.permissions import check_permissions, is_read_only
from onpremvault.history import History, Recorder
from onpremvault.managed import Refused, change_settings, current_settings, revision_of
from onpremvault.sharepoint.onedrive import measure
from onpremvault.worker import api

DENIED = graph_error(403, "accessDenied")
check_setup = test_check.setup  # a fixture


@pytest.fixture
def tenant() -> Iterator[FakeOneDrives]:
    """Ana and Biro have a OneDrive, Cvita has none."""
    with FakeOneDrives() as tenant:
        ana = tenant.onedrive("u1", "ana@example.com", "d1")
        ana.folder("f1", "Šećer")
        ana.file("plan", "Plan.docx", b"plan 1", "f1")
        tenant.onedrive("u2", "biro@example.com", "d2").file("note", "note.txt", b"note")
        tenant.user("u3", "cvita@example.com")
        tenant.used = {"u1": 5000, "u2": 7000}
        yield tenant


@pytest.fixture
def setup(tmp_path: Path, tenant: FakeOneDrives) -> SharePointSetup:
    setup = SharePointSetup(tmp_path, tenant)
    setup.sites, setup.onedrives = None, MailboxConfig(None)
    return setup


# --- the backup


def test_first_and_second_run(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    result = setup.back_up(added=2)
    assert setup.files() == {
        "onedrive/ana@example.com/Šećer/Plan.docx": b"plan 1",
        "onedrive/biro@example.com/note.txt": b"note",
    }
    assert result.onedrives is not None and result.problems == []
    assert [(user.name, user.summary.items) for user in result.onedrives] == [
        ("ana@example.com", 1),
        ("biro@example.com", 1),
    ]
    entry = setup.manifest()["od:d1:plan"]
    assert entry["scope"] == "od:u1:d1"
    assert not tenant.requests("cache")  # Microsoft's hidden library
    setup.back_up()
    assert tenant.downloads() == []
    setup.check_reindex()


def test_changes_like_in_a_library(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    setup.back_up(added=2)
    drive = tenant.drives()["d1"]
    drive.edit("plan", content=b"plan 2")
    setup.back_up(changed=1)
    drive.edit("f1", name="Novo")
    tenant.users["u1"] |= {"mail": "ana.nova@example.com"}  # the address changes, too
    setup.back_up(changed=1)
    assert tenant.downloads() == []
    assert "onedrive/ana.nova@example.com/Novo/Plan.docx" in setup.files()
    drive.delete("f1")
    setup.back_up(deleted=1)
    setup.check_reindex()


def test_nothing_is_backed_up_twice(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    tenant.site("/sites/Prodaja").drive("s1").file("s", "s.txt", b"s")
    setup.sites = SiteConfig(None)
    result = setup.back_up(added=3)
    assert result.sites is not None and [site.name for site in result.sites] == ["/sites/Prodaja"]
    assert len(setup.files()) == 3


def test_selection(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    tenant.user("u4", "bez@example.com", mail=False)
    tenant.user("u5", "gost@example.com", guest=True)
    setup.onedrives = MailboxConfig(None, ("biro@example.com",))
    assert setup.back_up(added=1).problems == []
    assert tenant.requests("/users/u4/drive") and not tenant.requests("/users/u5/")
    setup.onedrives = MailboxConfig(("biro@example.com", "missing@example.com"))
    result = setup.back_up(added=1, errors=1)
    assert result.problems == ["missing@example.com: there is no such user"]
    assert result.notes == [
        "OneDrive ana@example.com: not backed up in this run; its last state is kept"
    ]
    assert len(setup.files()) == 2


def test_listed_user_without_onedrive(setup: SharePointSetup) -> None:
    setup.onedrives = MailboxConfig(("cvita@example.com",))
    result = setup.back_up(errors=1)
    assert result.onedrives is not None and result.onedrives[0].errors == 1


@pytest.mark.parametrize("problem", ["gone", "refused", "user deleted", "another drive"])
def test_lost_onedrive_deletes_nothing(
    setup: SharePointSetup, tenant: FakeOneDrives, problem: str
) -> None:
    setup.back_up(added=2)
    before = setup.files()
    if problem == "gone":
        del tenant.owners["u1"]
    elif problem == "refused":
        tenant.failures["/users/u1/drive"] = DENIED
    elif problem == "user deleted":
        del tenant.users["u1"]
    else:
        drives = tenant.owners["u1"].drives
        del drives["d1"]
        tenant.owners["u1"].drive("d9").file("new", "new.txt", b"new")
    expected = {"gone": {"errors": 1}, "refused": {"errors": 1}, "another drive": {"added": 1}}
    result = setup.back_up(**expected.get(problem, {}))
    assert before.items() <= setup.files().items()
    assert bool(result.notes) == (problem == "user deleted")


def test_a_failing_download_is_tried_again(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    tenant.failures["items/plan/content"] = DENIED
    setup.back_up(added=1, errors=1)
    tenant.failures.clear()
    setup.back_up(added=1)


# --- the command, with mail next to it


@pytest.fixture
def mail() -> Iterator[FakeTenant]:
    with two_mailboxes() as tenant:
        yield tenant


@pytest.fixture
def command(tmp_path: Path, mail: FakeTenant, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    with command_setup(tmp_path, mail, monkeypatch) as setup:
        monkeypatch.setattr(archive_tools, "TENANT", TENANT)  # the script needs a real ID
        monkeypatch.setenv("OPV_TENANT_ID", TENANT)
        setup.create()
        monkeypatch.setenv("OPV_ONEDRIVES", "all")
        monkeypatch.setenv("OPV_ONEDRIVE_EXCLUDE", "")
        yield setup


def client_for(tenant: FakeOneDrives) -> Any:  # noqa: ANN401
    return lambda tokens: GraphClient(tokens, base_url=tenant.server.url, sleep=lambda _: None)


@pytest.fixture
def only_onedrive(
    command: Setup, tenant: FakeOneDrives, monkeypatch: pytest.MonkeyPatch
) -> FakeOneDrives:
    monkeypatch.setenv("OPV_FEATURES", "users,onedrive")
    monkeypatch.setattr(backup_command, "connect", client_for(tenant))
    return tenant


def history() -> History:
    return History(Path(os.environ["OPV_STATE_DIR"]))


@pytest.mark.usefixtures("only_onedrive")
def test_command_and_history(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["backup"]) == 0
    output = capsys.readouterr().out
    assert "OneDrive" in output and "ana@example.com" in output and "Plan" not in output
    (attempt,) = history().attempts()
    parts = history().parts(attempt.id)
    assert {(part.kind, part.name, part.items) for part in parts} == {
        ("onedrive", "OneDrive ana@example.com", 1),
        ("onedrive", "OneDrive biro@example.com", 1),
    }
    assert attempt.items == 2 and main(["backup"]) == 0


def test_mailbox_of_the_same_user_is_counted_alone(
    command: Setup, mail: FakeTenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user ID is part of both, so the sums must not be mixed."""
    monkeypatch.setenv("OPV_FEATURES", "mail,users,onedrive")
    with FakeOneDrives() as drives:
        drives.onedrive("u0", "ana@example.com", "d1").file("a", "a.txt", b"a" * 9000)
        answer = mail.server._default  # the same server answers for both
        monkeypatch.setattr(
            mail.server,
            "_default",
            lambda r: drives.answer(r) if "drive" in r.path else answer(r),
        )
        drives.user("u1", "biro@example.com")
        assert main(["backup"]) == 0
    (attempt,) = history().attempts()
    found = {part.name: (part.items, part.size) for part in history().parts(attempt.id)}
    assert found["ana@example.com"][0] == 1 and found["ana@example.com"][1] < 9000
    assert found["OneDrive ana@example.com"] == (1, 9000)


def test_turned_off_is_shown_as_not_selected(
    only_onedrive: FakeOneDrives, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(["backup"]) == 0
    only_onedrive.site("/sites/a").drive("s1").file("s", "s.txt")
    monkeypatch.setenv("OPV_FEATURES", "sharepoint")
    monkeypatch.setenv("OPV_SITES", "all")
    assert main(["backup"]) == 0
    now = history().attempts()[0].started
    found = {s.name: s.text for s in history().statuses(now, timedelta(hours=26))}
    assert found["OneDrive ana@example.com"] == "Not selected"


# --- permissions


def test_off_by_default_and_read_only() -> None:
    feature = FEATURES["onedrive"]
    assert feature not in DEFAULT_FEATURES
    assert feature.permission == "Sites.Read.All" and feature.fallback == "Files.Read.All"
    assert is_read_only("Files.Read.All")


def test_fallback_permission() -> None:
    features = (FEATURES["sharepoint"], FEATURES["onedrive"])
    normal = check_permissions(features, {"Sites.Read.All"})
    assert normal.granted == features and not normal.refused
    refused = check_permissions(features, {"Sites.Read.All"}, {"onedrive"})
    assert [f.name for f in refused.granted] == ["sharepoint"]
    assert [(f.name, f.permission) for f in refused.missing] == [("onedrive", "Files.Read.All")]
    both = check_permissions(features, {"Sites.Read.All", "Files.Read.All"}, {"onedrive"})
    assert not both.missing and not both.refused and not both.unneeded
    without = check_permissions(features[:1], {"Sites.Read.All", "Files.Read.All"})
    assert without.unneeded == ("Files.Read.All",)


def refuse(tenant: FakeOneDrives) -> None:
    for user in tenant.owners:
        tenant.failures[f"/users/{user}/drive"] = DENIED


def test_check_names_the_missing_permission(
    check_setup: test_check.Setup,
    tenant: FakeOneDrives,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(check, "GraphClient", client_for(tenant))
    monkeypatch.setenv("OPV_FEATURES", "users,sharepoint,onedrive")
    monkeypatch.setenv("OPV_ONEDRIVES", "all")
    assert main(["check"]) == 0
    capsys.readouterr()

    check_setup.roles.remove("Sites.Read.All")
    assert main(["check"]) == 1
    output = capsys.readouterr().out
    assert "Sites.Read.All is missing, needed for: SharePoint, OneDrive" in output
    assert "-ClientId client" in output and "removes nothing" in output

    check_setup.roles.append("Sites.Read.All")
    refuse(tenant)
    assert main(["check"]) == 1
    output = capsys.readouterr().out
    assert "Files.Read.All is missing, needed for: OneDrive" in output
    assert "-ClientId client" in output and "will be skipped" not in output
    sign_in = history().sign_in()
    assert sign_in and sign_in.cause == "permission"

    check_setup.roles = ["User.Read.All", "Sites.Read.All", "Files.Read.All"]
    tenant.failures.clear()
    assert main(["check"]) == 0
    assert "no enabled feature needs" not in capsys.readouterr().out


def test_one_locked_onedrive_is_no_missing_permission(
    only_onedrive: FakeOneDrives, capsys: pytest.CaptureFixture[str]
) -> None:
    only_onedrive.failures["/users/u1/drive"] = DENIED
    assert main(["backup"]) == 1
    assert "Files.Read.All" not in capsys.readouterr().out
    assert history().attempts()[0].cause is None


def test_backup_when_microsoft_refuses(
    only_onedrive: FakeOneDrives, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["backup"]) == 0
    refuse(only_onedrive)
    assert main(["backup"]) == 1
    output = capsys.readouterr().out
    assert "Files.Read.All is needed" in output and "-ClientId" in output
    attempt = history().attempts()[0]
    assert (attempt.outcome, attempt.cause, attempt.deleted) == ("problem", "permission", 0)


def test_backup_without_the_permission(
    command: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPV_FEATURES", "mail,users,onedrive")
    grant(monkeypatch, *(name for name in ALL if name != "Sites.Read.All"))
    assert main(["backup"]) == 1
    assert "onedrive is skipped: Sites.Read.All is not granted" in capsys.readouterr().out
    monkeypatch.setenv("OPV_FEATURES", "onedrive")  # nobody can be found without 'users'
    grant(monkeypatch, *ALL)
    assert main(["backup"]) == 2
    assert "finding OneDrives needs the feature 'users'" in capsys.readouterr().err


def test_script_has_each_permission_once(tmp_path: Path) -> None:
    pem = write_certificate(tmp_path, datetime.now(UTC) + timedelta(days=9))[0].read_text()
    text = make_script(TENANT, pem, ["sharepoint", "onedrive", "users"]).content.decode()
    assert '$Permissions = @("User.Read.All", "Sites.Read.All")' in text
    text = make_script(TENANT, pem, ["onedrive", "mail"], ["onedrive", "mail"]).content.decode()
    assert '$Permissions = @("Mail.Read", "Sites.Read.All", "Files.Read.All")' in text


# --- settings


def test_nothing_chosen_is_refused(command: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPV_ONEDRIVES", "")
    with pytest.raises(ConfigError, match="OPV_ONEDRIVES is not set"):
        load_onedrive_config(os.environ)
    features = ["mail", "users", "onedrive"]
    with pytest.raises(Refused, match="OPV_ONEDRIVES is not set"):
        change_settings(os.environ, {"features": features}, by="x")
    with pytest.raises(Refused, match="no OneDrive is left"):
        change = {"features": ["onedrive"], "onedrives": ["all"]}
        change_settings(os.environ, change, by="x")
    change_settings(os.environ, {"features": features, "onedrives": ["ana@example.com"]}, by="x")
    assert current_settings(os.environ)["onedrives"] == ["ana@example.com"]
    (line,) = (command.data / ".system/settings-changes.jsonl").read_text().splitlines()
    assert json.loads(line)["new"]["onedrives"] == ["ana@example.com"]


def test_history_file_of_an_earlier_version(tmp_path: Path) -> None:
    Recorder(tmp_path).begin("manual")
    with closing(sqlite3.connect(tmp_path / "history.sqlite")) as db, db:
        for column in ("onedrives", "cause"):  # two in the same table
            db.execute(f"ALTER TABLE attempts DROP COLUMN {column}")
    assert len(History(tmp_path).attempts()) == 1  # reading does not change the file
    recorder = Recorder(tmp_path)
    recorder.begin("manual")
    recorder.coverage(onedrives="off")
    assert len(History(tmp_path).attempts()) == 2


# --- sizes, and the page


def test_sizes(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    for n in range(30):
        tenant.user(f"x{n}", f"x{n}@example.com")
    sizes = measure(setup.client())
    assert sizes.used == {"ana@example.com": 5000, "biro@example.com": 7000}
    assert sizes.failed == 0 and tenant.downloads() == []
    tenant.failures["/users/u1/drive"] = DENIED
    sizes = measure(setup.client())
    assert (sizes.used, sizes.failed) == ({"biro@example.com": 7000}, 1)


def test_sizes_command(
    command: Setup,
    tenant: FakeOneDrives,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = client_for(tenant)(RoleTokens())
    monkeypatch.setattr(onedrive_command, "connect", lambda env: client)
    assert main(["onedrive-sizes"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "biro@example.com" in lines[0] and "total of 2 OneDrives" in lines[2]
    refuse(tenant)
    assert main(["onedrive-sizes"]) == 2


@pytest.fixture
def page(
    command: Setup, tmp_path: Path, tenant: FakeOneDrives, monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    monkeypatch.setenv("OPV_ONEDRIVES", "")
    monkeypatch.setenv("OPV_CLIENT_ID", CLIENT)
    write_certificate(tmp_path, datetime.now(UTC) + timedelta(days=365))
    client = client_for(tenant)(RoleTokens())
    with paired_worker(sign_in=accept, connect=lambda env: client), serve_page() as url:
        yield url


def test_page_turns_it_on(page: str) -> None:
    form = form_of(page)
    assert "onedrive" not in form and "onedrives_all" not in form
    answer = post(page, "/microsoft", **form | {"onedrive": "yes"})
    assert answer.status_code == 400 and "OPV_" not in answer.text
    field = answer.text[answer.text.index('<textarea name="onedrives"') :]
    assert "Choose users: all or a list of addresses." in field[: field.index("</label>")]
    assert answer.text.count('aria-invalid="true"') == 1 and settings_file() == {}
    assert 'name="onedrive" value="yes" checked' in answer.text  # what was entered stays
    form |= {"onedrive": "yes", "onedrives": "ana@example.com", "onedrives_excluded": ""}
    assert "Saved." in post(page, "/microsoft", **form).text
    assert settings_file()["onedrives"] == ["ana@example.com"]
    assert "onedrive" in settings_file()["features"]


def test_page_shows_sizes_while_it_is_off(page: str, tenant: FakeOneDrives) -> None:
    refuse(tenant)
    assert "The sizes are not known" in post(page, "/microsoft/sizes").text
    tenant.failures.clear()
    text = post(page, "/microsoft/sizes").text
    assert "2 OneDrives with" in text and text.index("biro@") < text.index("ana@")
    assert settings_file() == {}
    asked = len(tenant.requests("/drive"))
    post(page, "/microsoft/sizes")  # not again within a minute
    assert len(tenant.requests("/drive")) == asked


def test_older_worker_without_onedrive(page: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The page offers nothing that such a worker would refuse, and everything else works."""

    def older(env: Any) -> dict[str, Any]:  # noqa: ANN401
        return {k: v for k, v in current_settings(env).items() if not k.startswith("onedrive")}

    monkeypatch.setattr(api, "current_settings", older)
    revision = revision_of(current_settings(os.environ))
    monkeypatch.setattr(api, "revision_of", lambda found: revision)
    text = browser.get(f"{page}/microsoft", timeout=20).text
    assert 'name="onedrive' not in text and "OneDrive sizes" not in text
    form = {k: v for k, v in form_of(page).items() if k != "calendar"}
    assert "Saved." in post(page, "/microsoft", **form).text
    assert not any(name.startswith("onedrive") for name in settings_file())


def test_page_names_the_missing_permission(page: str, monkeypatch: pytest.MonkeyPatch) -> None:
    form = form_of(page) | {"onedrive": "yes", "onedrives_all": "yes"}
    assert "Saved." in post(page, "/microsoft", **form).text
    features = [FEATURES[name] for name in ("mail", "onedrive")]
    recorder = Recorder.from_env(os.environ)
    roles = {"Mail.Read", "Sites.Read.All"}
    recorder.sample("check", permissions=check_permissions(features, roles, {"onedrive"}))
    recorder.close()
    text = browser.get(f"{page}/microsoft", timeout=20).text
    assert "Files.Read.All is missing, needed for: OneDrive" in text
    assert f"-ClientId {CLIENT}" in text
