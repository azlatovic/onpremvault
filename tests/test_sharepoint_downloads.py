"""Downloading files from SharePoint: hashes, interruptions, large files, space and load."""

import errno
import logging
import os
import time
import tracemalloc
from collections.abc import Iterable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from archive_tools import archive_id, check_records, guard, read_tree
from backup_tools import Tokens
from crashing_disk import FailingDisk
from fake_graph import Received, Reply, graph_error
from fake_sharepoint import FakeDrive, FakeSharePoint, quickxor
from sharepoint_tools import SharePointSetup

from onpremvault.backup import FILES_AT_ONCE, back_up
from onpremvault.graph import client as client_module
from onpremvault.graph.client import GraphClient
from onpremvault.sharepoint.quickxor import QuickXorHash
from onpremvault.storage import Archive, ArchiveError
from onpremvault.storage.disk import Disk


@pytest.fixture
def sharepoint() -> Iterator[FakeSharePoint]:
    with FakeSharePoint() as fake:
        yield fake


@pytest.fixture
def setup(tmp_path: Path, sharepoint: FakeSharePoint) -> SharePointSetup:
    return SharePointSetup(tmp_path, sharepoint)


@pytest.fixture
def drive(sharepoint: FakeSharePoint) -> FakeDrive:
    return sharepoint.site("/sites/a").drive("d1")


def unverified(setup: SharePointSetup) -> dict[str, object]:
    meta = setup.entry("a")["meta"]
    return {name: value for name, value in meta.items() if name.startswith("hash_")}


# --- the hash


def test_mismatch_is_stored_and_marked(
    setup: SharePointSetup,
    sharepoint: FakeSharePoint,
    drive: FakeDrive,
    caplog: pytest.LogCaptureFixture,
) -> None:
    drive.file("a", "Tajna.docx", b"announced", sent=b"other bytes")
    drive.file("b", "b.txt", b"fine")

    result = setup.back_up(added=2)

    marks = {
        "hash_verified": False,
        "hash_graph": quickxor(b"announced"),
        "hash_computed": quickxor(b"other bytes"),
    }
    assert unverified(setup) == marks
    assert setup.files()["sites_a/Documents/Tajna.docx"] == b"other bytes"
    assert "hash_verified" not in setup.entry("b")["meta"]
    assert setup.entry("a")["source_version"] == f"{quickxor(b'announced')}:9"
    assert sorted(sharepoint.downloads()) == ["a", "a", "b"]
    assert "does not match the hash" in caplog.text and "Tajna" not in caplog.text
    assert result.sites is not None and result.sites[0].summary.unverified == 1

    result = setup.back_up()  # not downloaded every night
    assert sharepoint.downloads() == []
    assert result.sites is not None and result.sites[0].summary.unverified == 1

    drive.folder("f", "Folder")
    drive.edit("a", parent="f")
    setup.back_up(changed=1)
    assert sharepoint.downloads() == []
    assert unverified(setup) == marks

    drive.oldest_token = len(drive.changes)
    setup.back_up()
    assert unverified(setup) == marks

    drive.edit("a", content=b"good again", sent=None)
    result = setup.back_up(changed=1)
    assert unverified(setup) == {}
    assert result.sites is not None and result.sites[0].summary.unverified == 0
    setup.check_reindex()


