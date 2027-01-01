"""Backing up document libraries: changes, moves, deletions and failures."""

import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from archive_tools import read_content, read_tree
from fake_graph import Reply, graph_error
from fake_sharepoint import FakeDrive, FakeItem, FakeSharePoint, FakeSite
from sharepoint_tools import SharePointSetup

from onpremvault.backup import back_up
from onpremvault.graph.client import ClientStopped

DENIED = graph_error(403, "accessDenied")


@pytest.fixture
def sharepoint() -> Iterator[FakeSharePoint]:
    with FakeSharePoint() as fake:
        yield fake


@pytest.fixture
def setup(tmp_path: Path, sharepoint: FakeSharePoint) -> SharePointSetup:
    return SharePointSetup(tmp_path, sharepoint)


@pytest.fixture
def site(sharepoint: FakeSharePoint) -> FakeSite:
    return sharepoint.site("/sites/Prodaja")


@pytest.fixture(params=[True, False], ids=["children reported", "children silent"])
def drive(request: pytest.FixtureRequest, site: FakeSite) -> FakeDrive:
    """A library with ``Šećer/2026/{plan,žuto}`` and ``top``."""
    drive = site.drive("d1", "Dokumenti", report_children=request.param)
    drive.folder("f1", "Šećer")
    drive.folder("f2", "2026", "f1")
    drive.file("plan", "Plan.docx", b"plan 1", "f2")
    drive.file("yellow", "žuto #1 100%.txt", b"yellow", "f2")
    drive.file("top", "top.txt", b"top")
    return drive


BASE = "sites_Prodaja/Dokumenti"
START = {
    f"{BASE}/Šećer/2026/Plan.docx": b"plan 1",
    f"{BASE}/Šećer/2026/žuto #1 100%.txt": b"yellow",
    f"{BASE}/top.txt": b"top",
}


# --- ordinary changes


