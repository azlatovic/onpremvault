"""Archives of another format version are refused by every command."""

import io
import json
from pathlib import Path

import pytest
from archive_tools import START, Clock, read_tree

from onpremvault.cli import main
from onpremvault.storage import Archive, ArchiveError, Item
from onpremvault.storage.disk import Disk


@pytest.fixture
def data(tmp_path: Path) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    return path


def back_up(data: Path, *, finish: bool = True) -> None:
    with Archive.open(data, data.parent / "index", clock=Clock()) as archive:
        run = archive.begin_run()
        run.put_item(Item("a", "s", "file", "a", START, "1"), io.BytesIO(b"x"))
        if finish:
            run.finish_run()


def set_version(path: Path, version: int) -> None:
    content = json.loads(path.read_text())
    path.chmod(0o644)
    path.write_text(json.dumps({**content, "format": version}))


@pytest.mark.parametrize("install_file", ["old", "missing", "damaged"])
@pytest.mark.parametrize("command", ["view", "reindex", "gc", "gc --delete"])
def test_commands_refuse_version_1(
    data: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    install_file: str,
) -> None:
    back_up(data)
    install = data / ".system/install.json"
    [run_file] = data.glob("runs/*/run.json")
    set_version(run_file, 1)
    if install_file == "old":
        set_version(install, 1)
    elif install_file == "missing":
        install.unlink()
    else:
        install.write_text("{")
    before = read_tree(data), read_tree(data.parent / "index")
    monkeypatch.setenv("OPV_DATA_DIR", str(data))
    monkeypatch.setenv("OPV_INDEX_DIR", str(data.parent / "index"))

    arguments = command.split()
    if command == "view":
        arguments += ["2026-12-31", str(data.parent / "view")]
    if command == "gc --delete":
        arguments += ["--yes"]
    assert main(arguments) == 2

    error = capsys.readouterr().err
    assert f"{data} has storage format 1" in error
    assert "empty both OPV_DATA_DIR and OPV_INDEX_DIR" in error
    assert "opv backup" in error
    assert (read_tree(data), read_tree(data.parent / "index")) == before


def test_backup_refuses_version_1(data: Path) -> None:
    back_up(data)
    set_version(data / ".system/install.json", 1)

    with pytest.raises(ArchiveError, match="storage format 1"):
        Archive.open(data, data.parent / "index")


def test_newer_version_is_refused(data: Path) -> None:
    back_up(data)
    set_version(data / ".system/install.json", 3)

    with pytest.raises(ArchiveError, match="storage format 3.*newer version of opv"):
        Archive.open(data, data.parent / "index")


def test_unlabelled_runs_are_refused(data: Path) -> None:
    """Version 1 wrote install.json only at the end, so an interrupted first run had none."""
    (data / "runs/2026-12-22_0030").mkdir(parents=True)

    with pytest.raises(ArchiveError, match="storage format 1"):
        Archive.open(data, data.parent / "index")


def test_version_is_recorded_before_the_first_run(data: Path) -> None:
    class Recorder(Disk):
        def make_folder(self, path: Path) -> list[Path]:
            if path.parent.name == "runs":
                install = json.loads((data / ".system/install.json").read_text())
                assert install["format"] == 2
                seen.append(path)
            return super().make_folder(path)

    seen: list[Path] = []
    with Archive.open(data, data.parent / "index", clock=Clock(), disk=Recorder()) as archive:
        archive.begin_run()
    assert len(seen) == 1

    back_up(data)  # the interrupted run does not block the next one


def test_lost_install_file_is_written_again(data: Path) -> None:
    back_up(data)
    (data / ".system/install.json").unlink()

    back_up(data)

    assert json.loads((data / ".system/install.json").read_text())["format"] == 2
