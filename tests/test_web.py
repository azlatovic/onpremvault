"""The status page: what it shows, what it never shows, and who may press its buttons."""

import hashlib
import os
import re
import socket
import sys
import threading
import time
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from backup_tools import Setup, command_setup, two_mailboxes
from fake_graph import Reply, graph_error
from fake_mailbox import FakeTenant
from fake_sharepoint import FakeItem, FakeSharePoint
from test_backup_pim import contact, event
from test_sites import join, lines
from web_tools import browser, log_in, serve, token

from onpremvault.cli import main
from onpremvault.history import History, PartKey, Recorder
from onpremvault.storage import RunSummary, ScopeSummary
from onpremvault.storage.lock import WriterLock
from onpremvault.web.charts import Slot, bar_chart, level_chart, size_text, slots
from onpremvault.worker import launcher as launch
from onpremvault.worker.launcher import Launcher

PAGES = ("/", "/history?days=7", "/history?days=365", "/runs/1", "/system", "/progress")
SCRIPT = Path(__file__).with_name("backup_process.py")


@pytest.fixture
def state() -> Path:
    return Path(os.environ["OPV_STATE_DIR"])


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    with two_mailboxes() as tenant:
        yield tenant


@pytest.fixture
def setup(tmp_path: Path, tenant: FakeTenant, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    with command_setup(tmp_path, tenant, monkeypatch) as setup:
        setup.create()
        monkeypatch.setenv("FAKE_GRAPH", tenant.server.url)
        yield setup


@pytest.fixture
def launcher(setup: Setup, state: Path) -> Launcher:
    """Starts real processes that back up the fake tenant."""
    launcher = Launcher(os.environ, state, History(state))
    launcher.command = [sys.executable, str(SCRIPT), "backup", "--trigger", launch.TRIGGER]
    return launcher


def press(url: str, button: str) -> str:
    """Press a button like a browser does and return the text of the page after it."""
    response = browser.post(
        f"{url}/{button}", data={"token": token(url)}, headers={"Origin": url}, timeout=20
    )
    assert response.status_code == 200
    return response.text


def wait_for(condition: Callable[[], object]) -> None:
    end = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.02)


def snapshot(root: Path) -> dict[str, tuple[object, ...]]:
    """Return everything that writing to a folder would change; not the times of reading."""
    found: dict[str, tuple[object, ...]] = {}
    for path in [root, *root.rglob("*")]:
        s = path.lstat()
        content = hashlib.sha256(path.read_bytes()).digest() if path.is_file() else b""
        found[str(path)] = (s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns, content)
    return found


# --- pages


def test_empty_history(state: Path) -> None:
    with serve() as url:
        for page in PAGES:
            response = browser.get(url + page, timeout=10)
            assert response.status_code == (404 if page == "/runs/1" else 200)
        assert "Nothing is recorded yet" in browser.get(url, timeout=10).text
    assert not (state / "history.sqlite").exists()


def test_history_that_is_just_being_created(state: Path) -> None:
    """The first backup creates the file a moment before its tables."""
    state.mkdir(exist_ok=True)
    (state / "history.sqlite").touch()
    with serve() as url:
        assert "Nothing is recorded yet" in browser.get(url, timeout=10).text
        assert browser.get(f"{url}/history", timeout=10).status_code == 200


def test_pages_after_a_backup(setup: Setup, tenant: FakeTenant) -> None:
    tenant.failures[r"messages/m1/\$value"] = graph_error(403, "ErrorAccessDenied")
    assert main(["backup"]) == 1
    with serve() as url:
        texts = {page: browser.get(url + page, timeout=10).text for page in PAGES}
    assert "ana@example.com" in texts["/"] and "Finished with problems" in texts["/"]
    assert "biro@example.com: 1 × HTTP 403 ErrorAccessDenied" in texts["/runs/1"]
    assert "Mail.Read" in texts["/system"] and "granted" in texts["/system"]
    assert texts["/history?days=7"].count("<svg") == 6
    for text in texts.values():
        assert not re.search(r"""(src|href|action)=["'](?!/)""", text)  # only our own server
        assert not re.search(r"https?://|style=|onclick=", text)


def chart_values(page: str, title: str) -> list[int]:
    """Read the values of a chart from its tooltips, as a visitor sees them."""
    chart = re.search(rf"<h2>{title} .*?</section>", page, re.DOTALL)
    assert chart
    found = re.findall(r"<title>[-\d: ]+: ([\d,]+)</title>", chart[0])
    return [int(value.replace(",", "")) for value in found]


