"""Retention, garbage report and ``.system/``."""

import gzip
import io
import json
import sqlite3
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import pytest
from archive_tools import (
    START,
    Clock,
    dump_index,
    open_archive,
    read_changes,
    read_manifest,
    read_tree,
)

from onpremvault.storage import Archive, DamagedFile, Item, Retention
from onpremvault.storage.index import Index


def item(key: str, version: str = "1") -> Item:
    return Item(key, "s", "file", key, START, version)


@pytest.fixture
def data(tmp_path: Path) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    return path


@pytest.fixture
def clock() -> Clock:
    return Clock()


SETTINGS = {
    "OPV_TENANT_ID": "tenant",
    "OPV_CLIENT_ID": "client",
    "OPV_KEY_FILE": "/secret/key.pem",
    "OPV_WEBHOOK_PASSWORD": "hunter2",
    "OPV_FEATURES": "",
}


@pytest.fixture
def archive(data: Path, tmp_path: Path, clock: Clock) -> Iterator[Archive]:
    retention = Retention(daily=3, weekly=0, monthly=0)
    with open_archive(
        data, tmp_path / "index", clock=clock, retention=retention, settings=SETTINGS
    ) as opened:
        yield opened


def store(archive: Archive, clock: Clock, contents: dict[str, bytes], version: str = "1") -> str:
    run = archive.begin_run()
    for key, content in contents.items():
        run.put_item(item(key, version), io.BytesIO(content))
    run_id = run.finish_run().run_id
    clock.advance(days=1)
    return run_id


# --- retention


def nightly(first: date, last: date) -> list[str]:
    days = (last - first).days + 1
    return [f"{first + timedelta(days=n)}_0030" for n in range(days)]


def test_default_retention() -> None:
    runs = nightly(date(2025, 1, 1), date(2026, 12, 22))

    kept = Retention().select(runs)

    assert set(runs[-30:]) <= kept
    sundays = {run for run in runs if date.fromisoformat(run[:10]).isoweekday() == 7}
    assert set(sorted(sundays)[-51:]) <= kept  # the 52nd week is the current one
    assert not (set(sorted(sundays)[:-51]) & kept) - {"2025-08-31_0030", "2025-11-30_0030"}
    month_ends = {
        run for run, following in zip(runs, runs[1:], strict=False) if run[:7] != following[:7]
    }
    assert len(month_ends) == 23
    assert month_ends <= kept


@pytest.mark.parametrize(
    ("retention", "expected"),
    [
        (Retention(1, 0, 0), ["2027-01-05_0100"]),
        (Retention(0, 0, 0), ["2027-01-05_0100"]),
        (Retention(3, 0, 0), ["2026-11-02_0030", "2026-12-31_0030", "2027-01-05_0100"]),
        # 31 December 2026 and 1 January 2027 would be in the same ISO week, 5 January is not.
        (Retention(0, 2, 0), ["2026-12-31_0030", "2027-01-05_0100"]),
        (Retention(0, 0, 2), ["2026-12-31_0030", "2027-01-05_0100"]),
        (Retention(0, 0, None), ["2026-11-02_0030", "2026-12-31_0030", "2027-01-05_0100"]),
    ],
)
def test_retention_with_gaps(retention: Retention, expected: list[str]) -> None:
    runs = [
        "2026-11-01_0030",
        "2026-11-02_0030",
        "2026-12-31_0030",
        "2027-01-05_0030",
        "2027-01-05_0100",
    ]
    assert sorted(retention.select(runs)) == expected


def test_pruning(archive: Archive, clock: Clock, data: Path, tmp_path: Path) -> None:
    runs = [store(archive, clock, {"a": b"%d" % n}, str(n)) for n in range(3)]
    content = set(read_tree(data / "store").values())
    index = dump_index(tmp_path / "index")
    lists = [read_changes(data, run) for run in runs]
    assert (data / "runs" / runs[0] / "added/a").exists()

    runs.append(store(archive, clock, {}))

    assert {path.name for path in (data / "runs" / runs[0]).iterdir()} == {
        "run.json",
        "changes.jsonl",
    }
    for run in runs[1:]:
        read_manifest(data, run)
    assert set(read_tree(data / "store").values()) == content
    assert [read_changes(data, run) for run in runs[:3]] == lists
    after = dump_index(tmp_path / "index")
    assert after["items"] == index["items"]
    assert set(index["runs"]) < set(after["runs"])


