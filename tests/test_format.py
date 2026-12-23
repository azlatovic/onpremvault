"""Reading and writing the files of a run."""

import gzip
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from onpremvault.storage.disk import Disk
from onpremvault.storage.errors import ArchiveError, DamagedFile
from onpremvault.storage.format import (
    Change,
    Entry,
    Item,
    RunInfo,
    manifest_chunks,
    read_changes,
    read_manifest,
    read_run_info,
    utc_text,
)

RUN = "2026-12-22_0030"


def entry(key: str) -> Entry:
    return Entry(
        key=key,
        scope="s",
        kind="mail",
        path=f"mail/{key}.eml",
        store=f"mail/{key}.eml",
        sha256="0" * 64,
        size=3,
        modified="2026-12-20T09:14:00Z",
        source_version="1",
        meta={"subject": "Čestitka"},
    )


def info(items: int, changes: bytes = b"") -> RunInfo:
    return RunInfo(
        run=RUN,
        started="2026-12-22T00:30:00Z",
        finished="2026-12-22T00:41:12Z",
        items=items,
        added=0,
        changed=0,
        deleted=0,
        errors=0,
        changes_lines=changes.count(b"\n"),
        changes_sha256=hashlib.sha256(changes).hexdigest(),
    )


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    path = tmp_path / RUN
    path.mkdir()
    return path


def write_manifest(folder: Path, entries: list[Entry], *, items: int | None = None) -> Path:
    path = folder / "manifest.jsonl.gz"
    count = len(entries) if items is None else items
    Disk().write_atomic(path, manifest_chunks(info(count), entries))
    return path


def test_manifest_round_trip(folder: Path) -> None:
    entries = [entry(str(n)) for n in range(20_000)]
    path = write_manifest(folder, entries)

    assert list(read_manifest(folder)) == entries
    with gzip.open(path, "rt", encoding="utf-8") as file:
        assert json.loads(file.readline())["run"] == RUN
        assert "Čestitka" in file.readline()
    assert path.stat().st_mode & 0o777 == 0o444


def test_truncated_manifest(folder: Path) -> None:
    path = write_manifest(folder, [entry(str(n)) for n in range(100)])
    content = path.read_bytes()
    path.unlink()
    path.write_bytes(content[:-20])

    with pytest.raises(DamagedFile):
        list(read_manifest(folder))


def test_manifest_with_missing_items(folder: Path) -> None:
    write_manifest(folder, [entry("1")], items=2)

    with pytest.raises(DamagedFile, match="1 items instead of 2"):
        list(read_manifest(folder))


@pytest.mark.parametrize("version", [1, 3])
def test_other_formats_are_refused(folder: Path, version: int) -> None:
    with gzip.open(folder / "manifest.jsonl.gz", "wb") as file:
        file.write(b'{"format": %d, "items": 0}\n' % version)
    (folder / "run.json").write_text(f'{{"format": {version}}}')

    with pytest.raises(ArchiveError, match=f"format {version}"):
        list(read_manifest(folder))
    with pytest.raises(ArchiveError, match=f"format {version}"):
        read_run_info(folder)


def test_unknown_fields_are_ignored(folder: Path) -> None:
    data = json.loads(info(1).to_json())
    (folder / "run.json").write_text(json.dumps({**data, "future": 1}))

    assert read_run_info(folder) == info(1)


def test_changes_round_trip(folder: Path) -> None:
    changes = [
        Change("added", "a", entry("a")),
        Change("changed", "b", entry("b"), new_content=False),
        Change("deleted", "c", last=entry("c")),
    ]
    content = b"".join(change.to_line() for change in changes)
    assert json.loads(changes[2].to_line()) == {
        "op": "deleted",
        "key": "c",
        "kind": "mail",
        "path": "mail/c.eml",
        "store": "mail/c.eml",
        "sha256": "0" * 64,
    }
    (folder / "changes.jsonl").write_bytes(content)

    assert list(read_changes(folder, info(0, content))) == changes


def test_incomplete_last_line(folder: Path) -> None:
    first = Change("added", "a", entry("a"))
    content = first.to_line() + Change("added", "b", entry("b")).to_line()
    (folder / "changes.jsonl").write_bytes(content[:-5])

    assert list(read_changes(folder)) == [first]
    with pytest.raises(DamagedFile, match=r"does not match run\.json"):
        list(read_changes(folder, info(0, content)))


def test_times() -> None:
    assert utc_text(datetime(2026, 12, 20, 9, 14, tzinfo=UTC)) == "2026-12-20T09:14:00Z"
    with pytest.raises(ValueError, match="time zone"):
        Item("k", "s", "mail", "p", datetime(2026, 1, 1), "1")


def test_disk_never_replaces_a_file(tmp_path: Path) -> None:
    (tmp_path / "a").write_text("a")
    (tmp_path / "b").write_text("b")

    with pytest.raises(FileExistsError):
        Disk().rename(tmp_path / "a", tmp_path / "b")
    assert (tmp_path / "b").read_text() == "b"