def summary_values(output: str) -> dict[str, int]:
    """Read the total of the table that opv backup prints."""
    line = next(line for line in output.splitlines() if line.startswith("Total "))
    names = ("items", "bytes", "added", "changed", "deleted", "errors")
    return dict(zip(names, (int(n.replace(",", "")) for n in line.split()[1:]), strict=True))


def add_events_and_contacts(tenant: FakeTenant) -> None:
    box = tenant.mailboxes["u0"]
    box.calendars = {
        "k1": {"id": "k1", "name": "Kalendar", "owner": {"address": "ana@example.com"}}
    }
    box.events = {"k1": {f"e{n}": event(f"e{n}", f"Sastanak {n}") for n in range(5)}}
    box.contacts = {"": {f"c{n}": contact(f"c{n}", f"Osoba {n}") for n in range(3)}}


@pytest.mark.parametrize("lost", [False, True], ids=["recorded", "imported"])
def test_charts_have_the_numbers_of_the_summary(
    setup: Setup,
    state: Path,
    tenant: FakeTenant,
    capsys: pytest.CaptureFixture[str],
    lost: bool,
) -> None:
    """An event or contact is one item everywhere, although two files are stored for it."""
    add_events_and_contacts(tenant)
    box = tenant.mailboxes["u0"]
    summaries = []
    for step in range(3):
        if step == 1:
            box.events["k1"]["e0"] = event("e0", "Novi naslov", version=2)
            del box.events["k1"]["e1"], box.contacts[""]["c0"]
        assert main(["backup"]) == 0
        summaries.append(summary_values(capsys.readouterr().out))
    assert [s["items"] for s in summaries] == [10, 8, 8]
    assert [(s["added"], s["changed"], s["deleted"]) for s in summaries] == [
        *((10, 0, 0), (0, 1, 2), (0, 0, 0))
    ]
    if lost:  # the runs come from the index then
        (state / "history.sqlite").unlink()
        assert main(["backup"]) == 0
        summaries.append(summary_values(capsys.readouterr().out))

    attempts = list(reversed(History(state).attempts()))
    for attempt, summary in zip(attempts, summaries, strict=True):
        shown = {name: getattr(attempt, name) for name in summary if name != "bytes"}
        assert shown | {"bytes": attempt.size} == summary
    with serve() as url:
        page = browser.get(f"{url}/history?days=30", timeout=10).text
    assert chart_values(page, "Items")[-1] == summaries[-1]["items"]
    assert sum(chart_values(page, "Added")) == sum(s["added"] for s in summaries)
    assert sum(chart_values(page, "Changed")) == sum(s["changed"] for s in summaries)
    assert sum(chart_values(page, "Deleted")) == sum(s["deleted"] for s in summaries)
    assert f": {size_text(summaries[-1]['bytes'])}</title>" in page


