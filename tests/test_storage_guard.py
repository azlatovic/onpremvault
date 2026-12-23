"""Mount check, write probe and free space."""

import errno
import io
import logging
import os
from pathlib import Path

import pytest
from archive_tools import START, open_archive, read_tree

from onpremvault.config import ConfigError, load_storage_config
from onpremvault.storage import ArchiveError, Item, guard
from onpremvault.storage.disk import Disk
from onpremvault.storage.guard import GIGABYTE, Guard, Mount, check_mount, find_mount, probe

ROOT = "1 0 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
NAS = "3 2 0:5 / /data/nas rw - nfs4 nas:/x rw\n"
DATA = "2 1 8:17 /onpremvault /data rw shared:2 master:3 - xfs /dev/sdb1 rw\n"


@pytest.mark.parametrize(
    ("path", "mounts", "expected"),
    [
        ("/data/dev", "", Mount("/", "ext4")),
        ("/data", DATA, Mount("/data", "xfs")),
        ("/data/dev", DATA, Mount("/data", "xfs")),
        ("/data2/dev", DATA, Mount("/", "ext4")),
        (
            "/data/nas/a",
            DATA + NAS,
            Mount("/data/nas", "nfs4"),
        ),
        (
            "/data/nas/a",
            NAS + DATA,
            Mount("/data/nas", "nfs4"),
        ),
        (
            "/my disk/a",
            "2 1 8:2 / /my\\040disk rw - ext4 /dev/b rw\n",
            Mount("/my disk", "ext4"),
        ),
        ("/data", DATA + "3 2 0:5 / /data rw - cifs //nas/x rw\n", Mount("/data", "cifs")),
        ("/data", "2 1 8:17 / /data rw - xfs /dev/sdb1 rw\n", Mount("/data", "xfs")),
    ],
    ids="unmounted mounted below similar nested nested-first space over no-options".split(),
)
def test_find_mount(path: str, mounts: str, expected: Mount) -> None:
    assert find_mount(Path(path), ROOT + mounts) == expected


