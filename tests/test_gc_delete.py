"""``opv gc --delete``: the only code that removes content, so it must never go too far."""

import io
import json
import shutil
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from archive_tools import (
    START,
    Clock,
    content_path,
    dump_index,
    read_changes,
    read_content,
    read_manifest,
    read_tree,
)
from crashing_disk import CrashingDisk, PowerFailure

from onpremvault.cli import main
from onpremvault.storage import Archive, ArchiveError, ArchiveLocked, DamagedFile, Item, Retention
from onpremvault.storage.disk import Disk

GARBAGE = {"docs/leftover", "docs/moved", "old/left/behind"}
KEPT = "docs/.versions/unknown"
RETENTION = Retention(daily=2, weekly=0, monthly=0)


def item(key: str, version: str = "1") -> Item:
    return Item(key, "s", "file", key, START, version)


def store(archive: Archive, clock: Clock, contents: dict[str, bytes], version: str = "1") -> str:
    run = archive.begin_run()
    for key, content in contents.items():
        run.put_item(item(key, version), io.BytesIO(content))
    run_id = run.finish_run().run_id
    clock.advance(days=1)
    return run_id


def interrupt(archive: Archive, clock: Clock) -> Path:
    """Store a full batch, then stop in the middle of a line; return the change list."""
    run = archive.begin_run()
    for n in range(200):
        run.put_item(item(f"interrupted/{n}"), io.BytesIO(b"interrupted %d" % n))
    archive.close()
    clock.advance(days=1)
    path = archive._data / "runs" / run.run_id / "changes.jsonl"
    with path.open("ab") as file:
        file.write(b'{"op":"added","key":"half')
    return path


def write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def build(folder: Path, hardlinks: str = "auto") -> Path:
    """Create an archive with every kind of referenced content, and garbage next to it."""
    data = folder / "data"
    data.mkdir(parents=True)
    clock = Clock()
    with open_archive(folder, clock, hardlinks=hardlinks) as archive:
        # The manifests of the first runs are pruned; only change lists know "gone" and v1.
        store(archive, clock, {"docs/a": b"a1", "docs/gone": b"gone", "docs/moved": b"moved"})
        store(archive, clock, {"docs/a": b"a2"}, "2")
        run = archive.begin_run()
        run.mark_deleted("docs/gone")
        run.finish_run()
        clock.advance(days=1)
        interrupt(archive, clock)
        store(archive, clock, {"docs/a": b"a3"}, "3")
        last = store(archive, clock, {"new": b"new"})
    assert len(list(data.glob("runs/*/manifest.jsonl.gz"))) == 2

    # A crash after the old content moved away and before the new one was recorded.
    entry = read_manifest(data, last)["docs/moved"]
    (data / "store" / entry["store"]).rename(data / "store" / entry["version_store"])
    for path in (*GARBAGE, KEPT):
        write(data / "store" / path, b"garbage")
    return data


def open_archive(
    folder: Path, clock: Clock | None = None, *, hardlinks: str = "auto", disk: Disk | None = None
) -> Archive:
    if clock is None:
        clock = Clock()
        clock.advance(days=30)
    return Archive.open(
        folder / "data",
        folder / "index",
        clock=clock,
        hardlinks=hardlinks,  # type: ignore[arg-type]
        retention=RETENTION,
        disk=disk,
    )


def referenced(data: Path) -> dict[tuple[str, str, str], bytes]:
    """Read every content that a change list or manifest names, without the storage code."""
    found = {}
    for folder in sorted((data / "runs").iterdir()):
        entries = [change for change in read_changes(data, folder.name) if "store" in change]
        if (folder / "manifest.jsonl.gz").exists():
            entries += read_manifest(data, folder.name).values()
        for entry in entries:
            found[folder.name, entry["key"], entry["version_store"]] = read_content(data, entry)
    return found


def files(data: Path) -> set[str]:
    return set(read_tree(data / "store"))


def logs(data: Path) -> list[Path]:
    return sorted((data / ".system").glob("gc-*.log"))


def log_lines(path: Path) -> list[dict[str, object]]:
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    return [json.loads(line) for line in lines if line.endswith("\n")]


def refuses(
    folder: Path, error: type[ArchiveError] = ArchiveError, match: str | None = None
) -> None:
    """Check that deleting the known garbage is refused and changes nothing."""
    from onpremvault.storage import GarbageReport

    before = read_tree(folder / "data" / "store")
    with open_archive(folder) as archive, pytest.raises(error, match=match):
        archive.delete_garbage(GarbageReport(sorted(GARBAGE)))
    assert read_tree(folder / "data" / "store") == before
    assert logs(folder / "data") == []


# --- what survives


