"""Receiving content in one thread and adding it to the run in another."""

import io
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from archive_tools import (
    START,
    Clock,
    archive_id,
    check_records,
    dump_index,
    guard,
    open_archive,
    read_changes,
    read_manifest,
    read_tree,
)

from onpremvault.storage import Archive, ArchiveError, Item, NotEnoughSpace, Run
from onpremvault.storage.disk import Disk

UNVERIFIED = {"hash_verified": False, "hash_graph": "G", "hash_computed": "C"}


def item(key: str = "a", version: str = "1", path: str = "", **meta: object) -> Item:
    return Item(key, "s", "file", path or f"folder/{key}.txt", START, version, meta)


class SmallDisk(Disk):
    """Tells how much space is free."""

    free: int | None = 1000

    def free_space(self, path: Path) -> int | None:
        return self.free


@pytest.fixture
def disk() -> SmallDisk:
    return SmallDisk()


@pytest.fixture
def data(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    return tmp_path / "data"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def archive(data: Path, tmp_path: Path, clock: Clock, disk: SmallDisk) -> Iterator[Archive]:
    with open_archive(data, tmp_path / "index", clock=clock, disk=disk) as archive:
        yield archive


def test_received_content_counts_only_once_it_is_added(archive: Archive, data: Path) -> None:
    run = archive.begin_run()
    kept, unwanted = run.receive(item("a")), run.receive(item("b"))
    kept.write(b"wrong")
    kept.restart()
    kept.write(b"12")
    kept.write(b"345")
    unwanted.write(b"x")
    assert all(name.startswith("folder/.tmp-") for name in read_tree(data / "store"))

    run.discard(unwanted)
    run.add(item("a"), kept)
    summary = run.finish_run()

    assert summary.added == 1
    assert read_tree(data / "store") == {"folder/a.txt": b"12345"}
    check_records(data)


def test_same_content_is_not_stored_twice(archive: Archive, data: Path, clock: Clock) -> None:
    run = archive.begin_run()
    run.put_item(item(), io.BytesIO(b"same"))
    run.finish_run()
    clock.advance(days=1)
    run = archive.begin_run()
    incoming = run.receive(item(version="2"))
    incoming.write(b"same")
    run.add(item(version="2"), incoming)
    run.finish_run()

    assert read_tree(data / "store") == {"folder/a.txt": b"same"}
    assert read_changes(data, run.run_id)[0]["content"] is False


def test_find(archive: Archive) -> None:
    run = archive.begin_run()
    assert run.find("a") is None
    run.put_item(item(), io.BytesIO(b"1"))
    assert run.find("a") == item()


# --- free space


def test_a_large_file_is_refused_and_the_run_goes_on(archive: Archive, disk: SmallDisk) -> None:
    run = archive.begin_run()
    with pytest.raises(NotEnoughSpace, match="not enough space"):
        run.receive(item("large"), 1001)
    run.add(item("small"), run.receive(item("small"), 1000))
    assert run.finish_run().items == 1


def test_files_in_progress_need_their_space(archive: Archive, disk: SmallDisk) -> None:
    run = archive.begin_run()
    first = run.receive(item("a"), 600)
    with pytest.raises(NotEnoughSpace):
        run.receive(item("b"), 401)
    first.write(b"x" * 500)
    disk.free = 500  # what was written is no longer free; 100 bytes are still to come
    with pytest.raises(NotEnoughSpace):
        run.receive(item("b"), 401)
    run.receive(item("b"), 400)
    run.discard(first)
    run.receive(item("c"), 100)


def test_the_minimum_stays_free(data: Path, tmp_path: Path, disk: SmallDisk) -> None:
    open_archive(data, tmp_path / "index").close()
    limits = replace(guard(archive_id(data)), free_min=300)
    with Archive.open(data, tmp_path / "index", guard=limits, disk=disk) as archive:
        run = archive.begin_run()
        with pytest.raises(NotEnoughSpace):
            run.receive(item(), 701)
        run.receive(item(), 700)


def test_unknown_space_is_no_obstacle(archive: Archive, disk: SmallDisk) -> None:
    disk.free = None
    archive.begin_run().receive(item(), 1 << 50)


# --- temporary files


def test_only_our_own_temporary_files_are_removed(
    archive: Archive, data: Path, tmp_path: Path, clock: Clock
) -> None:
    archive.begin_run().receive(item()).write(b"half")
    archive.close()
    left = [name for name in read_tree(data / "store") if ".tmp-" in name]
    others = ["folder/.tmp-1", "folder/.tmp-notes.txt", "folder/x.tmp-0123456789abcdef"]
    for name in others:
        (data / "store" / name).write_bytes(b"not ours")
    clock.advance(days=1)

    with open_archive(data, tmp_path / "index", clock=clock) as again:
        again.begin_run().finish_run()

    assert len(left) == 1
    assert sorted(read_tree(data / "store")) == sorted(others)


def test_a_closed_run_accepts_nothing(archive: Archive) -> None:
    run = archive.begin_run()
    incoming = run.receive(item())
    run.abandon()
    with pytest.raises(ArchiveError):
        run.add(item(), incoming)
    run.discard(incoming)  # still allowed
    assert not incoming.path.exists()


# --- fields that belong to the content


def store_unverified(run: Run) -> None:
    run.put_item(item(name="A", **UNVERIFIED), io.BytesIO(b"1"))


def meta(data: Path, run: Run) -> dict[str, object]:
    return read_manifest(data, run.run_id)["a"]["meta"]


def test_content_fields_stay_with_the_content(
    archive: Archive, data: Path, tmp_path: Path, clock: Clock
) -> None:
    first = archive.begin_run()
    store_unverified(first)
    summary = first.finish_run()
    assert summary.scopes["s"].unverified == 1

    clock.advance(days=1)
    moved = archive.begin_run()
    assert moved.reuse(item(path="new/a.txt", name="B"))
    assert moved.finish_run().scopes["s"].unverified == 1
    assert meta(data, moved) == {"name": "B", **UNVERIFIED}

    clock.advance(days=1)
    edited = archive.begin_run()
    edited.put_item(item(version="2", name="B"), io.BytesIO(b"2"))
    assert edited.finish_run().scopes["s"].unverified == 0
    assert meta(data, edited) == {"name": "B"}

    clock.advance(days=1)
    restored = archive.begin_run()
    assert restored.reuse(item(name="B"))
    restored.finish_run()
    assert meta(data, restored) == {"name": "B", **UNVERIFIED}
    check_records(data)

    live = dump_index(tmp_path / "index")
    assert archive.reindex().problems == []
    assert dump_index(tmp_path / "index") == live


@pytest.mark.parametrize("lose_index", [False, True])
def test_content_fields_survive_an_interrupted_run(
    archive: Archive, data: Path, tmp_path: Path, clock: Clock, lose_index: bool
) -> None:
    run = archive.begin_run()
    store_unverified(run)
    list(run.items("s"))  # commits the batch
    archive.close()
    if lose_index:
        for path in (tmp_path / "index").iterdir():
            path.unlink()
    clock.advance(days=1)

    with open_archive(data, tmp_path / "index", clock=clock) as again:
        run = again.begin_run()
        assert run.reuse(item(name="B"))
        run.finish_run()

    assert meta(data, run) == {"name": "B", **UNVERIFIED}


def test_an_index_from_before_these_fields_still_works(
    archive: Archive, tmp_path: Path, clock: Clock
) -> None:
    run = archive.begin_run()
    run.put_item(item(), io.BytesIO(b"1"))
    run.set_delta_link("s", "link")
    run.finish_run()
    archive.close()
    with sqlite3.connect(tmp_path / "index/index.sqlite") as db:
        db.execute("DROP TABLE content_meta")
    clock.advance(days=1)

    assert archive.get_delta_link("s") == "link"
    run = archive.begin_run()
    assert run.reuse(item())
    assert run.finish_run().changed == 0


def test_placeholders_are_counted(archive: Archive) -> None:
    run = archive.begin_run()
    run.put_item(replace(item(), kind="placeholder"), io.BytesIO(json.dumps({}).encode()))
    run.put_item(item("b"), io.BytesIO(b"1"))
    scope = run.finish_run().scopes["s"]
    assert (scope.items, scope.placeholders, scope.unverified) == (2, 1, 0)
