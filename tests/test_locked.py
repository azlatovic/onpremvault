"""A OneDrive or site that is locked in Microsoft 365: kept as it is, and neither error nor silence.

Graph answers HTTP 423. A user who was blocked or has left is a typical reason.
"""

from datetime import timedelta

import pytest
import test_notify
import test_onedrive
from fake_graph import graph_error
from fake_onedrive import FakeOneDrives
from sharepoint_tools import SharePointSetup
from test_history import Past
from test_history import past as past  # noqa: PLC0414 - a fixture
from test_history import state as state  # noqa: PLC0414 - a fixture
from test_notify import World
from web_tools import browser, serve_page
from worker_tools import paired_worker

from onpremvault.causes import LOCKED, cause_of
from onpremvault.cli import main
from onpremvault.config import SiteConfig
from onpremvault.graph.client import GraphError
from onpremvault.sharepoint.onedrive import measure

LOCK = graph_error(423, "notAllowed")

tenant = test_onedrive.tenant
setup = test_onedrive.setup
mail = test_onedrive.mail
command = test_onedrive.command
only_onedrive = test_onedrive.only_onedrive
world = test_notify.world


def test_kind_of_problem() -> None:
    assert cause_of(GraphError("url", 423, "notAllowed")) == LOCKED


# --- one run


@pytest.mark.parametrize("where", ["/users/u1/drive", "/drives/d1"])
def test_locked_onedrive_keeps_its_state(
    setup: SharePointSetup, tenant: FakeOneDrives, where: str
) -> None:
    setup.back_up(added=2)
    before = setup.files()
    drive = tenant.drives()["d1"]
    drive.edit("plan", content=b"plan 2")
    drive.file("new", "New.txt", b"new")
    tenant.failures[where] = LOCK
    for _ in range(3):  # no error, in whatever night
        result = setup.back_up()
        assert result.onedrives is not None
        assert [(user.name, user.locked, user.errors) for user in result.onedrives] == [
            ("ana@example.com", True, 0),
            ("biro@example.com", False, 0),
        ]
        assert result.onedrives[0].summary.items == 1
        assert [note for note in result.notes if "locked in Microsoft 365" in note]
    assert setup.files() == before
    tenant.failures.clear()
    assert setup.back_up(added=1, changed=1).notes == []
    setup.check_reindex()


