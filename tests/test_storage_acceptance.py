"""Acceptance tests for milestone M3 (docs/PHASE1.md), written before the code."""

import errno
import hashlib
import io
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from archive_tools import (
    START,
    Clock,
    archive_id,
    check_records,
    content_path,
    dump_index,
    index_rows,
    read_changes,
    read_content,
    read_manifest,
    read_tree,
    stored_contents,
)
from archive_tools import open_archive as open_test_archive

if TYPE_CHECKING:
    from onpremvault.storage import Archive, Item


@pytest.fixture(params=["auto", "off", "links fail"])
def hardlinks(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Every test runs with hardlinks, without them, and on a filesystem that refuses them."""
    if request.param != "links fail":
        return request.param

    def refuse(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", refuse)
    return "auto"


@pytest.fixture
def data(tmp_path: Path) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    return path


@pytest.fixture
def index(tmp_path: Path) -> Path:
    return tmp_path / "index"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def open_archive(data: Path, index: Path, clock: Clock, hardlinks: str) -> Callable[..., "Archive"]:
    def open_(**options: Any) -> "Archive":  # noqa: ANN401
        return open_test_archive(data, index, hardlinks=hardlinks, clock=clock, **options)

    return open_


def item(key: str, path: str, *, version: str = "1", scope: str = "library", **meta: str) -> "Item":
    from onpremvault.storage import Item

    return Item(
        key=key,
        scope=scope,
        kind="file",
        path=path,
        modified=START,
        source_version=version,
        meta=meta,
    )


def put(archive: "Archive", contents: dict[str, bytes], *, version: str = "1") -> str:
    """Store ``contents`` (path -> bytes, the path is also the key) in one run."""
    run = archive.begin_run()
    for path, content in contents.items():
        run.put_item(item(path, path, version=version), io.BytesIO(content))
    return run.finish_run().run_id


def test_deleted_item_stays_in_store(
    open_archive: Callable[..., "Archive"], data: Path, clock: Clock
) -> None:
    with open_archive() as archive:
        first = put(archive, {"docs/a.txt": b"keep me", "docs/b.txt": b"other"})
        clock.advance(days=1)
        run = archive.begin_run()
        run.mark_deleted("docs/a.txt")
        second = run.finish_run().run_id

    assert read_manifest(data, first).keys() == {"docs/a.txt", "docs/b.txt"}
    assert read_manifest(data, second).keys() == {"docs/b.txt"}
    assert read_changes(data, second) == [
        {
            "op": "deleted",
            "key": "docs/a.txt",
            "kind": "file",
            "path": "docs/a.txt",
            "store": "docs/a.txt",
            "sha256": hashlib.sha256(b"keep me").hexdigest(),
        }
    ]
    assert (data / "store/docs/a.txt").read_bytes() == b"keep me"


def test_changed_file_keeps_its_old_version(
    open_archive: Callable[..., "Archive"], data: Path, clock: Clock
) -> None:
    versions = [b"version one", b"version two", b"version three"]
    runs = []
    with open_archive() as archive:
        for number, content in enumerate(versions, start=1):
            runs.append(put(archive, {"docs/Plan.docx": content}, version=str(number)))
            clock.advance(days=1)

    # The first version keeps the plain name; the others have the run and hash in theirs.
    names = ["Plan.docx"] + [
        f"Plan.{run_id}.{hashlib.sha256(content).hexdigest()[:12]}.docx"
        for run_id, content in zip(runs[1:], versions[1:], strict=True)
    ]
    assert read_tree(data / "store/docs") == dict(zip(names, versions, strict=True))
    assert len(check_records(data)) == 3
    for run_id, content in zip(runs, versions, strict=True):
        assert read_content(data, read_manifest(data, run_id)["docs/Plan.docx"]) == content


def test_reindex_reproduces_the_index(
    open_archive: Callable[..., "Archive"], index: Path, clock: Clock
) -> None:
    with open_archive() as archive:
        put(archive, {"a": b"a1", "b": b"b1", "c": b"c1"})
        clock.advance(days=1)

        run = archive.begin_run()
        run.put_item(item("a", "a", version="2"), io.BytesIO(b"a2"))
        run.reuse(item("b", "renamed/b", subject="Š"))
        run.mark_deleted("c")
        run.finish_run()
        clock.advance(days=1)

        run = archive.begin_run()
        run.put_item(item("c", "c", version="2"), io.BytesIO(b"c2"))
        run.record_error("a", "download failed")
        run.finish_run()

        live = dump_index(index)
        archive.reindex()
        assert dump_index(index) == live
        assert len(live["items"]) == 6
        assert len(live["runs"]) == 3

    for file in index.iterdir():
        file.unlink()
    with open_archive() as archive:
        archive.reindex()
    assert dump_index(index) == live


def test_view_reproduces_an_earlier_run(
    open_archive: Callable[..., "Archive"], data: Path, clock: Clock, tmp_path: Path, hardlinks: str
) -> None:
    first_state = {"docs/a.txt": b"a1", "docs/čšž/b.txt": b"b1", "c.txt": b"c1"}
    with open_archive() as archive:
        first = put(archive, first_state)
        first_time = clock.now
        clock.advance(days=1)
        run = archive.begin_run()
        run.put_item(item("docs/a.txt", "docs/a.txt", version="2"), io.BytesIO(b"a2"))
        run.reuse(item("docs/čšž/b.txt", "moved/b.txt"))
        run.mark_deleted("c.txt")
        run.finish_run()

        archive.view(first_time, tmp_path / "before")
        archive.view(clock.now, tmp_path / "after")

    assert read_tree(tmp_path / "before") == first_state
    assert read_tree(tmp_path / "after") == {"docs/a.txt": b"a2", "moved/b.txt": b"b1"}

    source = content_path(data, read_manifest(data, first)["docs/a.txt"])
    linked = (tmp_path / "before/docs/a.txt").samefile(source)
    links_work = hardlinks == "auto" and os.link.__name__ == "link"
    assert linked == links_work


CRASHING_RUN = """
import io, os, sys
from datetime import UTC, datetime
from pathlib import Path
from onpremvault.storage import Archive, Guard, Item

data, index, archive_id, hardlinks, started = sys.argv[1:]
now = datetime.fromisoformat(started)
guard = Guard(archive_id, 'tenant', allow_unmounted=True, free_warn=0, free_min=0)
archive = Archive.open(Path(data), Path(index), guard=guard, hardlinks=hardlinks, clock=lambda: now)
run = archive.begin_run()
for n in range(250):
    item = Item(key=f"k{n}", scope="library", kind="file", path=f"new/{n}.txt",
                modified=now, source_version="1", meta={})
    run.put_item(item, io.BytesIO(b"content %d" % n))
os._exit(9)
"""


def test_crash_in_the_middle_of_a_batch(
    open_archive: Callable[..., "Archive"], data: Path, index: Path, clock: Clock, hardlinks: str
) -> None:
    with open_archive() as archive:
        first = put(archive, {"old.txt": b"old"})
        before = dump_index(index)
    clock.advance(days=1)

    arguments = [str(data), str(index), str(archive_id(data)), hardlinks, clock.now.isoformat()]
    crashed = subprocess.run([sys.executable, "-c", CRASHING_RUN, *arguments], timeout=60)
    assert crashed.returncode == 9

    [interrupted] = [path.name for path in (data / "runs").iterdir() if path.name != first]
    assert not (data / "runs" / interrupted / "run.json").exists()
    recorded = read_changes(data, interrupted)
    assert 200 <= len(recorded) < 250
    for change in recorded:
        read_content(data, change)  # every recorded line has its complete content

    clock.advance(days=1)
    with open_archive() as archive:
        assert dump_index(index) == before
        run = archive.begin_run()
        downloads = 0
        for n in range(250):
            new = item(f"k{n}", f"new/{n}.txt")
            if not run.reuse(new):
                downloads += 1
                run.put_item(new, io.BytesIO(b"content %d" % n))
        finished = run.finish_run().run_id

    assert downloads == 250 - len(recorded)
    manifest = read_manifest(data, finished)
    assert len(manifest) == 251
    assert read_content(data, manifest["old.txt"]) == b"old"
    for n in range(250):
        assert read_content(data, manifest[f"k{n}"]) == b"content %d" % n
    assert not list((data / "store").rglob(".tmp-*"))


@pytest.mark.parametrize("source", ["delta", "complete listing"])
@pytest.mark.parametrize("order", ["old folder first", "new folder first"])
def test_mail_moved_between_folders_is_not_deleted(
    open_archive: Callable[..., "Archive"],
    data: Path,
    index: Path,
    clock: Clock,
    order: str,
    source: str,
) -> None:
    with open_archive() as archive:
        run = archive.begin_run()
        for key in ("moved", "gone"):
            run.put_item(item(key, f"inbox/{key}.eml", scope="inbox"), io.BytesIO(key.encode()))
        first = run.finish_run().run_id
        clock.advance(days=1)

        run = archive.begin_run()

        def old_folder() -> None:
            if source == "delta":
                run.mark_deleted("moved")
                run.mark_deleted("gone")
            else:
                run.scope_complete("inbox")

        def new_folder() -> None:
            assert run.reuse(item("moved", "archive/moved.eml", scope="archive"))
            if source == "complete listing":
                run.scope_complete("archive")

        steps = [old_folder, new_folder]
        for step in steps if order == "old folder first" else reversed(steps):
            step()
        second = run.finish_run().run_id

    manifest = read_manifest(data, second)
    assert manifest.keys() == {"moved"}
    assert manifest["moved"]["path"] == "archive/moved.eml"
    assert read_content(data, manifest["moved"]) == b"moved"
    deleted = [change["key"] for change in read_changes(data, second) if change["op"] == "deleted"]
    assert deleted == ["gone"]
    sha256 = hashlib.sha256(b"moved").hexdigest()
    assert index_rows(index, "moved") == [(sha256, first, second), (sha256, second, None)]


def test_pruning_keeps_content_and_history(
    open_archive: Callable[..., "Archive"], data: Path, index: Path, clock: Clock
) -> None:
    from onpremvault.storage import Retention

    contents = [b"content of day %d" % day for day in range(6)]
    runs = []
    with open_archive(retention=Retention(daily=2, weekly=0, monthly=0)) as archive:
        for day, content in enumerate(contents):
            runs.append(put(archive, {"a": content}, version=str(day)))
            assert stored_contents(data) == set(contents[: day + 1])
            clock.advance(days=1)
        live = dump_index(index)
        archive.reindex()
        assert dump_index(index) == live

    for run_id in runs[:-2]:
        kept = {path.name for path in (data / "runs" / run_id).iterdir()}
        assert kept == {"run.json", "changes.jsonl"}
    for run_id in runs[-2:]:
        read_manifest(data, run_id)

    # Content that existed only in pruned runs is still in the index and can be found.
    hashes = [hashlib.sha256(content).hexdigest() for content in contents]
    assert index_rows(index, "a") == list(zip(hashes, runs, [*runs[1:], None], strict=True))
    for run_id, content in zip(runs, contents, strict=True):
        assert [read_content(data, change) for change in read_changes(data, run_id)] == [content]
