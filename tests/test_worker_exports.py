"""The worker's calls for exports: who may do what, and what happens to the files."""

import hashlib
import json
import os
import shutil
import sys
import time
import zipfile
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
import requests
from export_tools import USER, Setup, file, mail, steps
from worker_tools import Running, running_worker

from onpremvault.cli import main
from onpremvault.export.selection import Selection
from onpremvault.storage.exports import read_exports
from onpremvault.worker.exports import Exports, Handover
from onpremvault.worker.handover import WrongRange, find_range

MAIL = Selection("mail", None, state=date(2030, 1, 1)).to_json()


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    setup = Setup(tmp_path)
    setup.run((mail("a", "Tajni predmet", folder="Posao"), b"a" * 3_000_000), (mail("b"), b"b"))
    for name, value in {
        "OPV_DATA_DIR": str(setup.data),
        "OPV_INDEX_DIR": str(setup.index),
        "OPV_STATE_DIR": str(tmp_path / "state"),
        "OPV_CONFIG_DIR": str(tmp_path / "config"),
        "OPV_ARCHIVE_ID": setup.config.guard.archive_id or "",
        "OPV_TENANT_ID": "tenant",
        "OPV_ENV_FILE": str(tmp_path / "opv.env"),
    }.items():
        monkeypatch.setenv(name, value)
    allow("1")
    return setup


def allow(value: str) -> None:
    Path(os.environ["OPV_ENV_FILE"]).write_text(f'OPV_WORKER_EXPORTS="{value}"\n')


class Api:
    """Calls the worker directly, as the admin does."""

    def __init__(self, running: Running, exports: Exports) -> None:
        self.worker, self.exports = running.worker, exports

    def __call__(
        self, method: str, path: str, body: object = None, **headers: str
    ) -> requests.Response:
        return requests.request(
            method,
            f"{self.worker.url}/v1/{path}",
            json=body,
            headers={"Authorization": f"Bearer {self.worker.token}"} | headers,
            verify=False,
            timeout=20,
        )

    def start(self, **more: object) -> str:
        body = {"selection": MAIL | more, "client": "192.0.2.77"}
        answer = self("POST", "exports", body)
        assert answer.status_code == 200, answer.text
        return answer.json()["id"]

    def exports_list(self) -> list[dict[str, Any]]:
        return self("GET", "exports").json()["exports"]

    def wait(self, state: str) -> dict[str, Any]:
        end = time.monotonic() + 20
        while time.monotonic() < end:
            newest = self.exports_list()[0]
            if newest["state"] == state:
                return newest
            assert newest["state"] == "running", newest
            time.sleep(0.05)
        raise AssertionError(newest)


@pytest.fixture
def exports(setup: Setup) -> Exports:
    return Exports(os.environ, Path(os.environ["OPV_STATE_DIR"]))


@pytest.fixture
def api(setup: Setup, exports: Exports) -> Iterator[Api]:
    with running_worker(exports=exports) as running:
        yield Api(running, exports)


def staging(setup: Setup) -> list[str]:
    folder = setup.data / "exports"
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


# --- a whole export


def test_from_the_request_to_the_confirmation(setup: Setup, api: Api) -> None:
    id = api.start()
    found = api.wait("ready")
    assert (found["items"], found["left_out"], found["planned_items"]) == (2, 0, 2)
    assert found["expires"] and not found["downloaded"]
    folder = setup.data / "exports" / id
    assert folder.stat().st_mode & 0o777 == folder.parent.stat().st_mode & 0o777 == 0o700
    answer = api("GET", f"exports/{id}/file")
    assert answer.headers["X-Opv-Archive"] == api.worker.archive_id
    assert zipfile.ZipFile(BytesIO(answer.content)).testzip() is None
    assert api.exports_list()[0]["downloaded"] and staging(setup) == [id]
    wrong = api("POST", f"exports/{id}/confirm", {"sha256": "0" * 64}).json()
    sha256 = hashlib.sha256(answer.content).hexdigest()
    assert not wrong["confirmed"] and staging(setup) == [id]
    assert sha256 not in json.dumps(api.exports_list()) + str(answer.headers) + json.dumps(wrong)
    assert api("POST", f"exports/{id}/confirm", {"sha256": sha256}).json()["confirmed"]
    assert api.exports_list()[0]["state"] == "confirmed" and staging(setup) == []
    assert api("GET", f"exports/{id}/file").status_code == 404
    assert steps(setup.data) == ["requested", "completed", "downloaded", "confirmed"]
    request = read_exports(setup.data)[id].steps["requested"]
    assert (request["by"], request["admin"], request["client"]) == (
        "admin",
        "127.0.0.1",
        "192.0.2.77",
    )
    assert request["selection"] == MAIL


