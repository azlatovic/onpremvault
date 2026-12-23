"""``opv`` never writes to the wrong place, and fails loudly if the disk is not in order."""

import errno
import json
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO

import pytest
from archive_tools import check_records
from backup_tools import Setup, command_setup, two_mailboxes
from fake_graph import graph_error
from fake_mailbox import FakeTenant

from onpremvault import backup_command
from onpremvault.cli import main
from onpremvault.graph.client import GraphClient
from onpremvault.storage import disk
from onpremvault.storage.index import Index

GIGABYTE = 1 << 30
WRITING = {
    "backup": ["backup"],
    "gc": ["gc"],
    "gc --delete": ["gc", "--delete", "--yes"],
    "reindex": ["reindex"],
}


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    with two_mailboxes() as tenant:
        yield tenant


@pytest.fixture
def setup(tmp_path: Path, tenant: FakeTenant, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    """The environment before ``opv init``."""
    with command_setup(tmp_path, tenant, monkeypatch) as setup:
        monkeypatch.delenv("OPV_ARCHIVE_ID", raising=False)
        yield setup


@pytest.fixture
def archive(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Setup:
    """An archive with one backup and one file that nothing refers to."""
    init(monkeypatch, capsys)
    assert main(["backup"]) == 0
    (setup.data / "store/garbage").write_bytes(b"garbage")
    setup.tenant.forget_requests()
    capsys.readouterr()
    return setup


def init(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *options: str) -> str:
    """Run ``opv init`` and put the ID that it prints into the environment."""
    capsys.readouterr()
    assert main(["init", *options]) == 0
    [archive_id] = re.findall(r"^OPV_ARCHIVE_ID=(\S+)$", capsys.readouterr().out, re.MULTILINE)
    monkeypatch.setenv("OPV_ARCHIVE_ID", archive_id)
    return archive_id


def install_file(setup: Setup) -> Path:
    return setup.data / ".system/install.json"


def edit(path: Path, **values: object) -> None:
    content = {**json.loads(path.read_text()), **values}
    path.chmod(0o640)
    path.write_text(
        json.dumps({name: value for name, value in content.items() if value is not None})
    )


def snapshot(folder: Path) -> dict[str, tuple[int, bytes]]:
    """Return every file and folder with its inode and content."""
    return {
        str(path.relative_to(folder)): (
            path.stat().st_ino,
            path.read_bytes() if path.is_file() else b"",
        )
        for path in folder.rglob("*")
    }


# --- identity


@pytest.mark.parametrize("command", WRITING)
@pytest.mark.parametrize("problem", ["missing", "damaged", "no ID", "other ID", "not configured"])
def test_identity(
    archive: Setup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    problem: str,
) -> None:
    path = install_file(archive)
    if problem == "missing":
        path.unlink()
    elif problem == "damaged":
        path.write_text("{")
    elif problem == "no ID":
        edit(path, archive_id=None)
    elif problem == "other ID":
        edit(path, archive_id="11111111-2222-3333-4444-555555555555")
    else:
        monkeypatch.setenv("OPV_ARCHIVE_ID", "")
    before = snapshot(archive.data)

    assert main(WRITING[command]) == 2

    error = capsys.readouterr().err
    assert ("OPV_ARCHIVE_ID" if "ID" in problem or "not" in problem else "install.json") in error
    assert snapshot(archive.data) == before
    assert archive.tenant.requests(".") == []


@pytest.mark.parametrize("garbage", [True, False])
@pytest.mark.parametrize("command", ["backup", "gc --delete", "reindex"])
def test_disk_of_another_customer(
    archive: Setup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    garbage: bool,
) -> None:
    if not garbage:
        (archive.data / "store/garbage").unlink()
    monkeypatch.setenv("OPV_TENANT_ID", "other-tenant")
    before = snapshot(archive.data)

    assert main(WRITING[command]) == 2

    error = capsys.readouterr().err
    assert "OPV_TENANT_ID" in error and "other-tenant" in error
    assert snapshot(archive.data) == before


@pytest.mark.parametrize("command", WRITING)
def test_only_init_creates_an_archive(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    monkeypatch.setenv("OPV_ARCHIVE_ID", "11111111-2222-3333-4444-555555555555")

    assert main(WRITING[command]) == 2

    assert "opv init" in capsys.readouterr().err
    assert list(setup.data.iterdir()) == []


def test_the_id_survives_runs(archive: Setup) -> None:
    before = json.loads(install_file(archive).read_text())
    assert main(["backup"]) == 0
    assert json.loads(install_file(archive).read_text()) == before
    assert before["archive_id"] == os.environ["OPV_ARCHIVE_ID"]


# --- opv init


def test_init(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (setup.data / "lost+found").mkdir()
    archive_id = init(monkeypatch, capsys)

    installed = json.loads(install_file(setup).read_text())
    assert (installed["archive_id"], installed["format"]) == (archive_id, 2)
    assert installed["tenant_id"] == "tenant"
    before = snapshot(setup.data)
    for options in ([], ["--existing"]):
        assert main(["init", *options]) == 2
        assert archive_id in capsys.readouterr().err
    assert snapshot(setup.data) == before


@pytest.mark.parametrize("name", ["photo.jpg", "store/a", ".system/index/x"])
def test_init_needs_an_empty_folder(
    setup: Setup, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    (setup.data / name).parent.mkdir(parents=True, exist_ok=True)
    (setup.data / name).write_text("x")
    before = snapshot(setup.data)

    assert main(["init"]) == 2
    assert "not empty" in capsys.readouterr().err
    assert snapshot(setup.data) == before


@pytest.mark.parametrize("marker", ["without ID", "missing", "damaged"])
def test_init_existing(
    archive: Setup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    marker: str,
) -> None:
    old_id = os.environ["OPV_ARCHIVE_ID"]
    if marker == "without ID":
        edit(install_file(archive), archive_id=None)
    elif marker == "missing":
        install_file(archive).unlink()
    else:
        install_file(archive).write_text("{")
    before = snapshot(archive.data)
    assert main(["init"]) == 2
    assert "--existing" in capsys.readouterr().err
    assert snapshot(archive.data) == before

    assert init(monkeypatch, capsys, "--existing") == old_id  # from run.json

    after = snapshot(archive.data)
    changed = {name for name in before | after if before.get(name) != after.get(name)}
    assert changed == {".system/install.json"}
    assert json.loads(install_file(archive).read_text())["tenant_id"] == "tenant"
    assert main(["backup"]) == 0
    assert archive.downloads() == []
    assert main(["reindex"]) == 0


def forget_ids(run: Path) -> None:
    """Make a run look like those from before the IDs were recorded."""
    edit(run / "run.json", tenant_id=None, archive_id=None)


def test_runs_name_their_archive(archive: Setup) -> None:
    [run] = archive.data.glob("runs/*/run.json")
    content = json.loads(run.read_text())
    assert content["archive_id"] == os.environ["OPV_ARCHIVE_ID"]
    assert (content["tenant_id"], content["format"]) == ("tenant", 2)


def test_runs_without_ids_are_accepted(
    archive: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The index was built when the IDs were there, and must not notice the difference."""
    old_id = os.environ["OPV_ARCHIVE_ID"]
    [old] = (archive.data / "runs").iterdir()
    forget_ids(old)
    for command in ("gc --delete", "reindex", "backup"):
        assert main(WRITING[command]) == 0
    assert archive.downloads() == []

    # The newest run has the ID, the older one does not.
    install_file(archive).unlink()
    assert init(monkeypatch, capsys, "--existing") == old_id

    # No run has one: a new ID.
    for run in (archive.data / "runs").iterdir():
        forget_ids(run)
    install_file(archive).unlink()
    assert init(monkeypatch, capsys, "--existing") != old_id
    assert main(["backup"]) == 0


def test_newest_recorded_id_is_restored(
    archive: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["backup"]) == 0
    assert main(["backup"]) == 0
    first, second, third = sorted((archive.data / "runs").iterdir())
    edit(first / "run.json", archive_id="first")
    edit(second / "run.json", archive_id="second")
    edit(third / "run.json", archive_id="third")
    install_file(archive).unlink()
    (third / "run.json").rename(archive.data.parent / "run.json")  # now it is unfinished

    assert init(monkeypatch, capsys, "--existing") == "second"


def test_lost_system_folder(
    archive: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    old_id = os.environ["OPV_ARCHIVE_ID"]
    (archive.data / ".system").rename(archive.data.parent / "lost")
    before = snapshot(archive.data)
    monkeypatch.setenv("OPV_TENANT_ID", "other")
    assert main(["init", "--existing"]) == 2
    assert "OPV_TENANT_ID" in capsys.readouterr().err
    assert snapshot(archive.data) == before

    monkeypatch.setenv("OPV_TENANT_ID", "tenant")
    assert init(monkeypatch, capsys, "--existing") == old_id
    assert main(["backup"]) == 0
    assert archive.downloads() == []


@pytest.mark.parametrize("content", ["empty", "unrelated", "no store", "no runs", "unfinished"])
def test_init_existing_needs_an_archive(
    archive: Setup, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    data = archive.data
    install_file(archive).unlink()
    [run] = (data / "runs").iterdir()
    if content == "no store":
        (data / "store").rename(data.parent / "moved")
    elif content == "no runs":
        (data / "runs").rename(data.parent / "moved")
    elif content == "unfinished":
        (run / "run.json").unlink()
    else:
        data.rename(data.parent / "moved")
        data.mkdir()
        if content == "unrelated":
            (data / "runs/2026-12-22_0030").mkdir(parents=True)
            (data / "runs/2026-12-22_0030/run.json").write_text('{"speed": 12}')
            (data / "store").mkdir()
    before = snapshot(data)

    assert main(["init", "--existing"]) == 2

    assert "ERROR" in capsys.readouterr().err
    assert snapshot(data) == before


@pytest.mark.parametrize("record", ["install.json", "run.json", "settings.json"])
def test_init_existing_refuses_another_tenant(
    archive: Setup, capsys: pytest.CaptureFixture[str], record: str
) -> None:
    if record == "install.json":
        edit(install_file(archive), archive_id=None, tenant_id="other")
    else:
        install_file(archive).unlink()
        if record == "run.json":
            edit(next(archive.data.glob("runs/*/run.json")), tenant_id="other")
        else:
            edit(archive.data / ".system/config/settings.json", OPV_TENANT_ID="other")
    before = snapshot(archive.data)

    assert main(["init", "--existing"]) == 2

    assert "OPV_TENANT_ID" in capsys.readouterr().err
    assert snapshot(archive.data) == before


# --- the disk


@pytest.mark.parametrize("command", [*WRITING, "init"])
def test_unmounted_disk(
    archive: Setup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    from onpremvault.storage import guard

    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n")
    monkeypatch.setattr(guard, "MOUNTINFO", mountinfo)
    before = snapshot(archive.data)

    monkeypatch.setenv("OPV_ALLOW_UNMOUNTED", "")
    assert main(WRITING.get(command, ["init", "--existing"])) == 2
    assert "not on a mounted disk" in capsys.readouterr().err
    assert snapshot(archive.data) == before

    monkeypatch.setenv("OPV_ALLOW_UNMOUNTED", "1")
    assert main(["reindex"]) == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
@pytest.mark.parametrize("command", WRITING)
def test_read_only_folder(archive: Setup, capsys: pytest.CaptureFixture[str], command: str) -> None:
    before = snapshot(archive.data)
    system = archive.data / ".system"
    system.chmod(0o550)
    try:
        assert main(WRITING[command]) == 2
        assert "Permission denied" in capsys.readouterr().err
        assert snapshot(archive.data) == before
    finally:
        system.chmod(0o750)


@pytest.mark.parametrize("code", [errno.EIO, errno.EROFS, errno.ENOSPC])
def test_disk_failure_during_a_run(
    archive: Setup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    code: int,
) -> None:
    box = archive.tenant.mailboxes["u0"]
    box.add("new", "in0", "Tajni predmet", mime=b"new")
    before = snapshot(archive.data / "store")
    real = disk.Disk.sync_file

    def fail(self: disk.Disk, path: Path) -> None:
        if archive.data / "store" in path.parents:
            raise OSError(code, os.strerror(code), str(path))
        real(self, path)

    with monkeypatch.context() as patch:
        patch.setattr(disk.Disk, "sync_file", fail)
        assert main(["backup"]) == 2
    error = capsys.readouterr().err
    assert os.strerror(code) in error
    assert "next backup continues" in error
    assert "Tajn" not in error
    assert len(list(archive.data.glob("runs/*/run.json"))) == 1
    left = snapshot(archive.data / "store")
    assert before.items() <= left.items()
    check_records(archive.data)

    assert main(["backup"]) == 0
    assert b"new" in {content for _, content in snapshot(archive.data / "store").values()}


@pytest.mark.parametrize(
    ("free", "backup", "init_code"), [(60, 0, 0), (49, 0, 0), (9, 2, 2)], ids=["ok", "low", "none"]
)
def test_free_space(
    archive: Setup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    free: int,
    backup: int,
    init_code: int,
) -> None:
    monkeypatch.setenv("OPV_FREE_WARN", "50G")
    monkeypatch.setenv("OPV_FREE_MIN", "10G")
    monkeypatch.setattr(disk.Disk, "free_space", lambda self, path: free * GIGABYTE)

    assert main(["backup"]) == backup
    assert ("OPV_FREE_MIN" in capsys.readouterr().err) == (backup == 2)
    caplog.clear()
    assert main(["reindex"]) == 0
    assert any("GB free in" in r.message for r in caplog.records if r.levelname == "WARNING") == (
        free < 50
    )
    assert main(["gc", "--delete", "--yes"]) == 0
    assert not (archive.data / "store/garbage").exists()
    edit(install_file(archive), archive_id=None)
    assert main(["init", "--existing"]) == init_code


def test_backup_stops_soon(
    archive: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A mailbox that waits for Microsoft must not hold up the end of a failed backup."""

    class Client(GraphClient):
        def download(self, url: str, *args: Any, **options: Any) -> int:  # noqa: ANN401
            """Hold back the mail that cannot be stored until the other mailbox waits."""
            deadline = time.monotonic() + 10
            while "/new/" in url and not archive.tenant.requests("messages/wait/"):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            return super().download(url, *args, **options)

    monkeypatch.setattr(
        backup_command,
        "connect",
        lambda tokens: Client(tokens, base_url=archive.tenant.server.url),
    )
    archive.tenant.mailboxes["u0"].add("new", "in0", "Tajni predmet", mime=b"new")
    archive.tenant.mailboxes["u1"].add("wait", "in1", "Tajni predmet", mime=b"wait")
    archive.tenant.failures[r"messages/wait/\$value"] = graph_error(429, "Busy", Retry_After="3600")
    real = disk.Disk.create

    def fail(self: disk.Disk, path: Path, mode: int = 0o640) -> BinaryIO:
        if archive.data / "store" in path.parents:
            raise OSError(errno.EIO, "Input/output error", str(path))
        return real(self, path, mode)

    monkeypatch.setattr(disk.Disk, "create", fail)
    start = time.monotonic()
    assert main(["backup"]) == 2
    assert time.monotonic() - start < 10
    assert "Input/output error" in capsys.readouterr().err
    assert len(list(archive.data.glob("runs/*/run.json"))) == 1


def test_failure_after_the_run(
    archive: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(self: object, target: Path) -> None:
        raise OSError(errno.EIO, "Input/output error", str(target))

    monkeypatch.setattr(Index, "backup", fail)
    assert main(["backup"]) == 1
    assert "is complete, but the work after it failed" in capsys.readouterr().out
    assert len(list(archive.data.glob("runs/*/run.json"))) == 2


def test_broken_index(
    archive: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(self: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(Index, "clear", fail)
    assert main(["reindex"]) == 2
    assert "the index cannot be used: disk I/O error" in capsys.readouterr().err