def test_view_of_a_pruned_run_uses_an_earlier_one(data: Path, tmp_path: Path, clock: Clock) -> None:
    retention = Retention(daily=1, weekly=0, monthly=None)
    with open_archive(data, tmp_path / "index", clock=clock, retention=retention) as archive:
        clock.now = START.replace(month=11, day=30)
        november = store(archive, clock, {"a": b"november"}, "1")
        pruned_time = clock.now
        store(archive, clock, {"a": b"december 1"}, "2")
        store(archive, clock, {"a": b"december 2"}, "3")

        assert archive.view(pruned_time, tmp_path / "view").run_id == november


# --- gc


def test_gc_reports_only_unreferenced_content(archive: Archive, clock: Clock, data: Path) -> None:
    for n in range(5):  # the first two runs lose their manifests
        store(archive, clock, {"docs/a": b"%d" % n, f"docs/{n}": b"x"}, str(n))
    run = archive.begin_run()
    for n in range(200):
        run.put_item(item(f"unfinished/{n}"), io.BytesIO(b"x"))
    archive.close()
    assert archive.gc().files == []

    (data / "store/docs/leftover").write_bytes(b"12345")
    before = read_tree(data)
    report = archive.gc()

    assert (report.files, report.size) == (["docs/leftover"], 5)
    assert read_tree(data) == before


@pytest.mark.parametrize("name", ["changes.jsonl", "manifest.jsonl.gz", "run.json"])
def test_gc_stops_if_references_are_damaged(
    archive: Archive, clock: Clock, data: Path, name: str
) -> None:
    run = store(archive, clock, {"a": b"x"})
    path = data / "runs" / run / name
    path.chmod(0o644)
    path.write_bytes(path.read_bytes()[:-10])

    with pytest.raises(DamagedFile):
        archive.gc()


# --- .system


def test_only_allowed_settings_are_saved(archive: Archive, clock: Clock, data: Path) -> None:
    store(archive, clock, {})

    system = data / ".system"
    assert json.loads((system / "config/settings.json").read_text()) == {
        "OPV_TENANT_ID": "tenant",
        "OPV_CLIENT_ID": "client",
    }
    install = json.loads((system / "install.json").read_text())
    assert (install["format"], install["tenant_id"]) == (2, "tenant")
    for path in system.rglob("*"):
        assert path.is_dir() or not {b"hunter2", b"key.pem"} & set(path.read_bytes().split(b'"'))


def test_index_backups(archive: Archive, clock: Clock, data: Path, tmp_path: Path) -> None:
    runs = [store(archive, clock, {"a": b"%d" % n}, str(n)) for n in range(9)]

    backups = sorted((data / ".system/index").iterdir())
    assert [path.name for path in backups] == [f"index-{run}.sqlite.gz" for run in runs[-7:]]
    restored = tmp_path / "restored"
    restored.mkdir()
    (restored / "index.sqlite").write_bytes(gzip.decompress(backups[-1].read_bytes()))
    assert dump_index(restored) == dump_index(tmp_path / "index")

    # An older backup catches up with the runs it lacks.
    (restored / "index.sqlite").write_bytes(gzip.decompress(backups[0].read_bytes()))
    with open_archive(data, restored, clock=clock) as other:
        other.begin_run()
    assert dump_index(restored) == dump_index(tmp_path / "index")


def test_failed_housekeeping_does_not_undo_the_run(
    archive: Archive, clock: Clock, data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: object) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(Index, "backup", fail)

    run = archive.begin_run()
    run.put_item(item("a", "1"), io.BytesIO(b"x"))
    summary = run.finish_run()

    assert "is complete, but" in str(summary.problem) and "disk full" in str(summary.problem)
    assert read_manifest(data, summary.run_id).keys() == {"a"}
    clock.advance(days=1)
    archive.begin_run()  # the lock was released