def test_locked_from_the_first_run_on(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    tenant.failures["/users/u1/drive"] = LOCK
    setup.back_up(added=1)
    setup.back_up()
    tenant.failures.clear()
    setup.back_up(added=1)


@pytest.mark.parametrize("again", [False, True])
def test_locked_during_the_downloads(
    setup: SharePointSetup, tenant: FakeOneDrives, again: bool
) -> None:
    drive = tenant.drives()["d1"]
    for number in range(30):
        drive.file(f"n{number}", f"{number}.txt", b"1")
    if again:
        setup.back_up(added=32)
        for number in range(30):
            drive.edit(f"n{number}", content=b"2")
    for part in ("items/", "root/children"):
        tenant.failures[f"/drives/d1/{part}"] = LOCK
    result = setup.back_up(**({} if again else {"added": 1}))
    assert result.onedrives is not None and result.onedrives[0].locked
    tenant.failures.clear()
    setup.back_up(**({"changed": 30} if again else {"added": 31}))
    setup.check_reindex()


def test_one_locked_file_is_an_error(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    tenant.failures["/items/plan"] = LOCK
    result = setup.back_up(added=1, errors=1)
    assert result.onedrives is not None and not result.onedrives[0].locked


def test_another_error_stays_an_error(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    setup.back_up(added=2)
    tenant.failures["/users/u1/drive"] = LOCK
    tenant.failures["/users/u2/drive"] = graph_error(403, "accessDenied")
    result = setup.back_up(errors=1)
    assert result.onedrives is not None
    assert [(user.locked, user.errors) for user in result.onedrives] == [(True, 0), (False, 1)]


# --- sites


@pytest.fixture
def site(setup: SharePointSetup, tenant: FakeOneDrives) -> str:
    """Return the ID of a site with one file, which is all that is backed up."""
    site = tenant.site("/sites/Prodaja")
    site.drive("s1").file("s", "s.txt", b"s")
    setup.onedrives = None
    setup.sites = SiteConfig(None)
    return site.to_json()["id"]


@pytest.mark.parametrize("where", ["/drives/s1", "/drives", "/sites"])
def test_locked_site(setup: SharePointSetup, tenant: FakeOneDrives, site: str, where: str) -> None:
    setup.back_up(added=1)
    path = {"/drives/s1": where, "/drives": f"/sites/{site}/drives", "/sites": f"/sites/{site}"}
    tenant.failures[path[where]] = LOCK
    result = setup.back_up()
    assert result.sites is not None and result.problems == []
    assert [(each.name, each.locked) for each in result.sites] == [("/sites/Prodaja", True)]
    tenant.failures.clear()
    assert setup.back_up().notes == []


@pytest.mark.parametrize("known", [True, False])
def test_listed_site_that_cannot_even_be_looked_up(
    setup: SharePointSetup, tenant: FakeOneDrives, site: str, known: bool
) -> None:
    setup.sites = SiteConfig(("https://example.sharepoint.com/sites/prodaja",))
    if known:
        setup.back_up(added=1)
    tenant.failures["/sites/"] = LOCK
    result = setup.back_up()
    assert result.sites is not None and result.problems == []
    (found,) = result.sites
    assert found.locked and found.summary.items == int(known)
    assert len(result.notes) == 1 and "locked in Microsoft 365" in result.notes[0]
    tenant.failures.clear()
    setup.back_up(**({} if known else {"added": 1}))


# --- sizes and permissions


def test_sizes_of_the_others(setup: SharePointSetup, tenant: FakeOneDrives) -> None:
    tenant.failures["/users/u1/drive"] = LOCK
    sizes = measure(setup.client())
    assert sizes.used == {"biro@example.com": 7000} and sizes.failed == 1


def test_backup_command(only_onedrive: FakeOneDrives, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["backup"]) == 0
    capsys.readouterr()
    only_onedrive.failures["/users/u1/drive"] = LOCK  # the first one that is asked about access
    for _ in range(2):
        assert main(["backup"]) == 0
        output = capsys.readouterr()
        assert "ERROR" not in output.out and "Files.Read.All" not in output.out
        assert "ana@example.com: locked in Microsoft 365; its last state, of 20" in output.out
    attempt = test_onedrive.history().attempts()[0]
    assert (attempt.outcome, attempt.errors, attempt.cause) == ("ok", 0, None)
    with paired_worker(), serve_page() as url:
        assert "Locked in Microsoft 365" in browser.get(url, timeout=20).text
        text = browser.get(f"{url}/runs/{attempt.id}", timeout=20).text
        assert "<td>locked in Microsoft 365</td>" in text
    for user in ("u1", "u2"):
        only_onedrive.failures[f"/users/{user}/drive"] = LOCK
    assert main(["backup"]) == 0  # all of them: still no missing permission
    assert "Files.Read.All" not in capsys.readouterr().out


# --- the overview and mails


def test_locked_is_not_overdue(past: Past) -> None:
    past.attempt({"ana": 0, "biro": 0})
    for _ in range(3):
        past.now += timedelta(hours=24)
        past.attempt({"ana": 0, "biro": 0}, locked="ana")
        assert past.levels(hours=1)["ana"] == ("warning", "Locked in Microsoft 365")
        with past.running({"ana", "biro"}):
            assert past.levels(hours=1)["ana"] == ("warning", "Locked in Microsoft 365")
    past.now += timedelta(hours=1)
    past.attempt({"ana": 2, "biro": 0}, "problem", locked="ana")
    assert past.levels()["ana"] == ("warning", "Locked, errors")
    past.now += timedelta(hours=24)
    past.attempt({"ana": 0, "biro": 0})
    assert past.levels()["ana"] == ("good", "OK")


def test_one_mail_when_it_starts_and_one_when_solved(world: World) -> None:
    people = {"ana@example.com": 0, "biro@example.com": 0}
    world.past.attempt(people)
    assert world.notify() == []
    world.past.now += timedelta(hours=24)
    world.past.attempt(people, locked="ana@example.com")
    text = world.one()
    assert "1 new problem\n" in text and "ana@example.com is locked in Microsoft 365" in text
    for _ in range(4):
        with world.past.running(set(people)):  # every night, while the backup runs
            assert world.notify(hours=1) == []
        world.past.now += timedelta(hours=23)
        world.past.attempt(people, locked="ana@example.com")
        assert world.notify() == []
    world.past.now += timedelta(hours=1)
    world.past.attempt(people)
    text = world.one()
    assert "1 solved" in text and "new problem" not in text