def test_failed_attempts_are_shown_until_a_backup_works(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = setup.data.with_name("gone")
    setup.data.rename(gone)
    assert main(["backup"]) == 2
    with serve() as url:
        text = browser.get(url, timeout=10).text
        assert (
            "Failed since the last finished backup" in text
            and "disk of the archive is missing" in text
        )
        gone.rename(setup.data)
        assert main(["backup"]) == 0
        assert "Failed since" not in browser.get(url, timeout=10).text


def test_overdue(state: Path) -> None:
    then = [datetime.now(UTC) - timedelta(hours=25)]
    recorder = Recorder(state, clock=lambda: then[0])
    recorder.begin("scheduled")
    recorder.finish(0, "ok")
    with serve() as url:
        assert "No backup without problems since" not in browser.get(url, timeout=10).text
        (state / "history.sqlite").unlink()
        then[0] -= timedelta(hours=2)
        recorder = Recorder(state, clock=lambda: then[0])
        recorder.begin("scheduled")
        recorder.finish(0, "ok")
        assert "No backup without problems since" in browser.get(url, timeout=10).text


def test_names_are_escaped(state: Path) -> None:
    name, part = "<script>alert(1)</script>", PartKey("site", "s")
    recorder = Recorder(state)
    recorder.begin(name)
    recorder.coverage(mailboxes="off", sites="complete")
    recorder.run_started("r", {part: name})
    recorder.results(RunSummary("r", 1, 0, 0, 0, 0), {part: (name, ScopeSummary(1), 0)})
    recorder.message("error", name)
    recorder.finish(1, "problem", name)
    with serve() as url:
        for page in PAGES:
            assert "<script>alert" not in browser.get(url + page, timeout=10).text
        assert "&lt;script&gt;alert" in browser.get(f"{url}/runs/1", timeout=10).text


def test_damaged_history(state: Path) -> None:
    """The last copy stays, and the page says so. A damaged copy is simply made again."""
    recorder = Recorder(state)
    recorder.begin("scheduled")
    recorder.finish(0, "ok")
    recorder.close()
    with serve() as url:
        assert "/runs/1" in browser.get(url, timeout=10).text
        (copy,) = (state / "workers").glob("*/history.sqlite")
        copy.write_bytes(b"not a database" * 1000)
        page = browser.get(url, timeout=10)
        assert page.status_code == 200 and "/runs/1" in page.text
        (state / "history.sqlite").write_bytes(b"not a database" * 1000)
        page = browser.get(url, timeout=10)
        assert page.status_code == 200 and "/runs/1" in page.text
        assert "cannot be read on the worker" in page.text


def test_nothing_private_is_shown_or_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: Path
) -> None:
    """Every name and subject contains a marker; some of the items fail."""
    with FakeSharePoint() as sharepoint, two_mailboxes() as tenant:
        drive = sharepoint.site("/sites/Prodaja").drive("d1", "Geheim-library")
        folder = drive.folder("f", "Geheim-folder")
        drive.file("a", "Geheim.docx", b"announced", folder, sent=b"received")
        drive.file("b", "Geheim2.docx", b"1234", folder)
        box = tenant.mailboxes["u0"]
        box.add_folder("g", "Geheim")
        for n in range(4):
            box.add(f"x{n}", "g", f"Geheim {n}", mime=b"From: geheim@example.com\r\n\r\nx")
        tenant.failures[r"messages/x1/\$value"] = graph_error(403, "ErrorAccessDenied")
        tenant.failures[r"messages/x2/\$value"] = graph_error(400, "Geheim: is the subject")
        join(tenant, sharepoint)
        with command_setup(tmp_path, tenant, monkeypatch) as setup:
            monkeypatch.setenv("OPV_FEATURES", "")
            monkeypatch.setenv("OPV_SITES", "all")
            setup.create()
            assert main(["backup"]) == 1
            tenant.failures.clear()
            monkeypatch.setenv("OPV_FREE_MIN", "9999T")
            assert main(["backup"]) == 2
            with serve() as url:
                shown = "".join(browser.get(url + p, timeout=10).text for p in (*PAGES, "/runs/2"))
    assert "/sites/Prodaja" in shown and "HTTP 400 error" in shown
    recorded = b"".join(path.read_bytes() for path in state.rglob("*") if path.is_file())
    for private in ("Geheim", "geheim", "Tajn", "sender@example.com", "Sender"):
        assert private not in shown
        assert private.encode() not in recorded


def test_special_columns_of_a_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """They have the same names and numbers as in the printed summary."""
    with FakeSharePoint() as sharepoint, two_mailboxes() as tenant:
        drive = sharepoint.site("/sites/Prodaja").drive("d1")
        drive.put(FakeItem("nb", "Zapisi", drive.root, facets={"package": {"type": "oneNote"}}))
        for name in ("a.one", "b.one", "c.onetoc2"):
            drive.file(name, name, b"part", "nb", hash=None)
        for name in ("d.docx", "e.docx"):
            drive.file(name, name, b"announced", sent=b"received!")
        join(tenant, sharepoint)
        with command_setup(tmp_path, tenant, monkeypatch) as setup:
            monkeypatch.setenv("OPV_FEATURES", "")
            monkeypatch.setenv("OPV_SITES", "all")
            setup.create()
            assert main(["backup"]) == 0
            with serve() as url:
                page = browser.get(f"{url}/runs/1", timeout=10).text
    printed = capsys.readouterr().out
    header = next(line for line in printed.splitlines() if line.startswith("Site "))
    assert re.search(r"not verified +OneNote parts +no content +errors$", header)
    assert lines(printed)["/sites/Prodaja"][5:] == ["2", "3", "1", "0"]
    sites = page.partition("<h2>Sites</h2>")[2]
    names = re.findall(r"<th[^>]*>([^<]*)</th>", sites)
    assert names[-4:] == ["Not verified", "OneNote parts", "No content", "Errors"]
    row = re.search(r"<td>/sites/Prodaja</td>.*", sites)
    assert row and re.findall(r"<td[^>]*>([^<]*)</td>", row[0])[-4:] == ["2", "3", "1", "0"]


