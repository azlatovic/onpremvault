"""No longer in Microsoft 365 is something else than not selected: only a clear answer counts."""

from datetime import timedelta

import pytest
import test_notify
import test_onedrive
from fake_graph import Reply, graph_error
from fake_onedrive import FakeOneDrives
from sharepoint_tools import SharePointSetup
from test_history import Past
from test_history import past as past  # noqa: PLC0414 - a fixture
from test_history import state as state  # noqa: PLC0414 - a fixture
from test_notify import World
from web_tools import browser, serve_page
from worker_tools import paired_worker

from onpremvault.cli import main
from onpremvault.config import MailboxConfig, SiteConfig

tenant = test_onedrive.tenant
setup = test_onedrive.setup
mail = test_onedrive.mail
command = test_onedrive.command
only_onedrive = test_onedrive.only_onedrive
world = test_notify.world

GONE = ("off", "No longer in Microsoft 365")
NOT_SELECTED = ("off", "Not selected")


def levels() -> dict[str, tuple[str, str]]:
    now = test_onedrive.history().attempts()[0].started
    statuses = test_onedrive.history().statuses(now, timedelta(hours=26))
    return {s.name.removeprefix("OneDrive "): (s.level, s.text) for s in statuses}


def remove(tenant: FakeOneDrives, user: str) -> dict[str, str]:
    return tenant.users.pop(user)


# --- what counts


def test_deleted_site_and_excluded_site(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    for name, drive in (("a", "s1"), ("b", "s2"), ("c", "s3")):
        tenant.site(f"/sites/{name}").drive(drive).file(drive, "x.txt")
    setup.onedrives, setup.sites = None, SiteConfig(None)
    setup.back_up(added=3)
    tenant.sites = [site for site in tenant.sites if site.path != "/sites/a"]
    setup.sites = SiteConfig(None, ("https://example.sharepoint.com/sites/b",))
    result = setup.back_up()
    assert result.notes == [
        "site sites_a: no longer in Microsoft 365; what is stored is kept",
        "site sites_b: not backed up in this run; its last state is kept",
    ]
    assert len(setup.files()) == 3  # nothing is marked as deleted

    # No site is left from whose ID the host name could be taken.
    tenant.sites = []
    assert len([note for note in setup.back_up().notes if "no longer" in note]) == 0
    tenant.failures["^/sites/root$"] = Reply(json={"id": "example.sharepoint.com,0a,0b"})
    assert len([note for note in setup.back_up().notes if "no longer" in note]) == 3


def test_onedrive_ends_before_its_user(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    setup.back_up(added=2)
    setup.onedrives = MailboxConfig(("biro@example.com",))
    assert "not backed up in this run" in setup.back_up().notes[0]
    del tenant.owners["u1"]
    assert "no longer in Microsoft 365" in setup.back_up().notes[0]


def test_listed_users_are_not_asked_for(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    setup.back_up(added=2)
    setup.onedrives = MailboxConfig(None, ("ana@example.com",))
    assert "not backed up in this run" in setup.back_up().notes[0]
    assert not tenant.requests("/users/u1/")


# --- the status


def test_deleted_user(only_onedrive: FakeOneDrives, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["backup"]) == 0
    user = remove(only_onedrive, "u1")
    for _ in range(2):
        assert main(["backup"]) == 0
        output = capsys.readouterr().out
        assert "ana@example.com: no longer in Microsoft 365; its last state, of 20" in output
        assert levels()["ana@example.com"] == GONE
    attempt = test_onedrive.history().attempts()[0]
    assert (attempt.outcome, attempt.errors, attempt.deleted) == ("ok", 0, 0)
    with paired_worker(), serve_page() as url:
        text = browser.get(url, timeout=20).text
        assert "No longer in Microsoft 365" in text and "Last state kept, of 20" in text
        text = browser.get(f"{url}/runs/{attempt.id}", timeout=20).text
        assert "<td>no longer in Microsoft 365</td>" in text
    only_onedrive.users["u1"] = user  # restored within 30 days
    assert main(["backup"]) == 0
    assert levels()["ana@example.com"] == ("good", "OK")


def test_excluded_user(only_onedrive: FakeOneDrives, monkeypatch: pytest.MonkeyPatch) -> None:
    assert main(["backup"]) == 0
    monkeypatch.setenv("OPV_ONEDRIVE_EXCLUDE", "ana@example.com")
    assert main(["backup"]) == 0
    assert levels()["ana@example.com"] == NOT_SELECTED
    remove(only_onedrive, "u1")
    assert main(["backup"]) == 0
    assert levels()["ana@example.com"] == GONE


@pytest.mark.parametrize("reply", [graph_error(403, "accessDenied"), graph_error(423, "locked")])
def test_no_clear_answer_changes_nothing(
    only_onedrive: FakeOneDrives, monkeypatch: pytest.MonkeyPatch, reply: object
) -> None:
    monkeypatch.setenv("OPV_ONEDRIVES", "ana@example.com,biro@example.com")
    assert main(["backup"]) == 0
    monkeypatch.setenv("OPV_ONEDRIVES", "biro@example.com")
    only_onedrive.failures["/users/u1/"] = reply  # type: ignore[assignment]
    assert main(["backup"]) == 0
    assert levels()["ana@example.com"] == NOT_SELECTED
    del only_onedrive.failures["/users/u1/"]
    remove(only_onedrive, "u1")
    assert main(["backup"]) == 0
    only_onedrive.failures["/users/u1/"] = reply  # type: ignore[assignment]
    assert main(["backup"]) == 0
    assert levels()["ana@example.com"] == GONE


def test_locked_from_the_start_and_then_deleted(only_onedrive: FakeOneDrives) -> None:
    only_onedrive.failures["/users/u1/drive"] = graph_error(423, "notAllowed")
    assert main(["backup"]) == 0  # so nothing of it is in the archive
    only_onedrive.failures.clear()
    remove(only_onedrive, "u1")
    assert main(["backup"]) == 0
    assert levels()["ana@example.com"] == GONE


# --- over time, and mails


def test_never_overdue_and_the_same_during_a_backup(past: Past) -> None:
    past.attempt({"ana": 0, "biro": 0})
    for _ in range(3):
        past.now += timedelta(hours=24)
        past.attempt({"ana": 0, "biro": 0}, departed="ana")
        assert past.levels(hours=20)["ana"] == GONE


def test_no_mail_about_it_and_the_lock_is_solved(world: World) -> None:
    people = {"ana@example.com": 0, "biro@example.com": 0}
    world.past.attempt(people, locked="ana@example.com")
    assert "1 new problem\n" in world.one()
    for number in range(3):
        world.past.now += timedelta(hours=24)
        world.past.attempt(people, departed="ana@example.com")
        if number == 0:
            text = world.one()
            assert "1 solved" in text and "new problem" not in text
        else:
            assert world.notify() == []