@pytest.mark.parametrize("hardlinks", ["auto", "off"])
def test_only_unreferenced_content_is_deleted(tmp_path: Path, hardlinks: str) -> None:
    data = build(tmp_path, hardlinks)
    before, all_files = referenced(data), files(data)
    contents = set(before.values())
    assert {b"a1", b"a2", b"a3", b"gone", b"moved", b"new", b"interrupted 199"} <= contents

    with open_archive(tmp_path, hardlinks=hardlinks) as archive:
        clock = archive._clock
        archive.view(clock(), tmp_path / "view before")
        report = archive.gc()
        assert set(report.files) == GARBAGE
        assert report.kept == [KEPT]
        result = archive.delete_garbage(report)
        archive.view(clock(), tmp_path / "view after")

        assert set(result.files) == GARBAGE
        assert result.size == len(GARBAGE) * len(b"garbage")
        assert files(data) == all_files - GARBAGE
        assert referenced(data) == before
        assert read_tree(tmp_path / "view after") == read_tree(tmp_path / "view before")
        live = dump_index(tmp_path / "index")
        assert archive.reindex().problems == []
        assert dump_index(tmp_path / "index") == live
        assert archive.gc().files == []


def test_versions_are_never_deleted_even_if_asked(tmp_path: Path) -> None:
    from onpremvault.storage import GarbageReport

    data = build(tmp_path)
    before = files(data)

    with open_archive(tmp_path) as archive:
        result = archive.delete_garbage(GarbageReport([KEPT, "docs/a", "../runs", "docs"]))

    assert (result.files, result.log) == ([], None)
    assert files(data) == before
    assert logs(data) == []


def test_temporary_files_and_symlinks_stay(tmp_path: Path) -> None:
    data = build(tmp_path)
    outside = tmp_path / "outside"
    write(outside / "file", b"x")
    (data / "store/folder link").symlink_to(outside)
    (data / "store/broken link").symlink_to(tmp_path / "nowhere")
    write(data / "store/.tmp-1", b"x")

    with open_archive(tmp_path) as archive:
        report = archive.gc()
        archive.delete_garbage(report)

    assert set(report.files) == GARBAGE
    assert {"folder link", "broken link"} < set(report.kept)
    assert (data / "store/folder link").is_symlink()
    assert (data / "store/broken link").is_symlink()
    assert (data / "store/.tmp-1").exists()
    assert (outside / "file").exists()


def test_changes_after_the_report(tmp_path: Path) -> None:
    data = build(tmp_path)
    clock = Clock()
    clock.advance(days=30)
    with open_archive(tmp_path, clock) as archive:
        report = archive.gc()
        store(archive, clock, {"docs/leftover": b"garbage"})  # adopts the file already there
        write(data / "store/later", b"x")

        result = archive.delete_garbage(report)

    assert set(result.files) == GARBAGE - {"docs/leftover"}
    assert {"docs/leftover", "later"} <= files(data)
    referenced(data)


# --- the index is only a cross-check


def test_deleted_index(tmp_path: Path) -> None:
    data = build(tmp_path)
    before = referenced(data)
    shutil.rmtree(tmp_path / "index")

    with open_archive(tmp_path) as archive:
        assert set(archive.gc().files) == GARBAGE  # the report needs no index
    refuses(tmp_path, match="Run 'opv reindex' first")
    assert not (tmp_path / "index").exists()

    with open_archive(tmp_path) as archive:
        assert archive.reindex().problems == []
        result = archive.delete_garbage(archive.gc())
    assert set(result.files) == GARBAGE
    assert referenced(data) == before


def test_stale_index(tmp_path: Path) -> None:
    data = build(tmp_path)
    shutil.copytree(tmp_path / "index", tmp_path / "old index")
    clock = Clock()
    clock.advance(days=20)
    with open_archive(tmp_path, clock) as archive:
        store(archive, clock, {"docs/a": b"a4", "newest": b"newest"}, "4")
    shutil.rmtree(tmp_path / "index")
    (tmp_path / "old index").rename(tmp_path / "index")

    with open_archive(tmp_path) as archive:
        assert set(archive.gc().files) == GARBAGE  # "newest" is not in this index
    refuses(tmp_path, match="reindex")
    with open_archive(tmp_path) as archive:
        archive.reindex()
        archive.delete_garbage(archive.gc())
    assert b"newest" in referenced(data).values()


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM contents WHERE key = 'new'",
        "UPDATE contents SET sha256 = 'x' WHERE key = 'new'",
        "INSERT INTO contents VALUES ('.versions/x', 'docs/leftover', 'x', 7, 'x', '1')",
        "UPDATE runs SET changes_sha256 = 'x'",
        "PRAGMA user_version = 99",
    ],
)
def test_disagreeing_index(tmp_path: Path, statement: str) -> None:
    build(tmp_path)
    with sqlite3.connect(tmp_path / "index/index.sqlite") as db:
        db.execute(statement)
    db.close()

    refuses(tmp_path, match="reindex")