# --- the archive is only read


@pytest.mark.parametrize("disk", ["present", "missing"])
def test_never_writes_to_the_archive(setup: Setup, launcher: Launcher, disk: str) -> None:
    assert main(["backup"]) == 0
    if disk == "missing":
        setup.data.rename(setup.data.with_name("data-gone"))
    root = setup.data.parent
    launcher.command = [sys.executable, "-c", "pass"]  # what a real backup writes is its business
    before = snapshot(root)
    with serve(launcher) as url:
        for page in PAGES:
            assert browser.get(url + page, timeout=10).status_code == 200
        press(url, "start")
        press(url, "stop")
    assert snapshot(root) == before


# --- run and stop


def test_run_now(setup: Setup, launcher: Launcher, state: Path) -> None:
    with serve(launcher) as url:
        assert "The backup was started" in press(url, "start")
        wait_for(lambda: not launcher.is_active())
        assert "ana@example.com" in browser.get(url, timeout=10).text
    attempt = History(state).attempts()[0]
    assert (attempt.trigger, attempt.outcome) == ("admin", "ok")
    log = next((state / "logs").iterdir())
    assert log.stat().st_mode & 0o777 == 0o600
    assert "biro@example.com" in log.read_text()


def test_stop_and_continue(
    setup: Setup, launcher: Launcher, tenant: FakeTenant, state: Path
) -> None:
    downloading, go_on = threading.Event(), threading.Event()

    def slowly() -> Iterator[bytes]:
        yield b"x" * 100_000
        downloading.set()
        go_on.wait(20)
        yield b"x" * 900_000

    tenant.failures[r"messages/m1/\$value"] = Reply(chunks=slowly, length=1_000_000)
    with serve(launcher) as url:
        press(url, "start")
        assert downloading.wait(20)
        page = browser.get(f"{url}/progress", timeout=10)
        assert page.headers["X-Active"] == "1" and "running" in page.text
        assert "biro@example.com" in page.text
        assert "Nothing was started" in press(url, "start")
        running = History(state).running()
        assert running and running.pid and os.getsid(running.pid) == running.pid  # own session
        # Another page, after a restart, knows the backup only from the history and the lock.
        other = Launcher(os.environ, state, History(state))
        assert other.is_active() and other.other_writer() and other.start() == launch.ACTIVE

        assert "asked to stop" in press(url, "stop")
        go_on.set()
        wait_for(lambda: not launcher.is_active())
        assert "Stopped" in browser.get(url, timeout=10).text
        assert not list(setup.data.glob("runs/*/run.json"))
        assert "No backup is running" in press(url, "stop")

        tenant.failures.clear()
        press(url, "start")
        wait_for(lambda: not launcher.is_active())
    assert [a.outcome for a in History(state).attempts()] == ["ok", "stopped"]


def test_backup_outlives_the_page(
    setup: Setup, launcher: Launcher, tenant: FakeTenant, state: Path
) -> None:
    tenant.delay = 0.05
    with serve(launcher) as url:
        press(url, "start")
    wait_for(lambda: not launcher.is_active())
    assert History(state).attempts()[0].outcome == "ok"


def test_other_commands_block_the_button(setup: Setup, launcher: Launcher, state: Path) -> None:
    lock = WriterLock(setup.data / ".system" / "lock")
    lock.acquire()
    try:
        with serve(launcher) as url:
            assert "Another opv command" in browser.get(url, timeout=10).text
            assert "Nothing was started" in press(url, "start")
            assert "No backup is running" in press(url, "stop")
    finally:
        lock.release()
    assert History(state).count() == 0


def test_backup_that_cannot_start(launcher: Launcher) -> None:
    launcher.command = [sys.executable, "-c", "raise SystemExit('broken installation')"]
    assert launcher.start() == launch.NOT_STARTED
    launcher.command = ["/does/not/exist"]
    assert launcher.start() == launch.NOT_STARTED


def test_only_the_newest_logs_are_kept(launcher: Launcher, state: Path) -> None:
    launcher.command = [sys.executable, "-c", "pass"]
    for _ in range(12):
        launcher.start()
    assert len(list((state / "logs").iterdir())) == 10


