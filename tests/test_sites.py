"""Which SharePoint sites are backed up, and what the command prints about them."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from backup_tools import ALL, Setup, command_setup, grant, two_mailboxes
from fake_graph import graph_error
from fake_mailbox import FakeTenant
from fake_sharepoint import HOST, FakeItem, FakeSharePoint, FakeSite
from sharepoint_tools import SharePointSetup

from onpremvault.cli import main
from onpremvault.config import ConfigError, SiteConfig, load_site_config
from onpremvault.sharepoint.sites import SiteSelection, select_sites


@pytest.fixture
def sharepoint() -> Iterator[FakeSharePoint]:
    with FakeSharePoint() as fake:
        yield fake


@pytest.fixture
def setup(tmp_path: Path, sharepoint: FakeSharePoint) -> SharePointSetup:
    return SharePointSetup(tmp_path, sharepoint)


# --- settings


def test_settings() -> None:
    config = load_site_config(
        {
            "OPV_SITES": f"https://{HOST}/sites/Prodaja%20HR/, https://{HOST.upper()}",
            "OPV_SITE_EXCLUDE": f"https://{HOST}/teams/x",
        }
    )
    assert config.wanted == (f"https://{HOST}/sites/prodaja hr", f"https://{HOST}")
    assert config.excluded == (f"https://{HOST}/teams/x",)
    assert load_site_config({"OPV_SITES": " ALL "}) == SiteConfig(None)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("", "OPV_SITES is not set.*OPV_FEATURES"),
        (",", "contains no site"),
        ("/sites/a", "not the address"),
        (f"http://{HOST}/sites/a", "not the address"),
        (f"https://{HOST}/sites/a?x=1", "not the address"),
    ],
)
def test_wrong_settings(value: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_site_config({"OPV_SITES": value})


# --- selection


def select(setup: SharePointSetup, *wanted: str, exclude: tuple[str, ...] = ()) -> SiteSelection:
    def urls(paths: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(f"https://{HOST}{path}" for path in paths)

    return select_sites(setup.client(), SiteConfig(urls(wanted) or None, urls(exclude)))


def names(selection: SiteSelection) -> list[str]:
    return [site.name for site in selection.sites]


@pytest.fixture
def many(sharepoint: FakeSharePoint) -> None:
    sharepoint.site("")
    sharepoint.site("/sites/Prodaja")
    sharepoint.site("/teams/Uprava")
    sharepoint.site("/sites/contentTypeHub")
    sharepoint.site("/search")
    sharepoint.site("/sites/search")  # an ordinary site that somebody called so
    sharepoint.site("/personal/ana", personal=True)
    sharepoint.site("/personal/biro", host="example-my.sharepoint.com")
    below = FakeSite("h,s1,s1", "/sites/Prodaja/HR")
    below.subsites.append(FakeSite("h,s2,s2", "/sites/Prodaja/HR/Arhiva"))
    sharepoint.sites[1].subsites.append(below)
    sharepoint.sites[0].subsites.append(FakeSite("h,s3,s3", "/intranet"))


@pytest.mark.usefixtures("many")
def test_all_sites(setup: SharePointSetup) -> None:
    selection = select(setup)
    assert selection.problems == []
    assert names(selection) == [
        "/",
        "/intranet",
        "/sites/Prodaja",
        "/sites/Prodaja/HR",
        "/sites/Prodaja/HR/Arhiva",
        "/sites/search",
        "/teams/Uprava",
    ]
    assert [site.folder for site in selection.sites][:4] == [
        "root",
        "intranet",
        "sites_Prodaja",
        "sites_Prodaja_HR",
    ]


@pytest.mark.usefixtures("many")
def test_excluded_sites(setup: SharePointSetup, caplog: pytest.LogCaptureFixture) -> None:
    selection = select(setup, exclude=("", "/sites/prodaja/hr", "/sites/prod"))
    assert names(selection) == ["/sites/Prodaja", "/sites/search", "/teams/Uprava"]
    assert "/sites/prod matches no selected site" in caplog.text


@pytest.mark.usefixtures("many")
def test_listed_sites(setup: SharePointSetup) -> None:
    selection = select(setup, "/sites/prodaja", "", "/sites/missing", "/search")
    assert names(selection)[:3] == ["/", "/intranet", "/sites/Prodaja"]
    assert selection.problems == [
        "/sites/missing: there is no such site",
        "/search: a system site is not backed up",
    ]


@pytest.mark.usefixtures("many")
def test_problems_while_selecting(setup: SharePointSetup, sharepoint: FakeSharePoint) -> None:
    sharepoint.failures["2a,2b/sites"] = graph_error(403, "accessDenied")
    selection = select(setup)
    assert "/sites/Prodaja" in names(selection)
    assert len(selection.problems) == 1

    sharepoint.failures["getAllSites"] = graph_error(403, "accessDenied")
    assert select(setup).sites == []


def test_excluded_and_failing_sites_keep_their_state(
    setup: SharePointSetup, sharepoint: FakeSharePoint
) -> None:
    sharepoint.site("/sites/a").drive("d1").file("x", "x.txt")
    sharepoint.site("/sites/b").drive("d2").file("y", "y.txt")
    setup.back_up(added=2)
    setup.sites = SiteConfig(None, (f"https://{HOST}/sites/a",))
    result = setup.back_up()
    assert result.notes == ["site sites_a: not backed up in this run; its last state is kept"]
    assert len(setup.paths()) == 2

    setup.sites = SiteConfig(None)
    sharepoint.failures["getAllSites"] = graph_error(403, "accessDenied")
    result = setup.back_up(errors=1)
    assert len(result.notes) == 2
    assert len(setup.paths()) == 2


# --- the command


@pytest.fixture
def command(
    tmp_path: Path, sharepoint: FakeSharePoint, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Setup]:
    """``opv`` with a tenant that has two mailboxes and one site."""
    drive = sharepoint.site("/sites/Prodaja").drive("d1", "Dokumenti")
    drive.file("a", "Tajna.docx", b"announced", sent=b"received")
    drive.file("b", "b.txt", b"1234")
    with two_mailboxes() as tenant:
        join(tenant, sharepoint)
        with command_setup(tmp_path, tenant, monkeypatch) as setup:
            monkeypatch.setenv("OPV_FEATURES", "")
            monkeypatch.setenv("OPV_SITES", "all")
            setup.create()
            yield setup


def join(tenant: FakeTenant, sharepoint: FakeSharePoint) -> None:
    """Let the server of the tenant answer for SharePoint, too."""
    mail = tenant.server._default
    sharepoint.url = tenant.server.url
    tenant.server._default = lambda request: (
        sharepoint.answer(request)
        if request.path.startswith(("/sites", "/drives"))
        else mail(request)
    )


def lines(output: str) -> dict[str, list[str]]:
    return {line.split()[0]: line.split()[1:] for line in output.splitlines() if line.split()}


def test_backup_of_mail_and_sharepoint(
    command: Setup, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    assert main(["backup"]) == 0
    output = capsys.readouterr().out
    assert lines(output)["ana@example.com"] == ["1", "1,500", "1", "0", "0", "0"]
    assert lines(output)["/sites/Prodaja"] == ["2", "12", "2", "0", "0", "1", "0", "0", "0"]
    assert "NOTE: 1 new in 'not verified'" in output
    for private in ("Tajna", "Tajni", "Dokumenti"):
        assert private not in output + caplog.text
    settings = json.loads((command.data / ".system/config/settings.json").read_text())
    assert settings["OPV_SITES"] == "all"

    command.clock.advance(days=1)
    assert main(["backup"]) == 0
    assert lines(capsys.readouterr().out)["/sites/Prodaja"][2:5] == ["0", "0", "0"]


def test_notes_only_for_new_items(
    command: Setup,
    sharepoint: FakeSharePoint,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("OPV_FEATURES", "sharepoint")
    drive = sharepoint.site("/sites/Bilješke").drive("d9")

    def back_up() -> tuple[list[str], list[str]]:
        """Return the special columns of the site and the columns that a note explains."""
        assert main(["backup"]) == 0
        command.clock.advance(days=1)
        output = capsys.readouterr().out
        notes = [line.split("'")[1] for line in output.splitlines() if line.startswith("NOTE")]
        return lines(output)["/sites/Bilješke"][5:8], notes

    drive.file("doc", "a.docx", b"content")
    assert back_up() == (["0", "0", "0"], ["not verified"])  # that of the other site
    drive.put(FakeItem("nb", "Zapisi", drive.root, facets={"package": {"type": "oneNote"}}))
    drive.file("one", "Dio.one", b"section", "nb", hash=None)
    drive.file("toc", "Sadržaj.ONETOC2", b"contents", "nb", hash=None)
    assert back_up() == (["0", "2", "1"], ["OneNote parts", "no content"])
    assert back_up() == (["0", "2", "1"], [])
    drive.edit("one", content=b"longer section", hash=None)  # known already
    drive.edit("nb", name="Novi zapisi")
    assert back_up() == (["0", "2", "1"], [])
    drive.file("odd", "b.docx", b"content", hash=None)  # a document is never taken for a part
    drive.file("bad", "c.one", b"announced", sent=b"something")
    assert back_up() == (["2", "2", "1"], ["not verified"])
    drive.edit("doc", content=b"new", sent=b"else")  # was fine until now
    assert back_up() == (["3", "2", "1"], ["not verified"])
    drive.delete("nb")
    assert back_up() == (["3", "0", "0"], [])


def test_only_sharepoint(
    command: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPV_FEATURES", "sharepoint")
    monkeypatch.setenv("OPV_MAILBOXES", "")
    grant(monkeypatch, "Sites.Read.All")
    assert main(["backup"]) == 0
    assert "Mailbox" not in capsys.readouterr().out
    assert command.tenant.requests("/users") == []


def test_only_mail(
    command: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPV_FEATURES", "mail,users")
    monkeypatch.setenv("OPV_SITES", "")
    assert main(["backup"]) == 0
    assert "Site" not in capsys.readouterr().out
    assert command.tenant.requests("/sites") == []


def test_sites_must_be_chosen(
    command: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPV_SITES", "")
    assert main(["backup"]) == 2
    assert "OPV_SITES is not set" in capsys.readouterr().err
    assert list((command.data / "runs").iterdir()) == []


def test_missing_permissions(
    command: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    grant(monkeypatch, *(role for role in ALL if role != "Sites.Read.All"))
    assert main(["backup"]) == 1
    output = capsys.readouterr().out
    assert "WARNING: sharepoint is skipped: Sites.Read.All is not granted" in output
    assert "/sites/Prodaja" not in output

    command.clock.advance(days=1)
    grant(monkeypatch, *(role for role in ALL if role != "User.Read.All"))
    assert main(["backup"]) == 1
    output = capsys.readouterr().out
    assert "WARNING: mailboxes are skipped" in output
    assert "/sites/Prodaja" in output


def test_failing_sharepoint_does_not_stop_mail(
    command: Setup, sharepoint: FakeSharePoint, capsys: pytest.CaptureFixture[str]
) -> None:
    sharepoint.failures["getAllSites"] = graph_error(500, "generalException")
    assert main(["backup"]) == 1
    output = capsys.readouterr().out
    assert lines(output)["ana@example.com"][2] == "1"
    assert "ERROR: cannot list the sites" in output