def test_unreadable_index(tmp_path: Path) -> None:
    build(tmp_path)
    (tmp_path / "index/index.sqlite").write_bytes(b"not a database" * 100)

    refuses(tmp_path, match="index")


# --- other refusals


def test_refuses_if_the_newest_run_is_unfinished(tmp_path: Path) -> None:
    build(tmp_path)
    clock = Clock()
    clock.advance(days=20)
    with open_archive(tmp_path, clock) as archive:
        interrupt(archive, clock)
        assert set(archive.gc().files) == GARBAGE

    refuses(tmp_path, match="not finished")


@pytest.mark.parametrize("with_index", [True, False])
@pytest.mark.parametrize("name", ["changes.jsonl", "manifest.jsonl.gz", "run.json"])
def test_refuses_if_a_finished_run_is_damaged(tmp_path: Path, name: str, with_index: bool) -> None:
    data = build(tmp_path)
    if not with_index:
        shutil.rmtree(tmp_path / "index")
    path = sorted(data.glob(f"runs/*/{name}"))[-1]
    path.chmod(0o644)
    path.write_bytes(path.read_bytes()[:-10])

    refuses(tmp_path, DamagedFile)


@pytest.mark.parametrize("with_index", [True, False])
def test_refuses_if_the_list_of_an_interrupted_run_is_damaged(
    tmp_path: Path, with_index: bool
) -> None:
    data = build(tmp_path)
    if not with_index:
        shutil.rmtree(tmp_path / "index")
    [folder] = [path for path in (data / "runs").iterdir() if not (path / "run.json").exists()]
    path = folder / "changes.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join([*lines[:100], b"\0\0\0\n", *lines[101:]]))

    refuses(tmp_path, match="cannot read")


def test_refuses_without_finished_runs(tmp_path: Path) -> None:
    data = build(tmp_path)
    shutil.rmtree(data / "runs")
    refuses(tmp_path)
    shutil.rmtree(tmp_path / "index")
    refuses(tmp_path, match="no finished run")


def test_refuses_if_a_run_is_missing(tmp_path: Path) -> None:
    data = build(tmp_path)
    shutil.rmtree(sorted((data / "runs").iterdir())[0])
    refuses(tmp_path, match="index")


@pytest.mark.parametrize("damage", ["missing", "truncated"])
def test_refuses_if_referenced_content_is_missing(tmp_path: Path, damage: str) -> None:
    data = build(tmp_path)
    path = data / "store/new"
    path.unlink()
    if damage == "truncated":
        path.write_bytes(b"n")
    refuses(tmp_path, match="missing or damaged: new")


def test_refuses_while_another_process_writes(tmp_path: Path) -> None:
    build(tmp_path)
    clock = Clock()
    clock.advance(days=20)
    with open_archive(tmp_path, clock) as other:
        other.begin_run()
        refuses(tmp_path, ArchiveLocked)


# --- the log


def test_log(tmp_path: Path) -> None:
    data = build(tmp_path)
    odd = b"docs/\xff \xc4\x8d.txt".decode(errors="surrogateescape")
    write(data / "store" / odd, b"12")
    with open_archive(tmp_path) as archive:
        first = archive.delete_garbage(archive.gc())
        write(data / "store/again", b"x")
        second = archive.delete_garbage(archive.gc())

    assert logs(data) == [
        data / ".system/gc-2027-01-21_0030-02.log",
        data / ".system/gc-2027-01-21_0030.log",
    ]
    assert first.log == logs(data)[1]
    assert second.log == logs(data)[0]
    *deleted, end = log_lines(first.log)
    assert {(line["op"], line["path"], line["size"]) for line in deleted} == {
        *(("delete", path, 7) for path in GARBAGE),
        ("delete", odd, 2),
    }
    assert end == {"op": "finished", "deleted": 4, "size": 23}


def test_failed_deletion_leaves_the_log_unfinished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = build(tmp_path)

    def fail(self: Disk, path: Path) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    with open_archive(tmp_path) as archive:
        report = archive.gc()
        monkeypatch.setattr(Disk, "unlink", fail)
        with pytest.raises(PermissionError):
            archive.delete_garbage(report)

    [log] = logs(data)
    assert {line["op"] for line in log_lines(log)} == {"delete"}


