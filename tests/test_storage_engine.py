"""Detailed behaviour of runs, the store and the index."""

import io
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from archive_tools import (
    START,
    Clock,
    check_records,
    dump_index,
    index_rows,
    read_changes,
    read_content,
    read_manifest,
    read_tree,
    stored_contents,
)

from onpremvault.storage import Archive, ArchiveError, ArchiveLocked, Item, Run
from onpremvault.storage.writer import Batch


def item(key: str, path: str | None = None, *, version: str = "1", scope: str = "s") -> Item:
    return Item(key, scope, "file", path or key, START, version)


def put(run: Run, key: str, content: bytes, path: str | None = None, **options: str) -> None:
    run.put_item(item(key, path, **options), io.BytesIO(content))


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
def archive(data: Path, index: Path, clock: Clock) -> Iterator[Archive]:
    with Archive.open(data, index, clock=clock) as opened:
        yield opened
        opened.close()


@pytest.fixture
def one_run(archive: Archive, clock: Clock) -> Callable[..., str]:
    """Run ``steps`` in a run of its own, a day after the previous one."""

    def execute(steps: Callable[[Run], object]) -> str:
        run = archive.begin_run()
        steps(run)
        run_id = run.finish_run().run_id
        clock.advance(days=1)
        return run_id

    return execute


OneRun = Callable[[Callable[[Run], object]], str]


class Unreadable(io.RawIOBase):
    def readable(self) -> bool:
        return True

    def readinto(self, buffer: object) -> int:
        raise ConnectionError("download interrupted")


# --- writing


def test_modes_do_not_depend_on_the_umask(one_run: OneRun, data: Path) -> None:
    previous = os.umask(0o077)
    try:
        run_id = one_run(lambda run: put(run, "a/b/c.txt", b"x"))
    finally:
        os.umask(previous)

    assert (data / "store/a/b/c.txt").stat().st_mode & 0o777 == 0o444
    for folder in ("store", "store/a", "store/a/b", "runs", f"runs/{run_id}", ".system"):
        assert (data / folder).stat().st_mode & 0o777 == 0o750
    for file in ("run.json", "changes.jsonl", "manifest.jsonl.gz"):
        assert (data / "runs" / run_id / file).stat().st_mode & 0o777 == 0o444


def test_modification_time_is_kept(one_run: OneRun, data: Path) -> None:
    one_run(lambda run: put(run, "a", b"x"))

    assert (data / "store/a").stat().st_mtime == START.timestamp()


def test_unchanged_content_is_stored_once(one_run: OneRun, data: Path) -> None:
    one_run(lambda run: put(run, "a", b"same"))
    unchanged = one_run(lambda run: put(run, "a", b"same"))
    new_version = one_run(lambda run: put(run, "a", b"same", version="2"))

    assert read_changes(data, unchanged) == []
    [change] = read_changes(data, new_version)
    assert (change["op"], change["content"], change["source_version"]) == ("changed", False, "2")
    assert list(read_tree(data / "store")) == ["a"]


def test_content_changes_back(one_run: OneRun, data: Path) -> None:
    contents = [b"A", b"B", b"A"]
    runs = [
        one_run(lambda run, c=content, n=n: put(run, "a", c, version=str(n)))
        for n, content in enumerate(contents)
    ]

    assert (data / "store/a").read_bytes() == b"A"
    assert len(read_tree(data / "store")) == 2
    check_records(data)
    assert [read_content(data, read_manifest(data, run)["a"]) for run in runs] == contents


def test_content_changes_back_within_a_run(one_run: OneRun, data: Path) -> None:
    def steps(run: Run) -> None:
        for content in (b"A", b"B", b"A", b"B"):
            put(run, "a", content)

    run_id = one_run(steps)

    assert read_content(data, read_manifest(data, run_id)["a"]) == b"B"
    assert stored_contents(data) == {b"A", b"B"}
    assert len(read_tree(data / "store")) == 2


def test_two_items_with_one_path(one_run: OneRun, archive: Archive, data: Path) -> None:
    def steps(run: Run) -> None:
        put(run, "1", b"one", "docs/x.txt")
        put(run, "2", b"two", "docs/x.txt")
        put(run, "3", b"three", "docs/X.txt")

    run_id = one_run(steps)

    manifest = read_manifest(data, run_id)
    assert [read_content(data, manifest[key]) for key in "123"] == [b"one", b"two", b"three"]
    archive.view(START, data.parent / "view")
    view = read_tree(data.parent / "view")
    assert sorted(view.values()) == [b"one", b"three", b"two"]
    assert len({name.lower() for name in view}) == 3


