"""The pages about exports, with a real worker and a real browser session."""

import hashlib
import html
import json
import os
import re
import time
import zipfile
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
import requests
from export_tools import USER, Setup, file, mail, steps
from web_tools import PASSWORD, browser, log_in, serve_page, token
from worker_tools import pair, running_worker

from onpremvault.admin.answers import BadAnswer, read_exports
from onpremvault.admin.client import NOT_UNDERSTOOD, OTHER_WORKER, Unusable, WorkerClient
from onpremvault.admin.pairing import Worker
from onpremvault.export.commands import find_hash
from onpremvault.web.exports import file_name
from onpremvault.worker.exports import Exports

OTHER = "other@example.com"


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    setup = Setup(tmp_path)
    setup.run(
        (mail("a", "Tajni predmet", folder="Posao & co"), os.urandom(3_000_000)),
        (mail("b"), b"b"),
        (mail("c", user="u2", address=OTHER), b"c"),
        (file("f", "Prodaja/Docs/f.txt"), b"f"),
    )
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


@pytest.fixture
def url(setup: Setup) -> Iterator[str]:
    exports = Exports(os.environ, Path(os.environ["OPV_STATE_DIR"]))
    with running_worker(exports=exports) as running:
        pair(running)
        with serve_page() as url:
            yield url


def get(url: str, **options: Any) -> requests.Response:  # noqa: ANN401
    return browser.get(url, timeout=20, allow_redirects=False, **options)


def post(url: str, path: str, fields: dict[str, Any], **headers: str) -> requests.Response:
    data = {"token": token(url)} | fields
    return browser.post(
        url + path, data=data, headers={"Origin": url} | headers, timeout=20, allow_redirects=False
    )


CHOICE = {
    **{"source": "mail", "owners": "some", "owner": USER, "state": "date", "date": "2030-01-01"},
    **{"first": "", "last": "", "format": "zip"},
}


def counted(page: requests.Response) -> dict[str, Any]:
    """Return the field with what was counted, from the page with the check."""
    assert page.status_code == 200, page.text
    found = re.search(r'name="selection" value="([^"]+)"', page.text)
    assert found
    return {"selection": html.unescape(found[1])}


def start(url: str, **choice: object) -> str:
    fields = counted(post(url, "/export/check", CHOICE | choice)) | {"password": PASSWORD}
    answer = post(url, "/export/start", fields)
    assert answer.status_code == 303, answer.text
    assert answer.headers["Location"] == "/export?notice=started"
    for _ in range(200):
        page = get(f"{url}/export").text
        if "Running" not in page:
            break
        time.sleep(0.05)
    found = re.search(r"/export/([0-9_-]+)/file", page)
    assert found, page
    return found[1]


def test_whole_way(setup: Setup, url: str) -> None:
    page = get(f"{url}/export").text
    assert USER in page and OTHER in page and "no exports in the last 30 days" in page
    check = post(url, "/export/check", CHOICE)
    assert "<td>2</td>" in check.text and "Posao &amp; co" in check.text
    id = start(url)
    answer = get(f"{url}/export/{id}/file")
    assert answer.headers["Content-Disposition"] == f'attachment; filename="backup-1_{id}.zip"'
    assert answer.headers["Content-Type"] == "application/zip"
    assert "no-store" in answer.headers["Cache-Control"]
    with zipfile.ZipFile(BytesIO(answer.content)) as archive:
        assert archive.testzip() is None and len(archive.namelist()) == 3
    page = get(f"{url}/export").text
    sha256 = hashlib.sha256(answer.content).hexdigest()
    assert "Downloaded, not confirmed" in page and sha256 not in page.lower()
    assert f'SHA256 "$HOME\\Downloads\\backup-1_{id}.zip"' in html.unescape(page)
    table = "Algorithm       Hash                Path\n---------       ----        ----\n"
    for output, text in (
        ("", "not exactly one SHA-256"),
        (table + "SHA256  " + "0" * 64, "not the SHA-256 of the exported file"),
    ):
        wrong = post(url, f"/export/{id}/confirm", {"output": output})
        assert wrong.status_code == 400 and text in wrong.text and sha256 not in wrong.text.lower()
    output = f"{table}SHA256          {sha256.upper()}   C:\\Users\\x\\Downloads\\a.zip\n\n"
    answer = post(url, f"/export/{id}/confirm", {"output": output})
    assert answer.headers["Location"] == "/export?notice=confirmed"
    assert "Confirmed" in get(f"{url}/export").text
    assert get(f"{url}/export/{id}/file").status_code == 404
    assert steps(setup.data) == ["requested", "completed", "downloaded", "confirmed"]
    assert not list((setup.data / "exports").iterdir())


