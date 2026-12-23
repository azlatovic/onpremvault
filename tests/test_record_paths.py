"""Every record must lead to its content, at any later time (ADR 0001, "Finding content").

``version_store`` is a reserved name: the file appears there only when something else takes the
place at ``store``. Old records are never rewritten, so they must name both places from the start.
"""

import gzip
import hashlib
import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from backup_tools import Setup
from fake_mailbox import FakeMailbox, FakeTenant

from onpremvault.storage import Archive


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    tenant = FakeTenant()
    with tenant.server:
        yield tenant


@pytest.fixture
def box(tenant: FakeTenant) -> FakeMailbox:
    box = tenant.add_mailbox("u1", "ana@example.com")
    box.add_folder("in", "Inbox")
    box.add_folder("vazno", "Vazno")
    box.add("m1", "in", "Plan", mime=b"first")
    box.add("m2", "in", "Other", mime=b"other")
    return box


def records(data: Path) -> list[dict[str, Any]]:
    """Return every record with content of every change list and manifest."""
    lines: list[bytes] = []
    for run in sorted((data / "runs").iterdir()):
        lines += (run / "changes.jsonl").read_bytes().splitlines()
        if (run / "manifest.jsonl.gz").exists():
            lines += gzip.decompress((run / "manifest.jsonl.gz").read_bytes()).splitlines()[1:]
    return [record for record in map(json.loads, lines) if "store" in record]


def check_records(data: Path) -> int:
    """Check every record against the disk; return how many contents have been moved."""
    moved = set()
    for record in records(data):
        store, version_store = (data / "store" / record[n] for n in ("store", "version_store"))
        path = version_store if version_store.exists() else store
        assert path.is_file(), record
        assert hashlib.sha256(path.read_bytes()).hexdigest() == record["sha256"], record
        if path == version_store:
            moved.add(version_store)
    on_disk = {path for path in (data / "store").rglob(".versions/*") if path.is_file()}
    assert moved == on_disk
    return len(moved)


def check_tools(setup: Setup, tmp_path: Path, expected: set[str]) -> None:
    """``reindex``, ``view`` and ``gc --delete`` must cope with all records."""
    setup.check_reindex()
    with setup.open() as archive:
        target = tmp_path / f"view {setup.run_id}"
        archive.view(setup.clock(), target)
        assert {p.read_text() for p in target.rglob("*") if p.is_file()} == expected
        report = archive.gc()
        assert (report.files, report.kept) == ([], [])
        assert archive.delete_garbage(report).files == []


def test_moved_mail_whose_content_is_replaced_later(
    tmp_path: Path, tenant: FakeTenant, box: FakeMailbox
) -> None:
    setup = Setup(tmp_path, tenant)
    setup.back_up(added=2)
    box.move("m1", "vazno")
    setup.back_up(changed=1)

    [change] = [r for r in records(setup.data) if r.get("op") == "changed"]
    assert change["content"] is False
    assert "/Vazno/" in change["path"]
    assert "/Inbox/" in change["store"]
    assert not (setup.data / "store" / change["version_store"]).exists()
    assert check_records(setup.data) == 0
    check_tools(setup, tmp_path, {"first", "other"})

    # Back in the first folder with other content under the same name: it takes the place.
    box.move("m1", "in")
    box.edit("m1", mime=b"second")
    setup.back_up(changed=1)

    assert (setup.data / "store" / change["store"]).read_bytes() == b"second"
    assert (setup.data / "store" / change["version_store"]).read_bytes() == b"first"
    assert check_records(setup.data) == 1
    check_tools(setup, tmp_path, {"second", "other"})

    box.delete("m1")
    setup.back_up(deleted=1)
    assert check_records(setup.data) == 1
    check_tools(setup, tmp_path, {"other"})


def test_view_of_the_time_before_the_replacement(
    tmp_path: Path, tenant: FakeTenant, box: FakeMailbox
) -> None:
    setup = Setup(tmp_path, tenant)
    setup.back_up(added=2)
    box.move("m1", "vazno")
    setup.back_up(changed=1)
    moved = setup.clock() - timedelta(hours=1)
    box.move("m1", "in")
    box.edit("m1", mime=b"second")
    setup.back_up(changed=1)

    with Archive.open(setup.data, setup.index, clock=setup.clock) as archive:
        archive.view(moved, tmp_path / "view")
    [folder] = (tmp_path / "view").rglob("Vazno")
    assert [path.read_bytes() for path in folder.iterdir()] == [b"first"]
