"""``opv view``, ``opv reindex``, ``opv gc`` and their settings."""

import io
from datetime import datetime
from pathlib import Path

import pytest
from archive_tools import START, TENANT, Clock, archive_id, open_archive, read_tree

from onpremvault.archive_commands import parse_time
from onpremvault.cli import main
from onpremvault.config import ConfigError, load_storage_config
from onpremvault.storage import Item, Retention


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data, index = tmp_path / "data", tmp_path / "index"
    data.mkdir()
    for name in ("OPV_HARDLINKS", "OPV_KEEP_DAILY", "OPV_KEEP_WEEKLY", "OPV_KEEP_MONTHLY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPV_DATA_DIR", str(data))
    monkeypatch.setenv("OPV_INDEX_DIR", str(index))
    with open_archive(data, index, clock=Clock()) as archive:
        run = archive.begin_run()
        run.put_item(Item("a", "s", "file", "docs/a.txt", START, "1"), io.BytesIO(b"content"))
        run.finish_run()
    monkeypatch.setenv("OPV_TENANT_ID", TENANT)
    monkeypatch.setenv("OPV_ARCHIVE_ID", str(archive_id(data)))
    return data


def test_view(data: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["view", "2026-12-23", str(tmp_path / "view")]) == 0

    assert read_tree(tmp_path / "view") == {"docs/a.txt": b"content"}
    assert "1 items from run 2026-12-22_0030" in capsys.readouterr().out
    assert main(["view", "2026-12-01", str(tmp_path / "early")]) == 2
    assert main(["view", "2026-12-23", str(tmp_path / "view")]) == 2


def test_reindex(data: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["reindex"]) == 0
    assert "1 runs, 1 current items" in capsys.readouterr().out

    (data / "store/docs/a.txt").unlink()
    assert main(["reindex"]) == 1
    assert "PROBLEM: content is missing or damaged: docs/a.txt" in capsys.readouterr().err


def test_gc(data: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (data / "store/leftover").write_bytes(b"123")

    assert main(["gc"]) == 0
    assert capsys.readouterr().out == (
        "leftover\n1 unreferenced files, 3 bytes. Nothing was deleted.\n"
    )
    assert (data / "store/leftover").exists()


def test_missing_data_folder(data: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data.rename(data.with_name("elsewhere"))

    assert main(["reindex"]) == 2
    assert "does not exist" in capsys.readouterr().err


def test_parse_time() -> None:
    assert parse_time("2026-12-22") == datetime(2026, 12, 22, 23, 59, 59, 999999).astimezone()
    assert parse_time("2026-12-22T01:30") == datetime(2026, 12, 22, 1, 30).astimezone()
    assert parse_time("2026-12-22T00:30Z") == START


def test_storage_settings() -> None:
    env = {"OPV_DATA_DIR": "/data", "OPV_INDEX_DIR": "/index"}
    config = load_storage_config({**env, "OPV_KEEP_DAILY": "", "OPV_HARDLINKS": ""})
    assert (config.hardlinks, config.retention) == ("auto", Retention(30, 52, None))

    settings = {"OPV_KEEP_DAILY": "7", "OPV_KEEP_WEEKLY": "ALL", "OPV_KEEP_MONTHLY": "0"}
    config = load_storage_config({**env, **settings, "OPV_HARDLINKS": "off"})
    assert (config.hardlinks, config.retention) == ("off", Retention(7, None, 0))


def test_wrong_storage_settings() -> None:
    with pytest.raises(ConfigError) as exc_info:
        load_storage_config(
            {"OPV_DATA_DIR": "data", "OPV_HARDLINKS": "yes", "OPV_KEEP_DAILY": "-1"}
        )

    assert len(str(exc_info.value).splitlines()) == 4