def test_one_bad_transfer_is_repeated(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    drive.file("a", "a.txt", b"good", sent=b"bad!")

    def repair(id: str) -> None:
        if len(sharepoint.host.received) == 2:
            drive.items["a"].sent = None

    sharepoint.on_download = repair
    setup.back_up(added=1)
    assert unverified(setup) == {}
    assert setup.files() == {"sites_a/Documents/a.txt": b"good"}


def test_file_edited_during_the_backup(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    drive.file("a", "a.txt", b"old")
    ok = sharepoint.server._default

    def answer(request: Received) -> Reply:
        if request.path.endswith("a/content") and drive.items["a"].version == 1:
            drive.edit("a", content=b"new content")
        return ok(request)

    sharepoint.server._default = answer
    setup.back_up(added=1)
    assert unverified(setup) == {}
    assert setup.entry("a")["source_version"] == f"{quickxor(b'new content')}:11"
    setup.back_up()  # the change is reported now, but already stored
    assert sharepoint.downloads() == []


def test_file_without_a_hash(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    drive.file("a", "a.txt", b"content", hash=None)
    drive.file("empty", "empty.txt", b"", hash=None)
    setup.back_up(added=2)
    assert unverified(setup) == {
        "hash_verified": False,
        "hash_graph": None,
        "hash_computed": quickxor(b"content"),
    }
    assert "hash_verified" not in setup.entry("empty")["meta"]
    assert sorted(sharepoint.downloads()) == ["a", "empty"]
    setup.back_up()
    drive.edit("a", content=b"changed", hash=None)
    setup.back_up(changed=1)


# --- interruptions


@pytest.mark.parametrize("ranges", [True, False])
def test_broken_connections(
    setup: SharePointSetup,
    sharepoint: FakeSharePoint,
    drive: FakeDrive,
    monkeypatch: pytest.MonkeyPatch,
    ranges: bool,
) -> None:
    monkeypatch.setattr(client_module, "FILE_CHUNK", 100)
    content = os.urandom(5000)
    drive.file("a", "a.bin", content)
    sharepoint.cuts, sharepoint.ranges = [1000, 1500, 700], ranges
    setup.back_up(added=1)
    assert setup.files() == {"sites_a/Documents/a.bin": content}
    assert unverified(setup) == {}
    assert len(sharepoint.downloads()) == 4


@pytest.mark.parametrize("hash", ["", None], ids=["with hash", "without hash"])
def test_file_edited_between_two_parts(
    setup: SharePointSetup,
    sharepoint: FakeSharePoint,
    drive: FakeDrive,
    monkeypatch: pytest.MonkeyPatch,
    hash: str | None,
) -> None:
    """The parts do not fit together, which only the hash can tell; without one, start again."""
    monkeypatch.setattr(client_module, "FILE_CHUNK", 100)
    old, new = os.urandom(5000), os.urandom(5000)
    drive.file("a", "a.bin", old, hash=hash)
    sharepoint.cuts = [1000]
    sharepoint.on_download = lambda id: (
        drive.edit("a", content=new) if len(sharepoint.host.received) == 2 else None
    )
    setup.back_up(added=1)
    assert setup.files() == {"sites_a/Documents/a.bin": new}
    assert ("hash_verified" in unverified(setup)) == (hash is None)


# --- size


def test_large_file_needs_little_memory(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    chunk, count = os.urandom(1 << 20), 300
    digest = QuickXorHash()
    for _ in range(count):
        digest.update(chunk)
    drive.file("a", "video.mp4", b"x", hash=digest.digest(), facets={})
    drive.items["a"].facets = {"size": count << 20}

    def pieces() -> Iterable[bytes]:
        return (chunk for _ in range(count))

    sharepoint.host._default = lambda request: Reply(chunks=pieces, length=count << 20)
    tracemalloc.start()
    try:
        with setup.open() as archive:
            result = back_up(setup.client(), archive, None, [], setup.sites)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert (result.run.added, result.run.errors) == (1, 0)
    assert result.sites is not None
    assert (result.sites[0].summary.size, result.sites[0].summary.unverified) == (count << 20, 0)
    assert peak < 30 << 20


class SmallDisk(Disk):
    """Has room for ``size`` bytes."""

    def __init__(self, size: int) -> None:
        self.size = size

    def free_space(self, path: Path) -> int:
        root = next(parent for parent in (path, *path.parents) if parent.name == "data")
        return self.size - sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


def test_file_that_does_not_fit(
    setup: SharePointSetup, drive: FakeDrive, caplog: pytest.LogCaptureFixture
) -> None:
    drive.file("a", "large.bin", b"L" * 900_000)
    drive.file("b", "small.txt", b"small")
    setup.options["disk"] = SmallDisk(800_000)
    setup.back_up(added=1, errors=1)
    assert setup.paths() == ["sites_a/Documents/small.txt"]
    assert "not enough space for a file" in caplog.text and "large.bin" not in caplog.text
    setup.options["disk"] = SmallDisk(8_000_000)
    setup.back_up(added=1)


# --- load


def test_only_a_few_downloads_at_once(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    for name in "bcd":
        other = sharepoint.site(f"/sites/{name}").drive(f"d{name}")
        for n in range(15):
            other.file(f"{name}{n}", f"{n}.txt")
    for n in range(80):
        drive.file(f"i{n}", f"{n}.txt")
    sharepoint.delay = 0.01
    setup.back_up(added=125)
    assert 2 <= sharepoint.most_at_once <= FILES_AT_ONCE


def test_throttling_is_no_error(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    for n in range(10):
        drive.file(f"i{n}", f"{n}.txt")
    busy = graph_error(429, "activityLimitReached", Retry_After="5")
    sharepoint.once = [("/content", busy), ("/content", busy), ("/delta", busy), ("Sites", busy)]
    setup.back_up(added=10)


# --- disk errors


def test_disk_error_ends_the_run_soon(
    setup: SharePointSetup, sharepoint: FakeSharePoint, drive: FakeDrive
) -> None:
    """One download waits for an hour, as SharePoint asks; the disk fails during another one."""
    drive.file("a", "a.txt")
    drive.file("b", "b.txt")
    setup.open().close()

    class BrokenDisk(Disk):
        def create(self, path: Path, mode: int = 0o640):  # type: ignore[no-untyped-def]  # noqa: ANN202
            if "/store/" in str(path):
                time.sleep(0.3)
                raise OSError(errno.EIO, "Input/output error", str(path))
            return super().create(path, mode)

    sharepoint.failures["b/content"] = graph_error(503, "busy", Retry_After="3600")
    setup.options["disk"] = BrokenDisk()
    client = GraphClient(Tokens(), base_url=sharepoint.server.url)
    start = time.monotonic()
    with pytest.raises(OSError, match="Input/output"), setup.open() as archive:
        back_up(client, archive, None, [], setup.sites)
    assert time.monotonic() - start < 10
    assert not list(setup.data.glob("runs/*/run.json"))

    setup.options.clear()
    sharepoint.failures.clear()
    setup.clock.advance(days=1)
    setup.back_up(added=2)


def test_disk_errors_at_any_moment(tmp_path: Path, sharepoint: FakeSharePoint) -> None:
    drive = sharepoint.site("/sites/a").drive("d1")
    for n in range(6):
        drive.file(f"i{n}", f"{n}.txt", b"%d" % n)
    counter = FailingDisk()
    (tmp_path / "count").mkdir()
    first = SharePointSetup(tmp_path / "count", sharepoint)
    first.open().close()
    first.options["disk"] = counter
    first.back_up(added=6)
    assert counter.count > 30

    for number in range(1, counter.count, 3):
        folder = tmp_path / str(number)
        folder.mkdir()
        setup = SharePointSetup(folder, sharepoint)
        setup.open().close()
        setup.options["disk"] = FailingDisk(number)
        with pytest.raises((OSError, ArchiveError)), setup.open() as archive:
            result = back_up(setup.client(), archive, None, [], setup.sites)
            if result.run.problem:
                raise OSError(result.run.problem)
        if (setup.data / "runs").is_dir():
            check_records(setup.data)
        setup.options.clear()
        finished = bool(list(setup.data.glob("runs/*/run.json")))
        setup.clock.advance(days=1)
        setup.back_up(**({} if finished else {"added": 6}))
        assert set(read_tree(setup.data / "store").values()) == {b"%d" % n for n in range(6)}


def test_minimum_of_free_space_counts(setup: SharePointSetup, drive: FakeDrive) -> None:
    drive.file("a", "a.bin", b"L" * 500_000)
    setup.open().close()
    limits = replace(guard(archive_id(setup.data)), free_min=600_000)
    with Archive.open(
        setup.data, setup.index, guard=limits, disk=SmallDisk(1_000_000), clock=setup.clock
    ) as archive:
        result = back_up(setup.client(), archive, None, [], setup.sites)
    assert (result.run.added, result.run.errors) == (0, 1)


def test_logs_never_show_the_download_address(
    setup: SharePointSetup,
    sharepoint: FakeSharePoint,
    drive: FakeDrive,
    caplog: pytest.LogCaptureFixture,
) -> None:
    drive.file("a", "a.bin", b"x" * 300_000)
    sharepoint.cuts = [200_000, 0, 10]
    with caplog.at_level(logging.DEBUG):
        setup.back_up(added=1)
    assert "continuing after" in caplog.text
    assert "secret" not in caplog.text
    assert sharepoint.host.url not in caplog.text