def test_resumed_by_the_browser(setup: Setup, url: str) -> None:
    id = start(url)
    first = get(f"{url}/export/{id}/file", headers={"Range": "bytes=0-99"})
    assert first.status_code == 206 and len(first.content) == 100
    rest = get(
        f"{url}/export/{id}/file",
        headers={"Range": "bytes=100-", "If-Range": first.headers["ETag"]},
    )
    assert rest.status_code == 206
    assert zipfile.ZipFile(BytesIO(first.content + rest.content)).testzip() is None
    beyond = get(f"{url}/export/{id}/file", headers={"Range": "bytes=999999999-"})
    assert beyond.status_code == 416 and not beyond.content
    assert browser.head(f"{url}/export/{id}/file", timeout=10).status_code == 405


def test_folders(setup: Setup, url: str) -> None:
    fields = counted(post(url, "/export/check", CHOICE))
    one = {"folders": "some", "folder": "Inbox"}
    changed = post(url, "/export/start", fields | one | {"password": PASSWORD})
    assert changed.status_code == 400 and "The folders have changed" in changed.text
    assert steps(setup.data) == []
    again = post(url, "/export/start", fields | one | {"count": "1"})
    assert "Folders: Inbox" in again.text and "<td>1</td>" in again.text
    fields = counted(again) | one | {"password": PASSWORD}
    assert post(url, "/export/start", fields).status_code == 303
    (line,) = (setup.data / ".system/exports.jsonl").read_text().splitlines()[:1]
    assert json.loads(line)["selection"]["folders"] == ["Inbox"]
    assert json.loads(line)["client"] == "127.0.0.1"
    for folder in ("../Inbox", "Nothing"):
        wrong = fields | {"folder": folder, "count": "1"}
        assert post(url, "/export/start", wrong).status_code == 409


def test_files_and_all_mailboxes(setup: Setup, url: str) -> None:
    assert "Prodaja" in get(f"{url}/export?source=sharepoint").text
    assert "nothing of this kind" in get(f"{url}/export?source=onedrive").text
    sites = {"source": "sharepoint", "owners": "all", "date": "2030-01-01", "format": "mbox"}
    assert "SharePoint sites: all" in post(url, "/export/check", sites).text
    everything = CHOICE | {"owners": "all", "state": "everything", "format": "mbox", "pim": "yes"}
    page = post(url, "/export/check", everything).text
    assert "Everything ever archived" in page and "MBOX" in page and "<td>3</td>" in page


@pytest.mark.parametrize(
    ("change", "text"),
    [
        ({"owner": []}, "Choose at least one"),
        ({"owner": "nobody@example.com"}, "Not in the archive"),
        ({"date": "x"}, "date is not valid"),
        ({"first": "2026-02-01", "last": "2026-01-01"}, "after the last one"),
        ({"date": "2020-01-01"}, "archive or its index"),
        ({"source": "teams"}, "not known"),
    ],
)
def test_wrong_choices(setup: Setup, url: str, change: dict[str, Any], text: str) -> None:
    answer = post(url, "/export/check", CHOICE | change)
    assert answer.status_code == 400 and text in answer.text
    assert steps(setup.data) == []