def test_first_and_second_run(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    result = setup.back_up(added=3)
    assert setup.files() == START
    assert result.sites is not None
    assert [(site.name, site.summary.items, site.summary.size) for site in result.sites] == [
        ("/sites/Prodaja", 3, 15)
    ]
    assert result.mailboxes is None

    setup.back_up()
    assert sharepoint.downloads() == []
    assert setup.changes() == []
    setup.check_reindex()


def test_edited_file_gets_a_new_name(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    first = setup.entry("plan")
    drive.edit("plan", content=b"plan 2")
    setup.back_up(changed=1)

    assert sharepoint.downloads() == ["plan"]
    second = setup.entry("plan")
    assert second["path"] == first["path"]
    assert second["store"].startswith(first["store"].removesuffix(".docx") + f".{setup.run_id}.")
    assert (setup.data / "store" / first["store"]).read_bytes() == b"plan 1"

    drive.edit("plan", content=b"plan 1")  # an old version was restored
    setup.back_up(changed=1)
    assert sharepoint.downloads() == []
    assert setup.entry("plan")["store"] == first["store"]
    setup.check_reindex()


def test_metadata_only_change_writes_nothing(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    before = setup.entry("plan")
    drive.edit("plan", modified="2026-05-05T05:05:05Z")
    setup.back_up()
    assert setup.changes() == []
    assert sharepoint.downloads() == []
    assert setup.entry("plan") == before


def test_renamed_and_moved_file(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    files = setup.stored_files()
    drive.edit("top", name="novo.txt")
    drive.edit("plan", parent=drive.root)
    setup.back_up(changed=2)
    assert setup.paths() == [
        f"{BASE}/Plan.docx",
        f"{BASE}/novo.txt",
        f"{BASE}/Šećer/2026/žuto #1 100%.txt",
    ]
    assert all(line["content"] is False for line in setup.changes())
    assert sharepoint.downloads() == []
    assert setup.stored_files() == files
    setup.check_reindex()


def test_renamed_and_moved_folders(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    drive.edit("f1", name="Sol")
    setup.back_up(changed=2)
    assert f"{BASE}/Sol/2026/Plan.docx" in setup.paths()

    # Turn the two folders around, and rename both.
    drive.edit("f2", parent=drive.root, name="Outer")
    drive.edit("f1", parent="f2", name="Inner")
    drive.edit("top", parent="f1")
    setup.back_up(changed=3)
    assert setup.paths() == [
        f"{BASE}/Outer/Inner/top.txt",
        f"{BASE}/Outer/Plan.docx",
        f"{BASE}/Outer/žuto #1 100%.txt",
    ]
    assert sharepoint.downloads() == []
    setup.check_reindex()


def test_renamed_library_and_site(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive, site: FakeSite
) -> None:
    setup.back_up(added=3)
    drive.name = "Arhiva"
    site.path = "/sites/Sales"
    setup.back_up(changed=3)
    assert setup.paths()[0] == "sites_Sales/Arhiva/top.txt"
    setup.back_up()


def test_several_pages_and_repeated_items(setup: SharePointSetup, drive: FakeDrive) -> None:
    drive.page, drive.repeat = 2, True
    setup.back_up(added=3)
    assert setup.files() == START
    drive.edit("top", content=b"new")
    drive.file("more", "more.txt")
    setup.back_up(added=1, changed=1)


def test_expired_delta_link(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    drive.edit("f1", name="Sol")
    drive.delete("top")
    drive.oldest_token = len(drive.changes)
    setup.back_up(changed=2, deleted=1)
    assert sharepoint.downloads() == []
    setup.back_up()


def test_lost_index(setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive) -> None:
    setup.back_up(added=3)
    for path in setup.index.iterdir():
        path.unlink()
    drive.edit("f1", name="Sol")
    setup.back_up(changed=2)
    assert sharepoint.downloads() == []


def test_names_that_are_not_safe(setup: SharePointSetup, site: FakeSite) -> None:
    drive = site.drive("d1")
    long = "č" * 120
    drive.folder("f", "con")
    drive.file("a", long + "1.txt", b"1", "f")
    drive.file("b", long + "2.txt", b"2", "f")
    setup.back_up(added=2)
    first, second = setup.entry("a"), setup.entry("b")
    assert first["path"] == second["path"]  # both are shortened; "view" tells them apart
    assert first["path"].startswith("sharepoint/sites_Prodaja/Documents/_con/ččč")
    assert first["store"] != second["store"]
    assert read_content(setup.data, first) + read_content(setup.data, second) == b"12"
    assert first["meta"] == {"parent": "f", "name": long + "1.txt"}
    drive.edit("f", name="ok")
    setup.back_up(changed=2)
    assert all("/ok/" in entry["path"] for entry in setup.manifest().values())


def test_item_with_an_unknown_parent(setup: SharePointSetup, drive: FakeDrive) -> None:
    setup.back_up(added=3)
    drive.folder("late", "Late", "f1")
    drive.file("x", "x.txt", b"x", "late")
    drive.changes.remove("late")
    setup.back_up(added=1)
    assert f"{BASE}/Šećer/Late/x.txt" in setup.paths()
    drive.edit("late", name="Later")
    setup.back_up(changed=1)


# --- deletions


def test_deleted_file(setup: SharePointSetup, drive: FakeDrive) -> None:
    setup.back_up(added=3)
    files = setup.stored_files()
    drive.delete("plan")
    setup.back_up(deleted=1)
    line = setup.changes()[0]
    assert (line["op"], line["path"]) == ("deleted", f"sharepoint/{BASE}/Šećer/2026/Plan.docx")
    assert setup.stored_files() == files
    setup.check_reindex()


def test_deleted_folder(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    drive.delete("f1")
    setup.back_up(deleted=2)
    assert setup.paths() == [f"{BASE}/top.txt"]
    if not drive.report_children:  # only the top one is asked for
        assert sharepoint.requests("/items/") == ["/drives/d1/items/f1"]
    setup.back_up()


def test_file_moved_out_before_its_folder_is_deleted(
    setup: SharePointSetup, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    drive.edit("plan", parent=drive.root)
    drive.edit("f2", parent=drive.root)
    drive.edit("yellow", parent="f1")
    drive.delete("f1")
    setup.back_up(changed=1, deleted=1)
    assert setup.paths() == [f"{BASE}/Plan.docx", f"{BASE}/top.txt"]


def test_folder_deleted_and_restored(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    drive.delete("f1")
    setup.back_up(deleted=2)
    drive.restore("f1")
    setup.back_up(added=2)
    assert setup.files() == START
    assert sharepoint.downloads() == []
    setup.check_reindex()


def test_folder_deleted_and_restored_between_two_runs(
    setup: SharePointSetup, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    drive.delete("f1")
    drive.restore("f1")
    setup.back_up()
    assert setup.files() == START


def test_file_reported_inside_a_deleted_folder(setup: SharePointSetup, site: FakeSite) -> None:
    drive = site.drive("d1", report_children=False)
    drive.folder("f", "Folder")
    drive.file("a", "a.txt", b"1", "f")
    setup.back_up(added=1)
    drive.edit("a", content=b"2")
    drive.old_states = [drive.state("a")]
    drive.changes.pop()
    drive.delete("f")
    setup.back_up(deleted=1)


def test_folder_that_is_back_already(setup: SharePointSetup, drive: FakeDrive) -> None:
    """The delta query still says it is deleted, but it was restored a moment ago."""
    setup.back_up(added=3)
    drive.edit("f1", name="Šećer")
    drive.outdated = {"f1"}
    setup.back_up()
    assert setup.files() == START
    drive.outdated = set()
    drive.delete("f1")
    setup.back_up(deleted=2)


def test_new_folder_with_files_is_complete(setup: SharePointSetup, drive: FakeDrive) -> None:
    setup.back_up(added=3)
    drive.folder("n1", "New")
    drive.folder("n2", "Newer", "n1")
    for n in range(7):
        drive.file(f"n{n}x", f"{n}.txt", b"%d" % n, "n2")
    if not drive.report_children:
        drive.changes = [id for id in drive.changes if not id.endswith("x")]
    setup.back_up(added=7)


def test_deleted_library(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive, site: FakeSite
) -> None:
    other = site.drive("d2", "Other")
    other.file("o", "o.txt")
    setup.back_up(added=4)

    sharepoint.failures["^/drives/d1"] = DENIED
    del site.drives["d1"]
    setup.back_up(errors=1)
    sharepoint.failures.clear()
    setup.back_up(deleted=3)
    assert setup.paths() == ["sites_Prodaja/Other/o.txt"]


def test_library_that_is_no_longer_listed(
    setup: SharePointSetup, drive: FakeDrive, site: FakeSite
) -> None:
    setup.back_up(added=3)
    site.unlisted.add("d1")
    setup.back_up()
    assert setup.files() == START


def test_file_in_a_folder_that_cannot_be_found(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    drive.edit("plan", parent="ghost")
    drive.oldest_token = len(drive.changes)  # a complete listing, which could delete
    setup.back_up()
    assert setup.files() == START
    drive.folder("ghost", "Ghost")
    drive.changes.remove("ghost")
    setup.back_up(changed=1)  # the library is read again
    assert f"{BASE}/Ghost/Plan.docx" in setup.paths()


def test_file_moved_to_another_library(
    setup: SharePointSetup, drive: FakeDrive, site: FakeSite
) -> None:
    other = site.drive("d2", "Other")
    setup.back_up(added=3)
    drive.delete("top")
    other.file("top2", "top.txt", b"top")
    setup.back_up(added=1, deleted=1)


# --- failures


@pytest.mark.parametrize(
    "path", ["/sites/[^/]*/drives", "/drives/d1/root/delta", "/drives/d1/items/f1$"]
)
def test_failures_while_reading_delete_nothing(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive, path: str
) -> None:
    setup.back_up(added=3)
    drive.delete("f1")
    drive.edit("top", content=b"new")
    sharepoint.failures[path] = DENIED
    setup.back_up(errors=1)
    assert setup.files() == START
    sharepoint.failures.clear()
    setup.back_up(changed=1, deleted=2)


def test_failure_on_a_later_page(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    drive.page = 2
    ok = sharepoint.server._default
    sharepoint.server._default = lambda request: DENIED if "skip" in request.query else ok(request)
    setup.back_up(errors=1)
    sharepoint.server._default = ok
    setup.back_up(added=3)


def test_failed_download_is_tried_again(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    sharepoint.failures["plan/content"] = DENIED
    setup.back_up(added=2, errors=1)
    setup.back_up(errors=1)
    sharepoint.failures.clear()
    setup.back_up(added=1)

    drive.edit("plan", content=b"plan 2")
    drive.delete("top")
    drive.edit("f1", name="Sol")
    sharepoint.failures["plan/content"] = DENIED
    setup.back_up(changed=1, deleted=1, errors=1)  # certain within a library
    assert read_content(setup.data, setup.entry("plan")) == b"plan 1"
    sharepoint.failures.clear()
    setup.back_up(changed=1)
    assert setup.files() == {
        f"{BASE}/Sol/2026/Plan.docx": b"plan 2",
        f"{BASE}/Sol/2026/žuto #1 100%.txt": b"yellow",
    }
    setup.back_up()


def test_failed_download_does_not_delete_the_old_version(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    drive.edit("plan", content=b"plan 2")
    drive.oldest_token = len(drive.changes)  # a complete listing
    sharepoint.failures["plan/content"] = DENIED
    setup.back_up(errors=1)
    assert setup.files() == START


def test_file_deleted_before_its_download(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    drive.edit("plan", content=b"plan 2")
    ok = sharepoint.server._default

    def answer(request: object) -> Reply:
        if request.path.endswith("plan/content") and "plan" in drive.items:  # type: ignore[attr-defined]
            drive.delete("plan")
        return ok(request)  # type: ignore[arg-type]

    sharepoint.server._default = answer
    setup.back_up()
    assert setup.files() == START
    setup.back_up(deleted=1)


def test_broken_download_leaves_nothing_behind(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    setup.back_up(added=3)
    before = read_tree(setup.data / "store")
    drive.edit("plan", content=b"plan 2")
    sharepoint.cuts = [3] * 100
    setup.back_up(errors=1)
    assert read_tree(setup.data / "store") == before
    sharepoint.cuts = []
    setup.back_up(changed=1)


def test_failing_site_does_not_stop_others(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    sharepoint.site("/sites/Other").drive("d2").file("o", "o.txt")
    sharepoint.failures["2a,2b/drives"] = graph_error(403, "accessDenied")
    result = setup.back_up(added=3, errors=1)
    assert result.sites is not None
    assert [(site.name, site.errors) for site in result.sites] == [
        ("/sites/Other", 1),
        ("/sites/Prodaja", 0),
    ]


def test_unexpected_answers_are_errors_of_one_library(
    setup: SharePointSetup, site: FakeSite, drive: FakeDrive, caplog: pytest.LogCaptureFixture
) -> None:
    broken = site.drive("d2", "Other")
    broken.file("o", "Secret name")
    broken.items["o"].content = None
    broken.items["o"].facets = {"file": "Secret text"}
    setup.back_up(added=3, errors=1)
    assert "unexpected AttributeError in" in caplog.text
    assert "Secret" not in caplog.text


def test_interrupted_first_run_downloads_only_what_is_missing(
    setup: SharePointSetup, sharepoint: FakeSharePoint, site: FakeSite
) -> None:
    drive = site.drive("d1")
    for n in range(450):
        drive.file(f"i{n}", f"{n}.txt", b"%d" % n)

    client = setup.client()

    def stop(id: str) -> None:
        if len(sharepoint.host.received) > 400:
            client.stop()

    sharepoint.on_download = stop
    with pytest.raises(ClientStopped), setup.open() as archive:
        back_up(client, archive, None, [], setup.sites)
    sharepoint.on_download = lambda id: None
    setup.clock.advance(days=1)

    setup.back_up(added=450)
    assert 50 <= len(sharepoint.downloads()) < 300
    assert not list((setup.data / "store").rglob(".tmp-*"))


# --- things without content


def test_things_without_content(
    setup: SharePointSetup,
    sharepoint: FakeSharePoint,
    drive: FakeDrive,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = drive.root
    drive.put(FakeItem("nb", "Bilješke", root, facets={"package": {"type": "oneNote"}}))
    drive.file("one", "Odjeljak.one", b"section", "nb")
    remote = {"id": "r", "parentReference": {"driveId": "other"}, "webUrl": "https://x/r"}
    drive.put(FakeItem("sc", "Prečac", root, facets={"remoteItem": remote, "folder": {}}))
    drive.put(FakeItem("odd", "Nešto", root))
    drive.file("virus", "virus.exe", b"evil", facets={"malware": {"description": "x"}})

    result = setup.back_up(added=8)

    files = setup.files()
    notebook = json.loads(files[f"{BASE}/Bilješke.oneNote.json"])
    assert (notebook["id"], notebook["type"]) == ("nb", "oneNote")
    assert files[f"{BASE}/Bilješke/Odjeljak.one"] == b"section"
    assert json.loads(files[f"{BASE}/Prečac.shortcut.json"])["target"] == "other:r"
    assert f"{BASE}/Nešto.item.json" in files
    assert b"evil" not in read_tree(setup.data / "store").values()
    assert "malware" in caplog.text and "virus.exe" not in caplog.text
    assert "virus" not in sharepoint.downloads()
    assert result.sites is not None and result.sites[0].summary.placeholders == 4

    drive.edit("nb", name="Zapisi")
    result = setup.back_up(changed=2)
    assert f"{BASE}/Zapisi.oneNote.json" in setup.paths()
    assert f"{BASE}/Zapisi/Odjeljak.one" in setup.paths()
    assert result.sites is not None and result.sites[0].summary.placeholders == 4

    drive.edit("virus", facets={}, content=b"clean")  # Microsoft has changed its mind
    setup.back_up(changed=1)
    assert setup.files()[f"{BASE}/virus.exe"] == b"clean"

    drive.delete("nb")
    setup.back_up(deleted=2)
    setup.check_reindex()


# --- the archive as a whole


def test_view_and_gc(setup: SharePointSetup, drive: FakeDrive, tmp_path: Path) -> None:
    setup.back_up(added=3)
    drive.edit("f1", name="Sol")
    drive.edit("plan", content=b"plan 2")
    setup.back_up(changed=2)
    with setup.open() as archive:
        view = archive.view(setup.clock.now, tmp_path / "view")
        assert view.problems == []
        assert archive.gc().files == []
    assert {name.removeprefix("sharepoint/") for name in read_tree(tmp_path / "view")} == set(
        setup.paths()
    )


def test_logs_have_no_names_of_files(
    setup: SharePointSetup,
    sharepoint: FakeSharePoint,
    drive: FakeDrive,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sharepoint.failures["plan/content"] = DENIED
    drive.file("odd", "secret-odd.docx", b"1", sent=b"2")
    with caplog.at_level(logging.DEBUG):
        setup.back_up(added=3, errors=1)
        drive.edit("f1", name="secret-folder")
        drive.delete("top")
        setup.back_up(changed=1, deleted=1, errors=1)
    assert "sp:d1:plan" in caplog.text
    for private in ("Plan", "top.txt", "Šećer", "secret", "Dokumenti", "token", "127.0.0.1:0"):
        assert private not in caplog.text