def test_nothing_about_items_in_the_logs(
    setup: Setup, api: Api, caplog: pytest.LogCaptureFixture
) -> None:
    (next((setup.data / "store").rglob("Tajni*.eml"))).unlink()
    api.start(owners=[USER], folders=["Posao", "Inbox"])
    assert api.wait("ready")["left_out"] == 1
    (log,) = Path(os.environ["OPV_STATE_DIR"]).glob("logs/export-*.log")
    for text in (log.read_text(), caplog.text):
        assert "Tajni" not in text and "Posao" not in text and USER not in text
    assert log.stat().st_mode & 0o777 == 0o600
    record = (setup.data / ".system/exports.jsonl").read_text()
    assert "Tajni" not in record


# --- what can be chosen


def test_names_and_preview(setup: Setup, api: Api) -> None:
    setup.run((mail("a", folder="Posao/2026"), b"a"), (file("f", "Prodaja/Docs/f.txt"), b"f"))
    assert api("GET", "folders?source=mail").json()["owners"] == [USER]
    assert api("GET", "folders?source=sharepoint").json()["owners"] == ["Prodaja"]
    query = f"folders?source=mail&owner={USER}&state="
    assert api("GET", query + "2030-01-01").json()["folders"] == ["Posao", "Posao/2026"]
    assert api("GET", query + "2026-12-22").json()["folders"] == ["Inbox", "Posao"]
    assert "Inbox" in api("GET", query + "everything").json()["folders"]
    plan = api("POST", "exports/preview", {"selection": MAIL}).json()
    assert (plan["items"], plan["size"], plan["fits"]) == (1, 3_000_000, True)
    assert steps(setup.data) == []
    for wrong in ("folders?source=x", "folders?source=mail&owner=x&state=2030-01-01", query + "x"):
        assert api("GET", wrong).status_code == 422
    for body in ({}, [], {"selection": MAIL | {"owners": ["../x"]}}, {"selection": None}):
        assert api("POST", "exports/preview", body).status_code == 422
        if isinstance(body, dict):
            body = body | {"client": "192.0.2.77"}
        assert api("POST", "exports", body).status_code == 422
    answer = api("POST", "exports", {"selection": MAIL, "client": "nobody\nx"})
    assert answer.status_code == 400 and steps(setup.data) == []


