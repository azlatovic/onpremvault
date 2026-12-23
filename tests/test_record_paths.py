"""Every ``store`` path in every record must exist and match its hash, at any later time.

These tests run whole mail backups; ``test_storage_engine.py`` and ``test_storage_crash.py``
check the same for storage alone and after a crash at any point.
"""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from archive_tools import check_records, read_changes, read_content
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

    [change] = read_changes(setup.data, setup.run_id)
    assert (change["op"], change["content"]) == ("changed", False)
    assert "/Vazno/" in change["path"]
    assert "/Inbox/" in change["store"]
    assert len(check_records(setup.data)) == 2
    check_tools(setup, tmp_path, {"first", "other"})

    # Back in the first folder with other content under the same name: it gets a new name.
    box.move("m1", "in")
    box.edit("m1", mime=b"second")
    setup.back_up(changed=1)

    [new] = read_changes(setup.data, setup.run_id)
    assert new["path"] == change["store"]
    assert new["store"] == change["store"].replace(
        ".eml", f".{setup.run_id}.{new['sha256'][:12]}.eml"
    )
    assert read_content(setup.data, new) == b"second"
    assert read_content(setup.data, change) == b"first"
    assert len(check_records(setup.data)) == 3
    check_tools(setup, tmp_path, {"second", "other"})

    box.delete("m1")
    setup.back_up(deleted=1)
    [deleted] = read_changes(setup.data, setup.run_id)
    assert deleted == {"op": "deleted"} | {
        name: new[name] for name in ("key", "kind", "path", "store", "sha256")
    }
    assert len(check_records(setup.data)) == 3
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