def test_real_command(setup: Setup, state: Path) -> None:
    """Without a replaced command: the real opv starts and records why it cannot run."""
    os.environ["OPV_ARCHIVE_ID"] = ""
    launcher = Launcher(os.environ, state, History(state))
    assert launcher.start() == launch.STARTED
    wait_for(lambda: not launcher.is_active())
    assert History(state).attempts()[0].outcome == "failed"


# --- protection


class NoLauncher(Launcher):
    """Counts what would have been started or stopped."""

    pressed = 0

    def start(self) -> str:
        self.pressed += 1
        return launch.STARTED

    stop = start


@pytest.fixture
def page(state: Path) -> Iterator[tuple[str, NoLauncher]]:
    launcher = NoLauncher(os.environ, state, History(state))
    with serve(launcher) as url:
        yield url, launcher


@pytest.mark.parametrize("button", ["start", "stop"])
def test_foreign_requests(page: tuple[str, NoLauncher], button: str) -> None:
    url, launcher = page
    good = token(url)
    port = url.rpartition(":")[2]
    for sent, origin in (
        ("", url),
        ("wrong", url),
        ("ž", url),
        (good, None),
        (good, "null"),
        (good, "https://evil.example"),
        (good, f"http://localhost:{port}"),  # not the name that was asked for
        (good, f"http://127.0.0.1:{int(port) + 1}"),
    ):
        headers = {"Origin": origin} if origin else {}
        response = browser.post(
            f"{url}/{button}", data={"token": sent}, headers=headers, timeout=10
        )
        assert response.status_code == 403, (sent, origin)
    response = browser.post(
        f"{url}/{button}",
        data={"token": good, "more": "x" * 20_000},
        headers={"Origin": url},
        timeout=10,
    )
    assert response.status_code == 403
    assert browser.get(f"{url}/{button}", timeout=10).status_code == 405
    assert launcher.pressed == 0
    assert press(url, button)
    assert launcher.pressed == 1


def token_for(url: str, host: str) -> str:
    page = browser.get(url, headers={"Host": host}, timeout=10).text
    return page.partition('name="token" value="')[2].partition('"')[0]


def test_host_names(page: tuple[str, NoLauncher]) -> None:
    url, launcher = page
    for host in ("evil.example", "127.0.0.1.evil.example:80", "x@localhost", "", "localhost:x"):
        response = browser.get(url, headers={"Host": host}, timeout=10)
        assert response.status_code == 400, host
        assert "token" not in response.text
    for host in ("localhost:12345", "127.0.0.1", "[::1]:8080"):  # port forwarding
        assert log_in(url, Host=host, Origin=f"http://{host}").status_code == 303
        assert browser.get(url, headers={"Host": host}, timeout=10).status_code == 200
        response = browser.post(
            f"{url}/start",
            data={"token": token_for(url, host)},
            headers={"Host": host, "Origin": f"http://{host}"},
            allow_redirects=False,
            timeout=10,
        )
        assert response.status_code == 303
    assert launcher.pressed == 3


def test_headers(page: tuple[str, NoLauncher]) -> None:
    for path in ("/", "/static/app.js", "/static/style.css", "/missing"):
        headers = browser.get(page[0] + path, timeout=10).headers
        assert "default-src 'none'" in headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert headers["Cache-Control"] == "no-store"


# --- the command


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("OPV_WEB_HOST", "0.0.0.0", "only with HTTPS"),
        ("OPV_WEB_HOST", "0.0.0.0", "OPV_WEB_ALLOW"),
        ("OPV_WEB_HOST", "192.0.2.1", "only with HTTPS"),
        ("OPV_WEB_HOST", "::", "only with HTTPS"),
        ("OPV_WEB_HOST", "example.com", "must be an address"),
        ("OPV_WEB_PORT", "0", "OPV_WEB_PORT"),
        ("OPV_WEB_PORT", "x", "OPV_WEB_PORT"),
        ("OPV_STATUS_MAX_AGE_HOURS", "0", "OPV_STATUS_MAX_AGE_HOURS"),
    ],
)
def test_wrong_settings(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    value: str,
    message: str,
) -> None:
    monkeypatch.setenv(name, value)
    assert main(["web"]) == 2
    assert message in capsys.readouterr().err


def test_port_in_use(capsys: pytest.CaptureFixture[str]) -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        assert main(["web", "--port", str(listener.getsockname()[1])]) == 2
    assert "cannot listen" in capsys.readouterr().err