# --- who may do it


def test_password_for_every_export(setup: Setup, url: str) -> None:
    fields = counted(post(url, "/export/check", CHOICE))
    for password in ("", "wrong", "wrong"):
        answer = post(url, "/export/start", fields | {"password": password})
        assert answer.status_code == 403 and "The password is wrong" in answer.text
    assert steps(setup.data) == []
    for _ in range(2):
        post(url, "/export/start", fields | {"password": "wrong"})
    answer = post(url, "/export/start", fields | {"password": PASSWORD})
    assert answer.status_code == 403 and "Too many wrong passwords" in answer.text
    assert steps(setup.data) == [] and get(f"{url}/").status_code == 200  # still logged in


def test_another_session_needs_the_password(setup: Setup, url: str) -> None:
    id = start(url)
    browser.cookies.clear()
    assert get(f"{url}/export/{id}/file").headers["Location"] == "/login"
    assert log_in(url).status_code == 303
    refused = get(f"{url}/export/{id}/file")
    assert refused.status_code == 403 and "Enter the password" in refused.text
    assert post(url, f"/export/{id}/unlock", {"password": "wrong"}).status_code == 400
    assert get(f"{url}/export/{id}/file").status_code == 403
    assert post(url, f"/export/{id}/unlock", {"password": PASSWORD}).status_code == 303
    assert get(f"{url}/export/{id}/file").status_code == 200


def test_forms_of_others(setup: Setup, url: str) -> None:
    fields = counted(post(url, "/export/check", CHOICE)) | {"password": PASSWORD}
    id = start(url)
    before = steps(setup.data)
    for path, data in (
        *(("/export/check", CHOICE), ("/export/start", fields)),
        *((f"/export/{id}/{what}", {"password": PASSWORD}) for what in ("unlock", "cancel")),
        (f"/export/{id}/confirm", {"output": "0" * 64}),
    ):
        assert post(url, path, data, Origin="https://evil.example").status_code == 403
        assert post(url, path, data | {"token": "x"}).status_code == 403
    for strange in ("..%2f..%2fbackup", "2026-01-01_0000x", "%2e%2e"):
        answer = post(url, f"/export/{strange}/cancel", {})
        assert answer.status_code in (403, 404)
        assert get(f"{url}/export/{strange}/file").status_code in (403, 404)
    assert steps(setup.data) == before


def test_cancel(setup: Setup, url: str) -> None:
    id = start(url)
    assert post(url, f"/export/{id}/cancel", {}).headers["Location"] == "/export?notice=cancelled"
    assert "Cancelled" in get(f"{url}/export").text
    assert steps(setup.data)[-1] == "cancelled" and not list((setup.data / "exports").iterdir())
    assert post(url, f"/export/{id}/cancel", {}).status_code == 400


def test_off(setup: Setup, url: str) -> None:
    fields = counted(post(url, "/export/check", CHOICE)) | {"password": PASSWORD}
    assert "Exports are on" in get(f"{url}/").text
    allow("0")
    page = get(f"{url}/export").text
    assert "Exports are off" in page and "OPV_WORKER_EXPORTS" in page and "New export" not in page
    assert "Exports are off in this worker" in post(url, "/export/check", CHOICE).text
    assert post(url, "/export/start", fields).status_code == 409
    assert "Exports are on" not in get(f"{url}/").text and steps(setup.data) == []