def test_identical_items_with_one_path(one_run: OneRun, data: Path) -> None:
    def first(run: Run) -> None:
        put(run, "1", b"same", "x")
        put(run, "2", b"same", "x")

    before = one_run(first)
    after = one_run(lambda run: put(run, "2", b"new", "x", version="2"))

    for run_id, contents in ((before, [b"same", b"same"]), (after, [b"same", b"new"])):
        manifest = read_manifest(data, run_id)
        assert [read_content(data, manifest[key]) for key in "12"] == contents


def test_swapped_names(one_run: OneRun, archive: Archive, data: Path, clock: Clock) -> None:
    def create(run: Run) -> None:
        put(run, "1", b"one", "a")
        put(run, "2", b"two", "b")

    def swap(run: Run) -> None:
        assert run.reuse(item("1", "b"))
        assert run.reuse(item("2", "a"))

    def change(run: Run) -> None:
        put(run, "1", b"one, new", "b", version="2")

    for steps in (create, swap, change):
        one_run(steps)

    archive.view(START, data.parent / "before")
    archive.view(clock.now, data.parent / "after")
    assert read_tree(data.parent / "before") == {"a": b"one", "b": b"two"}
    assert read_tree(data.parent / "after") == {"a": b"two", "b": b"one, new"}


def test_folder_replaces_file_and_back(one_run: OneRun, archive: Archive, data: Path) -> None:
    def file_to_folder(run: Run) -> None:
        run.mark_deleted("file")
        put(run, "inner", b"inner", "x/y")

    def folder_to_file(run: Run) -> None:
        run.mark_deleted("inner")
        put(run, "file2", b"file2", "x")
        put(run, "file3", b"file3", "z")
        put(run, "inner2", b"inner2", "z/y")

    runs = [
        one_run(steps)
        for steps in (lambda run: put(run, "file", b"file", "x"), file_to_folder, folder_to_file)
    ]

    contents = [
        {key: read_content(data, entry) for key, entry in read_manifest(data, run).items()}
        for run in runs
    ]
    assert contents == [
        {"file": b"file"},
        {"inner": b"inner"},
        {"file2": b"file2", "file3": b"file3", "inner2": b"inner2"},
    ]
    archive.view(START.replace(year=2027), data.parent / "view")
    assert sorted(read_tree(data.parent / "view").values()) == [b"file2", b"file3", b"inner2"]


@pytest.mark.parametrize("left_behind", [b"new", b"something else"])
def test_unknown_file_in_the_way(one_run: OneRun, data: Path, left_behind: bytes) -> None:
    """A crash can leave a file that no record names: it is used if equal, and else stays."""
    one_run(lambda run: put(run, "a", b"old", "docs/a"))
    (data / "store/docs/b").write_bytes(left_behind)
    inode = (data / "store/docs/b").stat().st_ino

    run_id = one_run(lambda run: put(run, "b", b"new", "docs/b"))

    assert read_content(data, read_manifest(data, run_id)["b"]) == b"new"
    assert stored_contents(data) == {b"old", b"new", left_behind}
    assert len(read_tree(data / "store")) == len({b"old", b"new", left_behind})
    assert (data / "store/docs/b").read_bytes() == left_behind
    assert (data / "store/docs/b").stat().st_ino == inode
    check_records(data)


@pytest.mark.parametrize("kind", ["symlink", "folder", "broken symlink"])
def test_something_else_in_the_way(one_run: OneRun, data: Path, kind: str) -> None:
    (data / "store/docs").mkdir(parents=True)
    (data / "outside").write_bytes(b"new")
    if kind == "folder":
        (data / "store/docs/b").mkdir()
    else:
        target = "outside" if kind == "symlink" else "nowhere"
        (data / "store/docs/b").symlink_to(data / target)

    run_id = one_run(lambda run: put(run, "b", b"new", "docs/b"))

    assert read_manifest(data, run_id)["b"]["store"] != "docs/b"
    check_records(data)