def test_without_the_extra(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("uvicorn", "starlette", "jinja2"):
        monkeypatch.setitem(sys.modules, name, None)
    for name in [name for name in sys.modules if name.startswith("onpremvault.web")]:
        monkeypatch.delitem(sys.modules, name)
    assert main(["web"]) == 2
    assert "pip install" in capsys.readouterr().err
    assert main(["backup"]) == 0


# --- charts

NOW = datetime(2026, 12, 25, 12, 30, tzinfo=UTC)


def check_chart(chart: str) -> ElementTree.Element:
    """Check that it is well-formed and that nothing is drawn outside of it."""
    root = ElementTree.fromstring(f"<div>{chart}</div>").find("svg")
    assert root is not None
    _, _, width, height = map(float, root.attrib["viewBox"].split())
    for path in root.iter("path"):
        for x, y in re.findall(r"[ML]([-\d.]+) ([-\d.]+)", path.attrib["d"]):
            assert 0 <= float(x) <= width and 0 <= float(y) <= height
        for x in re.findall(r"H([-\d.]+)", path.attrib["d"]):
            assert 0 <= float(x) <= width
        for y in re.findall(r"V([-\d.]+)", path.attrib["d"]):
            assert 0 <= float(y) <= height
    for text in root.iter("text"):
        assert 0 <= float(text.attrib["x"]) <= width and 0 <= float(text.attrib["y"]) <= height
    return root


@pytest.mark.parametrize("days", [7, 30, 365])
@pytest.mark.parametrize("value", [0, 1, 3, 999, 10**15])
def test_chart_with_one_value(days: int, value: int) -> None:
    data = slots([(NOW, value)], days, NOW, add=True)
    assert len(data) == (168 if days == 7 else days)
    for chart in (
        bar_chart("a", data),
        level_chart("a", [(NOW, value)], days, NOW),
        level_chart("a", [(NOW, value)], days, NOW, in_bytes=True),
    ):
        root = check_chart(chart)
        assert len(list(root.iter("title"))) == 1
    assert len(list(root.iter("circle"))) == 1


def test_chart_without_values() -> None:
    assert "No data in this period" in level_chart("a", [], 30, NOW)
    old = level_chart("a", [(NOW - timedelta(days=40), 5)], 30, NOW)
    assert "No new data in this period. Last known value: 5." in old


def line_of(chart: str) -> str:
    return next(p for p in check_chart(chart).iter("path") if p.attrib["class"] == "line").attrib[
        "d"
    ]


@pytest.mark.parametrize("days", [7, 30, 365])
def test_levels_are_steps(days: int) -> None:
    """Between two values the last one stays; nothing suggests a slow change."""
    values = [(NOW - timedelta(days=6), 100), (NOW - timedelta(days=5), 300), (NOW, 200)]
    chart = level_chart("a", values, days, NOW)
    assert re.fullmatch(r"M[\d.]+ [\d.]+(H[\d.]+V[\d.]+){2}", line_of(chart))
    titles = [title.text or "" for title in check_chart(chart).iter("title")]
    assert titles[-1].endswith(": 200")
    assert titles[-2].endswith(": no new value, last known 300")
    assert len(list(check_chart(chart).iter("circle"))) >= 1


def test_start_of_the_data_is_shown() -> None:
    values = [(NOW - timedelta(days=6), None), (NOW - timedelta(days=2), 5), (NOW, 7)]
    assert "No data before 2026-12-23." in level_chart("a", values, 30, NOW)
    # Known from before this period: the line begins at the edge and nothing is missing.
    chart = level_chart("a", [(NOW - timedelta(days=40), 9), *values], 30, NOW)
    assert "No data before" not in chart
    assert line_of(chart).startswith("M62.0 ")


def test_values_in_one_day() -> None:
    values = [(NOW - timedelta(hours=1), 5), (NOW, 7)]
    assert slots(values, 30, NOW, add=True)[-1] == Slot(
        datetime(2026, 12, 25, tzinfo=UTC), "2026-12-25", 12
    )
    assert slots(values, 30, NOW, add=False)[-1].value == 7
    assert [slot.value for slot in slots(values, 7, NOW, add=True)[-2:]] == [5, 7]


def test_size_text() -> None:
    sizes = (None, 0, 1023, 1536, 5 * 1024**4)
    assert [size_text(size) for size in sizes] == ["–", "0 B", "1,023 B", "1.5 KB", "5.0 TB"]