def test_nothing_private_in_the_logs(
    setup: Setup, url: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    id = start(url, owner=USER)
    get(f"{url}/export/{id}/file")
    for private in ("Tajni", "Posao", USER, PASSWORD):
        assert private not in caplog.text
    assert f"export {id} started from 127.0.0.1" in caplog.text


# --- workers that are not what they should be


def test_worker_without_exports(setup: Setup, url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from onpremvault.admin.client import Declined

    def old(*_: object, **__: object) -> None:
        raise Declined(404, "unknown-call", [])

    monkeypatch.setattr(WorkerClient, "exports", old)
    page = get(f"{url}/export")
    assert page.status_code == 200 and "too old for exports" in page.text


@pytest.mark.parametrize("sent", [0, 1000, 400_000])
def test_worker_stops_in_the_middle(
    setup: Setup, url: str, sent: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from onpremvault.admin.client import Download

    id = start(url)

    def chunks(self: Download) -> Iterator[bytes]:
        if sent:
            yield b"x" * sent
        raise Unusable("it cannot be reached")

    monkeypatch.setattr(Download, "chunks", chunks)
    with pytest.raises(requests.RequestException):  # never a short file that looks complete
        _ = get(f"{url}/export/{id}/file").content


def test_foreign_file(setup: Setup, url: str) -> None:
    from dataclasses import replace

    id = start(url)
    from onpremvault.admin.pairing import WorkerStore

    (worker,) = WorkerStore.from_env(os.environ).load()
    download = WorkerClient(worker).download(id, {})
    download.close()
    with pytest.raises(Unusable, match=OTHER_WORKER):
        WorkerClient(replace(worker, tenant_id="another")).download(id, {})


class FakeResponse:
    def __init__(self, status: int, **headers: str) -> None:
        self.status_code = status
        self.headers = {name.replace("_", "-"): value for name, value in headers.items()}


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(200),
        FakeResponse(200, Content_Length="-1"),
        FakeResponse(200, Content_Length="5", Content_Range="bytes 0-4/5"),
        FakeResponse(206, Content_Length="5"),
        FakeResponse(206, Content_Length="5", Content_Range="bytes 0-4/5\r\nX: y"),
        FakeResponse(200, Content_Length="5", ETag='"a"; x'),
        FakeResponse(200, Content_Length="5", Content_Encoding="gzip"),
    ],
)
def test_wrong_headers(response: Any) -> None:  # noqa: ANN401
    from onpremvault.admin.client import Download

    with pytest.raises(BadAnswer):
        Download(requests.Session(), response)
    assert NOT_UNDERSTOOD


def test_wrong_answers() -> None:
    good: dict[str, Any] = {
        **{"id": "2026-12-22_0030", "state": "ready", "downloaded": False, "by": "admin"},
        **{"client": "192.0.2.1", "requested": "2026-12-22T00:30:00Z", "expires": None},
        "selection": None,
    }
    allowed, (export,) = read_exports({"allowed": True, "exports": [good]})
    assert allowed and export.items is None
    for change in (
        *({"id": "../x"}, {"id": "2026-12-22_0030\n"}, {"state": "x"}, {"by": "me"}, {"items": -1}),
        *({"selection": {}}, {"requested": "x"}, {"progress": []}, {"downloaded": 1}),
    ):
        with pytest.raises(BadAnswer):
            read_exports({"allowed": True, "exports": [good | change]})


def test_names_of_files() -> None:
    def name(text: str) -> str:
        return file_name(Worker("a", "t", "h", 1, "f", text, "t"), "2026-12-22_0030")

    assert name("backup-1") == "backup-1_2026-12-22_0030.zip"
    assert name('a"; rm $(x)`\r\nč') == "a-rm-x_2026-12-22_0030.zip"
    assert name("čšž") == "export_2026-12-22_0030.zip"


def test_finding_the_hash() -> None:
    sha256 = "0123456789abcdef" * 4
    for text in (
        sha256,
        f"Algorithm : SHA256\nHash      : {sha256.upper()}\nPath      : C:\\a.zip\n",
        f"SHA256  {sha256[:40]}\n        {sha256[40:]}  C:\\a.zip",
        f"{sha256} {sha256.upper()}",
    ):
        assert find_hash(text) == sha256
    for text in ("", sha256[:-1], sha256 + "0", f"{sha256} {'0' * 64}"):
        assert find_hash(text) is None
