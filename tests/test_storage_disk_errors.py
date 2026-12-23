"""A disk that fails: the run ends unfinished, and nothing that was recorded is lost."""

import errno
import io
import os
import shutil
import sqlite3
from pathlib import Path

import pytest
from archive_tools import Clock, check_records, dump_index, open_archive
from crashing_disk import FailingDisk
from test_storage_crash import (
    SECOND,
    check_archive,
    finished_runs,
    item,
    run_first,
    run_second,
)

from onpremvault.storage import ArchiveError, DamagedFile, describe_error
from onpremvault.storage.disk import Disk
from onpremvault.storage.index import Index


@pytest.fixture
def template(tmp_path: Path) -> Path:
    folder = tmp_path / "template"
    (folder / "data").mkdir(parents=True)
    with open_archive(folder / "data", folder / "index", clock=Clock()) as archive:
        run_first(archive)
    return folder


def second_day() -> Clock:
    clock = Clock()
    clock.advance(days=1)
    return clock


@pytest.mark.parametrize("once", [False, True], ids=["stays broken", "fails once"])
def test_error_at_every_operation(tmp_path: Path, template: Path, once: bool) -> None:
    shutil.copytree(template, tmp_path / "count")
    counter = FailingDisk()
    with open_archive(
        tmp_path / "count/data", tmp_path / "count/index", clock=second_day(), disk=counter
    ) as archive:
        run_second(archive)
    assert counter.count > 40

    unfinished = doubtful = 0
    for fail_at in range(1, counter.count + 1):
        folder = tmp_path / str(fail_at)
        shutil.copytree(template, folder)
        data, index = folder / "data", folder / "index"
        clock = second_day()
        before = check_records(data)
        with open_archive(
            data, index, clock=clock, disk=FailingDisk(fail_at, once=once)
        ) as archive:
            try:
                failed = False
                assert run_second(archive).problem  # no error goes unnoticed
            except OSError as error:
                assert error.errno == errno.EIO
                failed = True
        finished = len(finished_runs(data)) == 2
        assert finished or failed
        # Only making the name of run.json durable can fail with the run already visible.
        doubtful += finished and failed
        unfinished += not finished
        assert before.items() <= check_records(data).items()
        check_archive(data)

        clock.advance(days=1)
        with open_archive(data, index, clock=clock) as archive:
            run_second(archive)
            check_archive(data)
            live = dump_index(index)
            assert archive.reindex().problems == []
        assert dump_index(index) == live
        assert not list((data / "store").rglob(".tmp-*"))
        shutil.rmtree(folder)
    assert 30 < unfinished < counter.count
    assert doubtful == 1


@pytest.mark.parametrize("name", ["data", "data/store", "data/runs"])
def test_disk_disappears_during_a_run(tmp_path: Path, template: Path, name: str) -> None:
    """Nothing is created in the folder where the disk was mounted."""
    data = template / "data"
    lost = template / name
    archive = open_archive(data, template / "index", clock=second_day())
    run = archive.begin_run()
    lost.rename(tmp_path / "elsewhere")
    if name == "data":
        lost.mkdir()  # the empty mount point

    with pytest.raises((OSError, ArchiveError)):
        for key, content in SECOND.items():
            run.put_item(item(f"new/{key}", content.decode()), io.BytesIO(content))
        run.finish_run()
    archive.close()

    assert not list(lost.iterdir()) if name == "data" else not lost.exists()


def test_another_disk_appears_during_a_run(template: Path, tmp_path: Path) -> None:
    data = template / "data"
    with open_archive(data, template / "index", clock=second_day()) as archive:
        run = archive.begin_run()
        install = data / ".system/install.json"
        install.write_text(install.read_text().replace('"archive_id": "', '"archive_id": "0'))
        with pytest.raises(ArchiveError, match="OPV_ARCHIVE_ID"):
            run.finish_run()
    assert len(finished_runs(data)) == 1


@pytest.mark.parametrize("name", ["run.json", "changes.jsonl", "manifest.jsonl.gz"])
@pytest.mark.parametrize("operation", ["reindex", "gc", "begin_run"])
def test_unreadable_is_not_damaged(
    template: Path, monkeypatch: pytest.MonkeyPatch, name: str, operation: str
) -> None:
    data, index = template / "data", template / "index"
    if operation == "begin_run":
        if name == "manifest.jsonl.gz":
            return  # not needed for a run
        shutil.rmtree(index)  # so that the finished run has to be applied
    before = dump_index(index) if index.exists() else None
    real = io.open

    def fail(file: object, *args: object, **options: object) -> object:
        if str(file).endswith(name):
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(file))
        return real(file, *args, **options)  # type: ignore[call-overload]

    archive = open_archive(data, index, clock=second_day())
    with monkeypatch.context() as patch:
        patch.setattr("io.open", fail)
        patch.setattr("builtins.open", fail)
        with pytest.raises(OSError, match="Input/output error"):
            getattr(archive, operation)()
    archive.close()
    if before:
        assert dump_index(index) == before
    assert len(finished_runs(data)) == 1

    (next(data.glob("runs/*")) / name).unlink()  # but a missing file is damage
    if name == "changes.jsonl" and operation == "gc":
        with open_archive(data, index) as archive, pytest.raises(DamagedFile):
            archive.gc()


def test_first_error_is_reported(template: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither the clean-up nor closing the change list may hide it."""

    class Full(Disk):
        def append(self, file: object, content: bytes) -> None:
            raise OSError(errno.ENOSPC, "No space left on device", "changes.jsonl")

    data = template / "data"
    archive = open_archive(data, template / "index", clock=second_day())
    run = archive.begin_run()
    monkeypatch.setattr(archive, "_disk", Full())
    run._disk = Full()
    run._changes.write(b"{")

    class Broken:
        def close(self) -> None:
            raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(run, "_changes", Broken())
    run.put_item(item("x", "1"), io.BytesIO(b"x"))
    with pytest.raises(OSError, match="No space left"):
        run.finish_run()
    archive.close()
    open_archive(data, template / "index", clock=second_day()).close()

    def refuse(self: Path, missing_ok: bool = False) -> None:
        raise OSError(errno.EROFS, "Read-only file system")

    class Stream(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            raise OSError(errno.EIO, "Input/output error")

    clock = second_day()
    clock.advance(days=1)
    with open_archive(data, template / "index", clock=clock) as archive:
        run = archive.begin_run()
        monkeypatch.setattr(Path, "unlink", refuse)
        with pytest.raises(OSError, match="Input/output error"):
            run.put_item(item("y", "1"), Stream())


def test_index_error_is_not_hidden(tmp_path: Path) -> None:
    """After some errors SQLite has ended the transaction already."""
    index = Index(tmp_path)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"), index:
        index._db.execute("ROLLBACK")
        raise sqlite3.OperationalError("disk I/O error")


def test_descriptions_name_no_items() -> None:
    error = OSError(errno.EIO, "Input/output error", "/data/store/mail/ana@example.com/Tajna/x")
    assert describe_error(error) == "Input/output error: /data/store/..."
    error = OSError(errno.EIO, "Input/output error", "/data/runs/2026-12-22_0030/added/mail/x")
    assert describe_error(error) == "Input/output error: /data/runs/2026-12-22_0030/added/..."
    assert describe_error(OSError(errno.EROFS, "Read-only file system", "/data/.system/x")) == (
        "Read-only file system: /data/.system/x"
    )
    assert "index" in describe_error(sqlite3.OperationalError("disk I/O error"))
    assert describe_error(ArchiveError("text")) == "text"