def test_link_to_an_unmounted_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What counts is where the files really go."""
    (tmp_path / "real").mkdir()
    (tmp_path / "mounted").mkdir()
    (tmp_path / "mounted/link").symlink_to(tmp_path / "real")
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(f"{ROOT}2 1 8:17 / {tmp_path}/mounted rw - xfs /dev/sdb1 rw\n")
    monkeypatch.setattr(guard, "MOUNTINFO", mountinfo)

    assert check_mount(tmp_path / "mounted", Guard(None))[0].filesystem == "xfs"
    with pytest.raises(ArchiveError, match="not on a mounted disk"):
        check_mount(tmp_path / "mounted/link", Guard(None))


@pytest.mark.parametrize("filesystem", ["nfs", "nfs4", "cifs", "smb3", "xfs", "zfs"])
def test_network_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filesystem: str
) -> None:
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(f"{ROOT}2 1 0:5 / {tmp_path} rw - {filesystem} nas:/x rw\n")
    monkeypatch.setattr(guard, "MOUNTINFO", mountinfo)

    _, warnings = check_mount(tmp_path, Guard(None))
    assert any("network filesystem" in warning for warning in warnings) == (
        filesystem not in ("xfs", "zfs")
    )


class BadDisk(Disk):
    """Fails one kind of operation, and counts all of them."""

    def __init__(self, bad: str = "", code: int = errno.EIO) -> None:
        self.bad, self.code = bad, code
        self.calls: list[str] = []

    def _step(self, name: str) -> None:
        self.calls.append(name)
        if name == self.bad:
            raise OSError(self.code, os.strerror(self.code))

    def create(self, path: Path, mode: int = 0o640) -> io.BufferedWriter:  # type: ignore[override]
        self._step("create")
        return super().create(path, mode)  # type: ignore[return-value]

    def append(self, file: io.BufferedWriter, content: bytes) -> None:  # type: ignore[override]
        self._step("append")
        super().append(file, content)

    def read(self, path: Path) -> bytes:
        self._step("read")
        return b"other" if self.bad == "content" else super().read(path)

    def link(self, source: Path, target: Path) -> None:
        self._step("link")
        super().link(source, target)


@pytest.fixture
def data(tmp_path: Path) -> Path:
    (tmp_path / "data/.system").mkdir(parents=True)
    return tmp_path / "data"


def test_probe(data: Path) -> None:
    assert probe(Disk(), data)
    assert not probe(BadDisk("link", errno.EPERM), data)
    assert not probe(BadDisk("link", errno.EOPNOTSUPP), data)
    assert read_tree(data) == {}


@pytest.mark.parametrize("code", [errno.EIO, errno.EROFS])
@pytest.mark.parametrize("bad", ["create", "append", "read", "link"])
def test_probe_fails_once(data: Path, bad: str, code: int) -> None:
    disk = BadDisk(bad, code)
    with pytest.raises(OSError, match=os.strerror(code)):
        probe(disk, data)
    assert disk.calls.count(bad) == 1
    assert read_tree(data) == {}


def test_probe_compares_the_content(data: Path) -> None:
    with pytest.raises(ArchiveError, match="other content"):
        probe(BadDisk("content"), data)
    assert read_tree(data) == {}


def test_errors_of_open_files_name_the_path(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(descriptor: int) -> None:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="Input/output error") as exc_info:
        probe(Disk(), data)
    assert ".probe-" in str(exc_info.value)
    with pytest.raises(OSError, match="Input/output error") as exc_info:
        Disk().sync_folder(data)
    assert exc_info.value.filename == str(data)


def test_space_runs_out_during_a_run(tmp_path: Path) -> None:
    class Filling(Disk):
        free = 100

        def free_space(self, path: Path) -> int:
            return self.free

    data = tmp_path / "data"
    data.mkdir()
    open_archive(data, tmp_path / "index").close()
    disk = Filling()
    with open_archive(data, tmp_path / "index", disk=disk) as archive:
        archive._guard = Guard(archive._guard.archive_id, "tenant", True, 0, 50)
        run = archive.begin_run()
        for n in range(299):
            if n == 250:
                disk.free = 49
            run.put_item(Item(f"k{n}", "s", "file", f"{n}", START, "1"), io.BytesIO(b"%d" % n))
        with pytest.raises(ArchiveError, match="OPV_FREE_MIN"):
            run.finish_run()
    assert not list(data.glob("runs/*/run.json"))
    assert len([path for path in (data / "store").iterdir() if path.name[0] != "."]) == 200


def test_state_is_logged_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    data = tmp_path / "data"
    data.mkdir()
    with open_archive(data, tmp_path / "index") as archive:
        archive.check_and_log()
        archive.begin_run()
    lines = [record.message for record in caplog.records if "hardlinks" in record.message]
    assert len(lines) == 1
    assert "mounted at" in lines[0] and "GB free, hardlinks supported" in lines[0]


def test_settings() -> None:
    env = {"OPV_DATA_DIR": "/data", "OPV_INDEX_DIR": "/index"}
    defaults = load_storage_config(env).guard
    assert defaults == Guard(None, None, False, 50 * GIGABYTE, 10 * GIGABYTE)

    settings = {"OPV_FREE_WARN": "1t", "OPV_FREE_MIN": "500M", "OPV_ALLOW_UNMOUNTED": "1"}
    config = load_storage_config({**env, **settings, "OPV_ARCHIVE_ID": "id"}).guard
    assert config == Guard("id", None, True, 1 << 40, 500 << 20)

    wrong = {"OPV_FREE_WARN": "10%", "OPV_FREE_MIN": "-1", "OPV_ALLOW_UNMOUNTED": "yes"}
    with pytest.raises(ConfigError) as exc_info:
        load_storage_config({**env, **wrong})
    assert len(str(exc_info.value).splitlines()) == 3