@pytest.mark.parametrize("keep_names", [True, False], ids=["names kept", "names lost"])
def test_power_failure_at_every_operation(tmp_path: Path, keep_names: bool) -> None:
    template = tmp_path / "template"
    before = referenced(build(template))
    counter = CrashingDisk()
    shutil.copytree(template, tmp_path / "count")
    with open_archive(tmp_path / "count", disk=counter) as archive:
        archive.delete_garbage(archive.gc())
    total = len(counter.operations)
    assert total >= 9  # create, append, sync, 3 deletions, 2 folders, append

    for crash_at in range(1, total + 1):
        folder = tmp_path / str(crash_at)
        shutil.copytree(template, folder)
        data = folder / "data"
        all_files = files(data)
        disk = CrashingDisk(crash_at)
        archive = open_archive(folder, disk=disk)
        with pytest.raises(PowerFailure):
            archive.delete_garbage(archive.gc())
        archive.close()
        disk.fail(keep_names=keep_names)

        deleted = all_files - files(data)
        assert deleted <= GARBAGE
        assert deleted <= {line.get("path") for log in logs(data) for line in log_lines(log)}
        assert referenced(data) == before

        with open_archive(folder) as archive:
            archive.delete_garbage(archive.gc())
        assert files(data) == all_files - GARBAGE
        assert referenced(data) == before
        shutil.rmtree(folder)


# --- the command


@pytest.fixture
def command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str | None, list[str]], int]:
    """Run ``opv gc`` with an answer typed at a terminal, or None for no terminal."""
    monkeypatch.setenv("OPV_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPV_INDEX_DIR", str(tmp_path / "index"))
    monkeypatch.setenv("OPV_HARDLINKS", "auto")

    def run(answer: str | None, options: list[str]) -> int:
        stdin = io.StringIO("" if answer is None else answer)
        monkeypatch.setattr(stdin, "isatty", lambda: answer is not None)
        monkeypatch.setattr(sys, "stdin", stdin)
        return main(["gc", *options])

    return run


Command = Callable[[str | None, list[str]], int]


@pytest.mark.parametrize(
    ("answer", "options", "code", "deletes"),
    [
        ("y\n", [], 0, False),
        ("y\n", ["--delete"], 0, True),
        ("YES\n", ["--delete"], 0, True),
        (None, ["--delete", "--yes"], 0, True),
        ("n\n", ["--delete"], 0, False),
        ("\n", ["--delete"], 0, False),
        ("yess\n", ["--delete"], 0, False),
        ("", ["--delete"], 0, False),
        (None, ["--delete"], 2, False),
    ],
)
def test_command(
    tmp_path: Path,
    command: Command,
    capsys: pytest.CaptureFixture[str],
    answer: str | None,
    options: list[str],
    code: int,
    deletes: bool,
) -> None:
    data = build(tmp_path)
    before = files(data)

    assert command(answer, options) == code

    output = capsys.readouterr()
    assert "docs/leftover\n" in output.out
    assert f"kept: {KEPT}\n" in output.out
    assert files(data) == (before - GARBAGE if deletes else before)
    assert len(logs(data)) == deletes
    if deletes:
        assert f"3 files, 21 bytes deleted. Log: {logs(data)[0]}" in output.out
    elif code == 0:
        assert "Nothing was deleted." in output.out
    else:
        assert "--yes" in output.err


def test_command_without_garbage(
    tmp_path: Path, command: Command, capsys: pytest.CaptureFixture[str]
) -> None:
    data = build(tmp_path)
    assert command(None, ["--delete", "--yes"]) == 0
    capsys.readouterr()

    assert command(None, ["--delete"]) == 0  # nothing to ask
    assert "0 unreferenced files, 0 bytes. Nothing was deleted." in capsys.readouterr().out
    assert len(logs(data)) == 1


def test_command_reports_a_refusal(
    tmp_path: Path, command: Command, capsys: pytest.CaptureFixture[str]
) -> None:
    data = build(tmp_path)
    (data / "store/new").unlink()

    assert command("y\n", ["--delete"]) == 2
    assert "ERROR: content is missing or damaged: new" in capsys.readouterr().err
    assert GARBAGE <= files(data)


def test_yes_needs_delete(
    tmp_path: Path, command: Command, capsys: pytest.CaptureFixture[str]
) -> None:
    build(tmp_path)
    with pytest.raises(SystemExit):
        command(None, ["--yes"])
    assert "--yes needs --delete" in capsys.readouterr().err


def test_content_path_helper(tmp_path: Path) -> None:
    """The crash state in ``build`` is real: old content in .versions/, garbage in its place."""
    data = build(tmp_path)
    [entry] = [
        change
        for run in sorted((data / "runs").iterdir())
        for change in read_changes(data, run.name)
        if change["key"] == "docs/moved"
    ]
    assert ".versions" in content_path(data, entry).parts
    with open_archive(tmp_path) as archive:
        archive.delete_garbage(archive.gc())
    assert not (data / "store/docs/moved").exists()
    assert read_content(data, entry) == b"moved"
