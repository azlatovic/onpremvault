"""Power failures at every point of a run."""

import io
import shutil
from pathlib import Path

import pytest
from archive_tools import (
    START,
    Clock,
    check_records,
    dump_index,
    open_archive,
    read_content,
    read_manifest,
    stored_contents,
)
from crashing_disk import CrashingDisk, PowerFailure

from onpremvault.storage import Archive, Item, RunSummary

FIRST = {"docs/a": b"a1", "docs/b": b"b1", "docs/c": b"c1"}
SECOND = {"docs/a": b"a2", "docs/b": b"b1", "docs/sub/d": b"d1", "e": b"e1"}


def item(key: str, version: str) -> Item:
    return Item(key, "library", "file", key, START, version)


def run_first(archive: Archive) -> None:
    run = archive.begin_run()
    for key, content in FIRST.items():
        run.put_item(item(key, content.decode()), io.BytesIO(content))
    run.set_delta_link("library", "link-1")
    run.finish_run()


def run_second(archive: Archive) -> RunSummary:
    """Bring the archive to ``SECOND``, from any point an interrupted run left it at."""
    link = archive.get_delta_link("library")
    assert link in ("link-1", "link-2")
    run = archive.begin_run()
    for key, content in SECOND.items():
        if not run.reuse(item(key, content.decode())):
            run.put_item(item(key, content.decode()), io.BytesIO(content))
    run.scope_complete("library")
    run.set_delta_link("library", "link-2")
    return run.finish_run()


def finished_runs(data: Path) -> list[str]:
    return sorted(path.parent.name for path in (data / "runs").glob("*/run.json"))


def check_archive(data: Path) -> None:
    """Everything that counts must be complete, and nothing stored may be missing."""
    runs = finished_runs(data)
    expected = [FIRST, SECOND, SECOND]
    for run_id, state in zip(runs, expected, strict=False):
        manifest = read_manifest(data, run_id)
        assert {key: read_content(data, entry) for key, entry in manifest.items()} == state
    check_records(data)
    assert set(FIRST.values()) <= stored_contents(data)


def count_operations(template: Path, tmp_path: Path) -> int:
    folder = tmp_path / "count"
    shutil.copytree(template, folder)
    disk = CrashingDisk()
    clock = Clock()
    clock.advance(days=1)
    with open_archive(folder / "data", folder / "index", clock=clock, disk=disk) as archive:
        run_second(archive)
    return len(disk.operations)


@pytest.mark.parametrize("keep_names", [True, False], ids=["names kept", "names lost"])
def test_power_failure_at_every_operation(tmp_path: Path, keep_names: bool) -> None:
    template = tmp_path / "template"
    (template / "data").mkdir(parents=True)
    with open_archive(template / "data", template / "index", clock=Clock()) as archive:
        run_first(archive)

    total = count_operations(template, tmp_path)
    assert total > 25
    for crash_at in range(1, total + 1):
        folder = tmp_path / str(crash_at)
        shutil.copytree(template, folder)
        data, index = folder / "data", folder / "index"
        clock = Clock()
        clock.advance(days=1)
        disk = CrashingDisk(crash_at)
        archive = open_archive(data, index, clock=clock, disk=disk)
        with pytest.raises(PowerFailure):
            run_second(archive)
        archive.close()
        disk.fail(keep_names=keep_names)
        check_archive(data)
        recorded = check_records(data)

        clock.advance(days=1)
        with open_archive(data, index, clock=clock) as archive:
            run_second(archive)
            check_archive(data)
            assert recorded.items() <= check_records(data).items()  # nothing recorded moved
            assert archive.get_delta_link("library") == "link-2"
            live = dump_index(index)
            report = archive.reindex()
            # What the crash left behind can be collected; nothing recorded is lost by it.
            archive.delete_garbage(archive.gc())
            assert archive.gc().files == []
            check_archive(data)
        assert report.problems == []
        assert dump_index(index) == live
        assert not list((data / "store").rglob(".tmp-*"))
        shutil.rmtree(folder)


def test_content_is_durable_before_it_is_recorded(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    disk = CrashingDisk()
    with open_archive(data, tmp_path / "index", clock=Clock(), disk=disk) as archive:
        run = archive.begin_run()
        for n in range(250):
            run.put_item(item(f"docs/{n % 3}/{n}", "1"), io.BytesIO(b"x"))
        run.finish_run()

    store = data / "store"
    appends = [
        n
        for n, (name, path) in enumerate(disk.operations)
        if name == "append" and path.name == "changes.jsonl"
    ]
    assert len(appends) == 2
    start = 0
    for end, count in zip(appends, (200, 50), strict=True):
        batch = [(name, path) for name, path in disk.operations[start:end] if store in path.parents]
        names = [name for name, _ in batch if name != "create"]
        assert names.count("sync_file") == names.count("rename") == count
        assert "unlink" not in names
        assert names.index("rename") >= count  # all files are synced before the first rename
        synced = [path for name, path in batch if name == "sync_folder"]
        assert len(synced) == len(set(synced))  # each folder once
        assert {store / "docs" / str(n) for n in range(3)} <= set(synced)
        assert names[-1] == "sync_folder"
        start = end + 1


def test_crash_between_run_file_and_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from onpremvault.storage.index import Index

    data, index = tmp_path / "data", tmp_path / "index"
    data.mkdir()
    clock = Clock()
    with open_archive(data, index, clock=clock) as archive:
        run_first(archive)
    clock.advance(days=1)

    def fail(*args: object) -> None:
        raise PowerFailure

    with monkeypatch.context() as patch:
        archive = open_archive(data, index, clock=clock)
        patch.setattr(Index, "apply_changes", fail)
        with pytest.raises(PowerFailure):
            run_second(archive)
        archive.close()

    assert len(finished_runs(data)) == 2
    with open_archive(data, index, clock=clock) as archive:
        # The finished run is applied, but its new delta link is not known.
        assert archive.get_delta_link("library") == "link-1"
        live = dump_index(index)
        assert len(live["runs"]) == 2
        archive.reindex()
    assert dump_index(index) == live