def test_not_enough_space(setup: Setup, api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(api.exports._env, "OPV_FREE_WARN", "9999T")
    assert api("POST", "exports/preview", {"selection": MAIL}).json()["fits"] is False
    answer = api("POST", "exports", {"selection": MAIL, "client": "192.0.2.77"})
    assert (answer.status_code, answer.json()["error"]) == (409, "space")
    assert steps(setup.data) == []


# --- off


@pytest.mark.parametrize("value", ["", "0", "yes", "11", None])
def test_off_by_default(
    setup: Setup, api: Api, value: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(api.exports._env, "OPV_WORKER_EXPORTS", "1")  # from when it was started
    if value is None:
        Path(os.environ["OPV_ENV_FILE"]).write_text("OPV_OTHER=1\n")
    else:
        allow(value)
    body = {"selection": MAIL, "client": "192.0.2.77", "sha256": "0" * 64}
    for method, path in (
        *(("GET", "folders?source=mail"), ("POST", "exports"), ("POST", "exports/preview")),
        *(("GET", "exports/2026-12-22_0030/file"), ("POST", "exports/2026-12-22_0030/cancel")),
        ("POST", "exports/2026-12-22_0030/confirm"),
    ):
        answer = api(method, path, body if method == "POST" else None)
        assert (answer.status_code, answer.json()["error"]) == (409, "exports-off"), path
    answer = api("GET", "exports").json()  # what has left the archive is always visible
    assert answer["allowed"] is False and answer["exports"] == []
    assert api("GET", "status").json()["exports"] is False
    assert steps(setup.data) == [] and staging(setup) == []


def test_settings_cannot_turn_it_on(setup: Setup, api: Api) -> None:
    allow("0")
    current = api("GET", "settings").json()
    assert not [name for name in current["settings"] if "export" in name.lower()]
    body = {"revision": current["revision"], "settings": {"exports": ["1"]}}
    assert api("PUT", "settings", body).status_code in (409, 422)
    assert api("GET", "status").json()["exports"] is False


def test_turned_off_while_a_file_waits(setup: Setup, api: Api) -> None:
    api.start()
    api.wait("ready")
    allow("0")
    newest = api.exports_list()[0]
    assert (newest["state"], newest["reason"]) == ("cancelled", "turned-off")
    assert staging(setup) == []


# --- running, cancelled, interrupted, expired


@pytest.fixture
def slow(tmp_path: Path, api: Api) -> Callable[[], None]:
    """Let exports stop after they have taken their lock, until the returned function is called."""
    go = tmp_path / "go"
    script = tmp_path / "slow.py"
    script.write_text(
        "import sys, time, pathlib\n"
        "import onpremvault.export.job as job\n"
        "from onpremvault.cli import main\n"
        "build = job.build\n"
        "def wait(*args):\n"
        f"    while not pathlib.Path({str(go)!r}).exists(): time.sleep(0.02)\n"
        "    return build(*args)\n"
        "job.build = wait\n"
        "sys.exit(main(['export-job', *sys.argv[1:]]))\n"
    )
    api.exports.command = [sys.executable, str(script)]
    return go.touch


def wait_for_file(setup: Setup, id: str) -> None:
    path = setup.data / "exports" / id / "export.zip"
    for _ in range(400):
        if path.exists():
            return
        time.sleep(0.05)
    raise AssertionError("the export does not start")


def test_only_one_and_cancel(setup: Setup, api: Api, slow: Callable[[], None]) -> None:
    id = api.start()
    answer = api("POST", "exports", {"selection": MAIL, "client": "192.0.2.77"})
    assert (answer.status_code, answer.json()["error"]) == (409, "export-active")
    assert api("GET", f"exports/{id}/file").status_code == 404
    wait_for_file(setup, id)
    assert api("POST", f"exports/{id}/cancel").status_code == 200
    assert api.exports_list()[0]["state"] == "cancelled" and staging(setup) == []
    assert api.exports._child and api.exports._child.poll() is not None
    assert api("POST", f"exports/{id}/cancel").status_code == 404
    assert steps(setup.data) == ["requested", "cancelled"]
    slow()
    api.start()
    api.wait("ready")


def test_continues_after_a_restart_of_the_worker(
    setup: Setup, api: Api, slow: Callable[[], None]
) -> None:
    first, second = api.start(), Exports(os.environ, Path(os.environ["OPV_STATE_DIR"]))
    wait_for_file(setup, first)
    assert second.recent()[0]["state"] == "running"
    slow()
    api.wait("ready")
    second.cancel(first)
    assert staging(setup) == []


def test_cancel_after_a_restart_of_the_worker(
    setup: Setup, api: Api, slow: Callable[[], None]
) -> None:
    id = api.start()
    wait_for_file(setup, id)
    Exports(os.environ, Path(os.environ["OPV_STATE_DIR"])).cancel(id)
    assert api.exports._child
    assert api.exports._child.wait(10) == 2
    assert staging(setup) == [] and steps(setup.data) == ["requested", "cancelled"]


def test_killed_process(setup: Setup, api: Api, slow: Callable[[], None]) -> None:
    id = api.start()
    wait_for_file(setup, id)
    assert api.exports._child
    api.exports._child.kill()
    api.exports._child.wait()
    newest = api.exports_list()[0]
    assert (newest["state"], newest["reason"]) == ("failed", "interrupted")
    assert staging(setup) == []


def test_process_that_cannot_start(setup: Setup, api: Api) -> None:
    api.exports.command = ["/nonexistent"]
    answer = api("POST", "exports", {"selection": MAIL, "client": "192.0.2.77"})
    assert answer.status_code == 503
    assert steps(setup.data) == ["requested", "failed"] and staging(setup) == []


def test_expired(setup: Setup, api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    id = api.start()
    content = (api.wait("ready"), api("GET", f"exports/{id}/file").content)[1]
    now = api.exports._clock
    monkeypatch.setattr(api.exports, "_clock", lambda: now() + timedelta(hours=3, minutes=59))
    assert api.exports_list()[0]["state"] == "ready"
    monkeypatch.setattr(api.exports, "_clock", lambda: now() + timedelta(hours=4, minutes=1))
    assert api("GET", f"exports/{id}/file").status_code == 404
    assert api.exports_list()[0]["state"] == "expired" and staging(setup) == []
    sha256 = hashlib.sha256(content).hexdigest()  # somebody checks the saved file later
    assert api("POST", f"exports/{id}/confirm", {"sha256": sha256}).json()["confirmed"]
    assert api.exports_list()[0]["state"] == "confirmed"
    monkeypatch.setattr(api.exports, "_clock", lambda: now() + timedelta(days=31))
    assert api.exports_list() == []


def test_only_its_own_folders_are_removed(setup: Setup, api: Api, tmp_path: Path) -> None:
    foreign = setup.data / "exports" / "2020-01-01_0000"
    precious = tmp_path / "precious"
    for folder in (foreign, precious, setup.data / "exports" / "notes"):
        folder.mkdir(parents=True)
        (folder / "x").write_bytes(b"x")
    id = api.start()
    api.wait("ready")
    shutil.rmtree(setup.data / "exports" / id)
    (setup.data / "exports" / id).symlink_to(precious)
    api.exports_list()
    assert api("POST", f"exports/{id}/cancel").status_code in (200, 404)
    assert (precious / "x").exists() and (foreign / "x").exists()
    assert "notes" in staging(setup)


@pytest.mark.parametrize("id", ["2026-01-01_0000", "..", "%2e%2e%2f%2e%2e", "x", "../store"])
def test_unknown_ids(setup: Setup, api: Api, id: str) -> None:
    for method, what in (("GET", "file"), ("POST", "cancel"), ("POST", "confirm")):
        body = {"sha256": "0" * 64} if what == "confirm" else None
        assert api(method, f"exports/{id}/{what}", body).status_code == 404


def test_missing_disk(setup: Setup, api: Api) -> None:
    setup.data.rename(setup.data.with_name("gone"))
    setup.data.mkdir()
    body = {"selection": MAIL, "client": "192.0.2.77"}
    for answer in (api("GET", "exports"), api("POST", "exports", body)):
        assert (answer.status_code, answer.json()["error"]) == (503, "archive")
    assert not list(setup.data.iterdir())  # nothing was written to the wrong disk


# --- downloads in parts


def test_resumed_download(setup: Setup, api: Api) -> None:
    id = api.start()
    size = api.wait("ready")["size"]
    path = f"exports/{id}/file"
    first = api("GET", path, Range="bytes=0-999")
    assert first.status_code == 206 and len(first.content) == 1000
    assert first.headers["Content-Range"] == f"bytes 0-999/{size}"
    tail = api("GET", path, Range="bytes=-100")
    assert len(tail.content) == 100 and "downloaded" not in steps(setup.data)
    rest = api("GET", path, Range="bytes=900-", **{"If-Range": first.headers["ETag"]})
    assert len(rest.content) == size - 900
    assert api.exports_list()[0]["downloaded"]
    whole = api("GET", path, Range="bytes=5-", **{"If-Range": '"another"'})
    assert whole.status_code == 200 and whole.content == first.content[:900] + rest.content
    assert steps(setup.data).count("downloaded") == 1
    beyond = api("GET", path, Range=f"bytes={size}-")
    assert beyond.status_code == 416


def test_asking_only_for_the_headers_is_no_download(setup: Setup, api: Api) -> None:
    id = api.start()
    size = api.wait("ready")["size"]
    answer = api("HEAD", f"exports/{id}/file")
    assert answer.status_code == 200 and answer.headers["Content-Length"] == str(size)
    assert not api.exports_list()[0]["downloaded"]


def test_broken_download_is_none(setup: Setup, api: Api) -> None:
    setup.run((mail("big"), os.urandom(30_000_000)))
    id = api.start()
    api.wait("ready")
    headers = {"Authorization": f"Bearer {api.worker.token}"}
    url = f"{api.worker.url}/v1/exports/{id}/file"
    with requests.get(url, headers=headers, verify=False, stream=True, timeout=20) as answer:
        assert len(answer.raw.read(100_000)) == 100_000
    time.sleep(0.5)
    assert not api.exports_list()[0]["downloaded"]


def test_ranges() -> None:
    assert find_range("", 10) is None and find_range("bytes=-", 10) is None
    assert find_range("bytes=0-", 10) == (0, 10)
    assert find_range("bytes=2-3", 10) == (2, 4) and find_range("bytes=2-99", 10) == (2, 10)
    assert find_range("bytes=-3", 10) == (7, 10) and find_range("bytes=-99", 10) == (0, 10)
    assert find_range("bytes=3-2", 10) is None and find_range("bytes=0-1,3-4", 10) is None
    for text in ("bytes=10-", "bytes=-0"):
        with pytest.raises(WrongRange):
            find_range(text, 10)
    parts = Handover(10, [])
    assert not parts.add(5, 10) and not parts.add(0, 4) and not parts.add(3, 4)
    assert parts.add(4, 5)


# --- by hand


def test_command(
    setup: Setup,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allow("0")  # whoever has a shell here can read the archive anyway
    target = tmp_path / "out"
    target.mkdir()
    assert main(["export", "mail", "all", "--to", str(target)]) == 0
    (path,) = target.iterdir()
    output = capsys.readouterr().out
    id = next(iter(read_exports(setup.data)))
    sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    assert sha256 in output and id in path.name
    request = read_exports(setup.data)[id].steps["requested"]
    assert request["by"] == "shell" and "client" not in request

    class Input:
        text = "0" * 64

        def read(self, size: int) -> str:
            return self.text

    monkeypatch.setattr(sys, "stdin", Input())
    assert main(["export-confirm", id]) == 1
    Input.text = f"{sha256}  {path}\n"
    assert main(["export-confirm", id]) == 0
    assert read_exports(setup.data)[id].counts
    for wrong in (
        ["mail", "all", "--to", str(setup.data / "store")],
        ["mail", "all", "--to", str(tmp_path / "missing")],
        ["mail", "nobody@example.com", "--to", str(target)],
        ["sharepoint", "all", "--to", str(target), "--format", "mbox"],
    ):
        assert main(["export", *wrong]) == 2
    assert "ERROR" in capsys.readouterr().err and len(list(target.iterdir())) == 1


def test_exports_by_hand_are_shown_but_not_available(
    setup: Setup, api: Api, tmp_path: Path
) -> None:
    assert main(["export", "mail", "all", "--to", str(tmp_path)]) == 0
    (found,) = api.exports_list()
    assert (found["by"], found["state"], found["expires"]) == ("shell", "ready", None)
    assert api("GET", f"exports/{found['id']}/file").status_code == 404
    assert api("POST", f"exports/{found['id']}/cancel").status_code == 404