def test_version_names_do_not_collide(
    one_run: OneRun, archive: Archive, data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contents whose version names are equal, by hash prefix or by shortening, stay apart."""
    from onpremvault.storage import names

    monkeypatch.setattr(names, "HASH_DIGITS", 0)
    long = "x" * 178

    def steps(run: Run) -> None:
        for n in range(4):
            put(run, "same", b"same %d" % n, "docs/same.txt", version=str(n))
            for end in "ab":  # equal once they are shortened for the suffix
                put(run, end, b"%s %d" % (end.encode(), n), f"docs/{long}{end}", version=str(n))

    run_id = one_run(steps)

    assert len(check_records(data)) == len(read_tree(data / "store")) == 12
    manifest = read_manifest(data, run_id)
    assert read_content(data, manifest["same"]) == b"same 3"
    assert read_content(data, manifest["a"]) == b"a 3"
    assert read_content(data, manifest["b"]) == b"b 3"
    assert all(len(path.name.encode()) <= 180 for path in (data / "store/docs").iterdir())
    assert archive.gc().files == []


def test_missing_content_is_restored_but_never_replaced(one_run: OneRun, data: Path) -> None:
    """A recorded place stays reserved for its content, even if the file has disappeared."""
    one_run(lambda run: put(run, "a", b"first"))
    (data / "store/a").unlink()

    one_run(lambda run: put(run, "a", b"second", version="2"))
    assert not (data / "store/a").exists()

    one_run(lambda run: put(run, "a", b"first", version="3"))
    assert (data / "store/a").read_bytes() == b"first"
    check_records(data)


def test_damaged_content_is_stored_again_under_a_new_name(one_run: OneRun, data: Path) -> None:
    one_run(lambda run: put(run, "a", b"first"))
    (data / "store/a").chmod(0o644)
    (data / "store/a").write_bytes(b"fir")

    run_id = one_run(lambda run: put(run, "a", b"first", version="2"))

    entry = read_manifest(data, run_id)["a"]
    assert entry["store"] != "a"
    assert read_content(data, entry) == b"first"
    assert (data / "store/a").read_bytes() == b"fir"


def test_stored_files_never_change(one_run: OneRun, archive: Archive, data: Path) -> None:
    """After every kind of change, each file is still the same one at the same place."""

    def files() -> dict[str, tuple[int, int, bytes]]:
        return {
            str(path.relative_to(data)): (
                path.stat().st_ino,
                path.stat().st_mtime_ns,
                path.read_bytes(),
            )
            for path in (data / "store").rglob("*")
            if path.is_file()
        }

    steps: list[Callable[[Run], object]] = [
        lambda run: [put(run, "a", b"a1", "in/a"), put(run, "b", b"b1", "in/b")],
        lambda run: run.reuse(item("a", "moved/a")),
        lambda run: put(run, "a", b"a2", "in/a", version="2"),
        lambda run: [put(run, "a", b"a3", "in/b", version="3"), run.mark_deleted("b")],
        lambda run: put(run, "c", b"c1", "in/a"),
        lambda run: put(run, "a", b"a1", "in/a", version="4"),
        lambda run: run.scope_complete("s"),
    ]
    before: dict[str, tuple[int, int, bytes]] = {}
    for step in steps:
        one_run(step)
        after = files()
        assert before.items() <= after.items()
        before = after
        check_records(data)
        assert archive.gc().files == []
        assert archive.reindex().problems == []
    assert sorted(content for *_, content in before.values()) == [b"a1", b"a2", b"a3", b"b1", b"c1"]


def test_paths_are_sanitised(one_run: OneRun, data: Path) -> None:
    one_run(lambda run: put(run, "a", b"x", "../a:b/.tmp-x/č?.txt"))

    assert list(read_tree(data / "store")) == ["_/a_b/_.tmp-x/č_.txt"]


def test_failed_download_changes_nothing(one_run: OneRun, data: Path) -> None:
    one_run(lambda run: put(run, "a", b"old"))

    def steps(run: Run) -> None:
        with pytest.raises(ConnectionError):
            run.put_item(item("a", version="2"), io.BufferedReader(Unreadable()))
        run.record_error("a", "download interrupted")
        run.scope_complete("s")

    run_id = one_run(steps)

    assert read_content(data, read_manifest(data, run_id)["a"]) == b"old"
    assert not list((data / "store").rglob(".tmp-*"))


def test_batch_is_committed_after_two_seconds(archive: Archive, data: Path) -> None:
    run = archive.begin_run()
    now = [0.0]
    run._batch = Batch(
        run._disk, data / "store", run.run_id, run._index, run._record, lambda: now[0]
    )
    for seconds, recorded in ((0.0, 0), (1.9, 0), (2.0, 3), (3.0, 3)):
        now[0] = seconds
        put(run, str(seconds), b"x")
        assert len(read_changes(data, run.run_id)) == recorded


def test_several_threads(archive: Archive, data: Path) -> None:
    run = archive.begin_run()

    def work(worker: int) -> None:
        for n in range(100):
            put(run, f"{worker}/{n % 5}/{n}", b"%d-%d" % (worker, n))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    summary = run.finish_run()

    manifest = read_manifest(data, summary.run_id)
    assert summary.added == len(manifest) == 400
    assert all(
        read_content(data, manifest[f"{w}/{n % 5}/{n}"]) == b"%d-%d" % (w, n)
        for w in range(4)
        for n in range(100)
    )


# --- deletions and reuse


def test_silence_does_not_delete(one_run: OneRun, data: Path) -> None:
    one_run(lambda run: [put(run, key, b"x") for key in "abc"])
    run_id = one_run(lambda run: None)

    assert read_manifest(data, run_id).keys() == {"a", "b", "c"}


def test_complete_scope_deletes_only_its_own_missing_items(one_run: OneRun, data: Path) -> None:
    def create(run: Run) -> None:
        for key in ("s/1", "s/2", "s/3", "t/1"):
            put(run, key, b"x", scope=key[0])

    def listing(run: Run) -> None:
        run.mark_present("s/1")
        run.record_error("s/2", "failed")
        put(run, "s/4", b"new")
        run.scope_complete("s")

    one_run(create)
    run_id = one_run(listing)

    assert read_manifest(data, run_id).keys() == {"s/1", "s/2", "s/4", "t/1"}


def test_unknown_items(archive: Archive) -> None:
    run = archive.begin_run()

    with pytest.raises(KeyError):
        run.mark_present("unknown")
    run.mark_deleted("unknown")

    summary = run.finish_run()
    assert (summary.items, summary.deleted) == (0, 0)


def test_deleted_item_returns_without_download(one_run: OneRun, data: Path, index: Path) -> None:
    first = one_run(lambda run: put(run, "a", b"x"))
    second = one_run(lambda run: run.mark_deleted("a"))
    third = one_run(lambda run: run.reuse(item("a")) or pytest.fail("not reused"))

    assert read_content(data, read_manifest(data, third)["a"]) == b"x"
    assert [row[1:] for row in index_rows(index, "a")] == [(first, second), (third, None)]
    assert len(read_tree(data / "store")) == 1


def test_reuse_needs_the_same_source_version(archive: Archive) -> None:
    run = archive.begin_run()
    put(run, "a", b"x")

    assert run.reuse(item("a"))
    assert not run.reuse(item("a", version="2"))
    assert not run.reuse(item("b"))


# --- runs


def test_run_ids(archive: Archive, clock: Clock) -> None:
    ids = [archive.begin_run().finish_run().run_id for _ in range(3)]
    clock.advance(minutes=1)
    ids.append(archive.begin_run().finish_run().run_id)

    assert ids == ["2026-12-22_0030", "2026-12-22_0030-02", "2026-12-22_0030-03", "2026-12-22_0031"]
    assert ids == sorted(ids)


def test_clock_set_back(one_run: OneRun, archive: Archive, clock: Clock) -> None:
    one_run(lambda run: None)
    clock.advance(days=-2)

    with pytest.raises(ArchiveError, match="the clock says"):
        archive.begin_run()


def test_second_writer_is_refused(archive: Archive, data: Path, tmp_path: Path) -> None:
    run = archive.begin_run()

    with Archive.open(data, tmp_path / "other", clock=Clock()) as other:
        with pytest.raises(ArchiveLocked):
            other.begin_run()
        run.finish_run()
        other.begin_run()


def test_lock_is_free_after_the_writer_is_killed(archive: Archive, data: Path) -> None:
    (data / ".system").mkdir()
    code = (
        "import sys, time; from pathlib import Path\n"
        "from onpremvault.storage.lock import WriterLock\n"
        "WriterLock(Path(sys.argv[1])).acquire(); print('locked', flush=True); time.sleep(60)"
    )
    lock = str(data / ".system/lock")
    with subprocess.Popen([sys.executable, "-c", code, lock], stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        assert process.stdout.readline() == b"locked\n"
        with pytest.raises(ArchiveLocked):
            archive.begin_run()
        process.kill()
    archive.begin_run()


def test_finished_run_is_closed(archive: Archive) -> None:
    run = archive.begin_run()
    run.finish_run()

    with pytest.raises(ArchiveError, match="no longer open"):
        run.mark_deleted("a")


def test_added_folder(one_run: OneRun, data: Path) -> None:
    one_run(lambda run: [put(run, "a", b"a"), put(run, "b", b"b")])

    def steps(run: Run) -> None:
        put(run, "c/d", b"new")
        run.reuse(item("a", "renamed"))

    run_id = one_run(steps)

    added = data / "runs" / run_id / "added"
    assert read_tree(added) == {"c/d": b"new"}
    assert (added / "c/d").samefile(data / "store/c/d")


# --- index


def test_missing_data_disk_leaves_the_index_alone(
    one_run: OneRun, archive: Archive, data: Path, index: Path, clock: Clock
) -> None:
    one_run(lambda run: put(run, "a", b"x"))
    before = dump_index(index)
    data.rename(data.with_name("elsewhere"))
    data.mkdir()

    with pytest.raises(ArchiveError, match="right disk"):
        archive.begin_run()
    with pytest.raises(ArchiveError, match="right disk"):
        archive.reindex()
    assert dump_index(index) == before


def test_other_schema_version_is_rebuilt(
    one_run: OneRun, archive: Archive, data: Path, index: Path, clock: Clock
) -> None:
    import sqlite3

    one_run(lambda run: put(run, "a", b"x"))
    before = dump_index(index)
    archive.close()
    with sqlite3.connect(index / "index.sqlite") as db:
        db.execute("PRAGMA user_version = 999")

    archive.begin_run()

    assert dump_index(index) == before


def damage(path: Path) -> None:
    path.chmod(0o644)
    path.write_bytes(path.read_bytes()[:-10])


def test_reindex_with_a_damaged_change_list_uses_the_manifest(
    one_run: OneRun, archive: Archive, data: Path, index: Path
) -> None:
    one_run(lambda run: put(run, "a", b"1"))
    second = one_run(lambda run: [put(run, "a", b"2", version="2"), put(run, "b", b"b")])
    one_run(lambda run: run.mark_deleted("b"))
    before = dump_index(index)
    damage(data / "runs" / second / "changes.jsonl")

    report = archive.reindex()

    assert dump_index(index) == before
    assert len(report.problems) == 1
    assert second in report.problems[0]


def test_reindex_continues_after_a_gap(
    one_run: OneRun, archive: Archive, data: Path, index: Path
) -> None:
    one_run(lambda run: put(run, "a", b"1"))
    second = one_run(lambda run: put(run, "b", b"b"))
    third = one_run(lambda run: put(run, "c", b"c"))
    damage(data / "runs" / second / "changes.jsonl")
    (data / "runs" / second / "manifest.jsonl.gz").unlink()

    report = archive.reindex()

    assert len(report.problems) == 1
    assert report.items == 3
    assert [row[1:] for row in index_rows(index, "b")] == [(third, None)]


def test_reindex_reports_missing_content(one_run: OneRun, archive: Archive, data: Path) -> None:
    one_run(lambda run: put(run, "docs/a", b"1"))
    (data / "store/docs/a").unlink()

    assert archive.reindex().problems == ["content is missing or damaged: docs/a"]


# --- view


def test_view_refuses_unsuitable_folders(one_run: OneRun, archive: Archive, data: Path) -> None:
    one_run(lambda run: put(run, "a", b"x"))
    (data / "full").mkdir()
    (data / "full/file").touch()

    for target in (data / "full", data / "store/view", data / "runs/view"):
        with pytest.raises(ArchiveError):
            archive.view(START, target)
    with pytest.raises(ArchiveError, match="no run"):
        archive.view(START.replace(year=2020), data / "view")


def test_view_reports_missing_content(one_run: OneRun, archive: Archive, data: Path) -> None:
    one_run(lambda run: [put(run, "a", b"x"), put(run, "b", b"y")])
    (data / "store/a").unlink()

    result = archive.view(START, data / "view")

    assert result.items == 1
    assert result.problems == ["a: content is missing or has the wrong size"]
