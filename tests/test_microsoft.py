"""Settings of a tenant in the browser, the script for Entra ID, and a worker without an app yet."""

import base64
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import archive_tools
import pytest
import requests
from backup_tools import Setup, command_setup, two_mailboxes
from certs import write_certificate
from fake_mailbox import FakeTenant
from test_notify import World
from test_notify import world as world  # noqa: PLC0414 - a fixture
from web_tools import browser, serve_page, token
from worker_tools import other_env, pair, paired_worker, running_worker

from onpremvault.admin.pairing import WorkerStore
from onpremvault.cli import main
from onpremvault.entra import make_script
from onpremvault.entra.links import Links
from onpremvault.graph.auth import AuthError
from onpremvault.history import History
from onpremvault.web import microsoft
from onpremvault.web.microsoft import install_command

TENANT = "11111111-1111-1111-1111-111111111111"
CLIENT = "22222222-2222-2222-2222-222222222222"
POWERSHELL = Path(__file__).parent / "powershell" / "entra-setup.tests.ps1"


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    with two_mailboxes() as tenant:
        yield tenant


@pytest.fixture
def setup(tmp_path: Path, tenant: FakeTenant, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
    with command_setup(tmp_path, tenant, monkeypatch) as setup:
        monkeypatch.setattr(archive_tools, "TENANT", TENANT)
        monkeypatch.setenv("OPV_TENANT_ID", TENANT)
        write_certificate(tmp_path, datetime.now(UTC) + timedelta(days=365))
        setup.create()
        yield setup


@pytest.fixture
def page(setup: Setup) -> Iterator[str]:
    with paired_worker(sign_in=accept), serve_page() as url:
        yield url


def accept(env: Mapping[str, str]) -> None:
    if env["OPV_CLIENT_ID"] != CLIENT:
        raise AuthError("AADSTS700016: no such app")


def post(url: str, path: str, **form: str) -> requests.Response:
    data = {"token": token(f"{url}/settings")} | form
    return browser.post(f"{url}{path}", data=data, headers={"Origin": url}, timeout=20)


def form_of(url: str, worker: str = "") -> dict[str, str]:
    """Return what a browser would send if nothing is changed."""
    text = browser.get(f"{url}/microsoft", params={"worker": worker}, timeout=20).text
    text = text[text.index('action="/microsoft"') :]
    text = text[: text.index("</form>")]
    found = dict(re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', text))
    found |= dict(re.findall(r'type="checkbox" name="(\w+)" value="(yes)" checked', text))
    found |= dict(re.findall(r'<input name="(\w+)" value="([^"]*)"', text))
    return found | dict(re.findall(r'<textarea name="(\w+)"[^>]*>([^<]*)</textarea>', text))


def settings_file() -> dict[str, Any]:
    path = Path(os.environ["OPV_CONFIG_DIR"]) / "worker.json"
    return json.loads(path.read_text())["settings"] if path.exists() else {}


# --- a worker without an app


def test_waiting_worker_is_silent(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPV_CLIENT_ID", "")
    history = History(Path(os.environ["OPV_STATE_DIR"]))
    assert main(["backup", "--trigger", "scheduled"]) == 0
    assert main(["check", "--connection"]) == 0
    assert "waiting for Microsoft 365" in capsys.readouterr().out
    assert main(["backup"]) == 2  # somebody asked for it
    assert history.count() == 0 and history.sign_in() is None
    monkeypatch.delenv("OPV_CLIENT_ID")  # a lost setting is an error
    assert main(["backup", "--trigger", "scheduled"]) == 2
    assert history.count() == 1


def test_no_mail_while_waiting(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPV_CLIENT_ID", "")
    with paired_worker():
        assert world.notify() == world.notify(days=9) == []
        path = Path(os.environ["OPV_CONFIG_DIR"]) / "worker.json"
        changed = (world.past.now + timedelta(hours=1)).astimezone(UTC).isoformat()
        path.write_text(json.dumps({"changed": changed, "settings": {"client_id": CLIENT}}))
        assert world.notify(hours=26) == []  # the time begins with the client ID
        assert "no successful backup" in world.one(hours=2)


def test_empty_client_id_later_is_not_silent(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.past.attempt({"ana@example.com": 0})
    monkeypatch.setenv("OPV_CLIENT_ID", "")
    with paired_worker():
        assert world.notify() == []
        assert "backup" in world.one(hours=30)


def test_waiting_on_the_page(page: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPV_CLIENT_ID", "")
    text = browser.get(page, timeout=20).text
    assert "Waiting for Microsoft 365" in text and "<button disabled>Run now" in text
    assert "enter the client ID" in post(page, "/start").text
    assert "There is no client ID yet" in browser.get(f"{page}/microsoft", timeout=20).text


# --- settings


def test_enter_the_client_id(page: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPV_CLIENT_ID", "")
    form = form_of(page)
    answer = post(page, "/microsoft", **form | {"client_id": CLIENT.replace("2", "3")})
    assert answer.status_code == 400 and "does not work" in answer.text
    assert CLIENT.replace("2", "3") in answer.text  # what was typed is still there
    assert settings_file() == {}
    answer = post(page, "/microsoft", **form | {"client_id": f" {CLIENT} "})
    assert answer.status_code == 200 and "signing in with it works" in answer.text
    assert settings_file() == {"client_id": CLIENT}


def test_unchanged_form_changes_nothing(page: str) -> None:
    assert post(page, "/microsoft", **form_of(page)).status_code == 200
    assert settings_file() == {}


def test_change_what_is_backed_up(page: str) -> None:
    form = form_of(page)
    assert form["mailboxes_all"] == "yes"
    del form["mailboxes_all"]
    form |= {"mailboxes": "a@example.com, b@example.com\r\nc@example.com", "mail": "yes"}
    form |= {"mailboxes_excluded": "b@example.com"}
    assert "Saved." in post(page, "/microsoft", **form).text
    saved = settings_file()
    assert saved["mailboxes"] == ["a@example.com", "b@example.com", "c@example.com"]
    assert saved["mailboxes_excluded"] == ["b@example.com"]
    again = form_of(page)
    assert "mailboxes_all" not in again and again["mailboxes"].split() == saved["mailboxes"]
    answer = post(page, "/microsoft", **form)  # from an old window
    assert answer.status_code == 400 and "changed in the meantime" in answer.text


def test_nothing_left_to_back_up(page: str) -> None:
    form = {n: v for n, v in form_of(page).items() if n not in microsoft.CHOICES}
    answer = post(page, "/microsoft", **form)
    assert answer.status_code == 400 and settings_file() == {}


@pytest.mark.parametrize(
    ("feature", "name", "text"),
    [("mail", "mailboxes", "Choose mailboxes: all"), ("sharepoint", "sites", "Choose sites: all")],
)
def test_empty_list_is_marked(page: str, feature: str, name: str, text: str) -> None:
    form = form_of(page) | {feature: "yes", name: ""}
    form.pop(f"{name}_all")
    answer = post(page, "/microsoft", **form)
    assert answer.status_code == 400 and "OPV_" not in answer.text
    field = answer.text[answer.text.index(f'<textarea name="{name}"') :]
    assert text in field[: field.index("</label>")]
    assert settings_file() == {}


def test_locked(page: str, monkeypatch: pytest.MonkeyPatch) -> None:
    form = form_of(page)
    monkeypatch.setenv("OPV_WORKER_SETTINGS_LOCKED", "1")
    text = browser.get(f"{page}/microsoft", timeout=20).text
    assert "locked" in text and "<button disabled>Save" in text
    assert post(page, "/microsoft", **form).status_code == 400


@contextmanager
def worker_process(tmp_path: Path) -> Iterator[None]:
    """Run ``opv worker`` as a service does: with the environment from when it was started."""
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    env = dict(os.environ) | {"OPV_WORKER_PORT": str(port), "OPV_WORKER_HOST": "127.0.0.1"}
    opv = [sys.executable, "-m", "onpremvault"]
    log = tmp_path / "worker.log"
    with log.open("wb") as output:
        process = subprocess.Popen([*opv, "worker"], env=env, stdout=output, stderr=output)
    try:
        made = subprocess.run([*opv, "worker-token"], env=env, capture_output=True, check=True)
        subprocess.run([*opv, "pair"], env=env, input=made.stdout, capture_output=True, check=True)
        yield
    finally:
        process.terminate()
        process.wait(20)


def test_lock_applies_to_a_worker_that_runs_already(
    setup: Setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "opv.env"
    env_file.write_text('OPV_FEATURES="mail"\n')
    monkeypatch.setenv("OPV_ENV_FILE", str(env_file))
    changes = setup.data / ".system/settings-changes.jsonl"
    with worker_process(tmp_path), serve_page() as url:
        form = form_of(url)
        del form["calendar"]
        assert "Saved." in post(url, "/microsoft", **form).text  # the form itself works
        saved, recorded = settings_file(), changes.read_bytes()
        assert "calendar" not in saved["features"]

        form = form_of(url) | {"calendar": "yes"}  # a window that was open before
        with env_file.open("a") as file:
            file.write("OPV_WORKER_SETTINGS_LOCKED=1\n")
        answer = post(url, "/microsoft", **form)
        assert answer.status_code == 400
        assert "settings are locked in this worker" in answer.text
        assert "<button disabled>Save" in answer.text
        assert settings_file() == saved and changes.read_bytes() == recorded


def test_check_connection(page: str) -> None:
    first = post(page, "/microsoft/check")
    assert first.status_code == 200 and 'class="notice"' in first.text
    assert "Only one check a minute" in post(page, "/microsoft/check").text


def test_worker_that_is_off(setup: Setup) -> None:
    with paired_worker():
        pass
    with serve_page() as url:
        text = browser.get(f"{url}/microsoft", timeout=30).text
        assert "cannot be reached" in text and "Download script" not in text
        assert post(url, "/microsoft/script").status_code == 503


def test_two_tenants_are_not_mixed(setup: Setup, tmp_path: Path) -> None:
    second = "aaaaaaaa-0000-4000-8000-000000000002"
    env = other_env(
        tmp_path / "2",
        second,
        OPV_TENANT_ID=CLIENT,
        OPV_CLIENT_ID=CLIENT,
        OPV_CERT_FILE=os.environ["OPV_CERT_FILE"],
        OPV_SECRETS_DIR=str(tmp_path / "2/secrets"),
        OPV_FEATURES="sharepoint",
        OPV_SITES="all",
    )
    with paired_worker(), running_worker(env, name="other") as other, serve_page() as url:
        pair(other)
        script = post(url, "/microsoft/script", worker=second).content
        assert CLIENT.encode() in script and TENANT.encode() not in script
        assert b'$Permissions = @("Sites.Read.All")' in script
        text = browser.get(f"{url}/microsoft?worker={second}", timeout=20).text
        assert text.count(f'name="worker" value="{second}"') == 4

        # Which tenant it is stands in the heading and on the button, also after the Mail tab.
        assert "<h1>Microsoft 365: other</h1>" in text and ">Save for other</button>" in text
        assert f'href="/settings?worker={second}"' in text
        mail = browser.get(f"{url}/settings?worker={second}", timeout=20).text
        assert f'href="/microsoft?worker={second}"' in mail
        form = form_of(url, second)
        assert "other: Saved." in post(url, "/microsoft", **form).text

        # A page that was open when its tenant was removed changes no other tenant.
        WorkerStore.from_env(os.environ).remove(second)
        first = form_of(url)
        form |= {"revision": first["revision"], "mail": "yes", "mailboxes_all": "yes"}
        del form["sharepoint"]
        answer = post(url, "/microsoft", **form)
        assert answer.status_code == 409 and "not connected any more" in answer.text
        assert settings_file() == {} and form_of(url) == first


# --- the script


def test_script_has_only_public_values(setup: Setup) -> None:
    pem = Path(os.environ["OPV_CERT_FILE"]).read_text()
    script = make_script(TENANT, pem, ["sharepoint", "mail"])
    text = script.content.decode("ascii")  # Windows PowerShell 5.1 would misread anything else
    encoded = "".join(pem.split("\n")[1:-2])
    assert f'$TenantId = "{TENANT}"' in text and f'$Certificate = "{encoded}"' in text
    assert '$Permissions = @("Mail.Read", "Sites.Read.All")' in text
    assert script.sha256 == hashlib.sha256(script.content).hexdigest()
    assert make_script(TENANT, pem, ["mail", "sharepoint"]) == script
    for tenant in ("", 'x"; Remove-Item C:\\', TENANT + "\n"):
        with pytest.raises(ValueError):
            make_script(tenant, pem, ["mail"])
    for certificate in ("", "x", Path(os.environ["OPV_KEY_FILE"]).read_text()):
        with pytest.raises(ValueError):
            make_script(TENANT, certificate, ["mail"])
    with pytest.raises(ValueError):
        make_script(TENANT, pem, ["unknown"])


def test_download(page: str) -> None:
    text = browser.get(f"{page}/microsoft", timeout=20).text
    answer = post(page, "/microsoft/script")
    assert "opv-entra-setup.ps1" in answer.headers["Content-Disposition"]
    assert hashlib.sha256(answer.content).hexdigest().upper() in text
    assert b"PRIVATE KEY-----" not in answer.content
    assert "-ExecutionPolicy Bypass -File" in text


def link(capsys: pytest.CaptureFixture[str]) -> str:
    capsys.readouterr()
    assert main(["script-link"]) == 0
    return capsys.readouterr().out.strip()


def test_link_works_once(page: str, capsys: pytest.CaptureFixture[str]) -> None:
    path = link(capsys)
    secret = path.rpartition("/")[2]
    stored = Path(os.environ["OPV_STATE_DIR"], "script-links.json")
    assert secret not in stored.read_text() and stored.stat().st_mode & 0o777 == 0o600
    visitor = requests.Session()  # has not logged in
    for _ in range(3):  # a preview does not use it up
        shown = visitor.get(page + path, timeout=20)
        assert shown.status_code == 200 and TENANT not in shown.text
    assert visitor.post(page + path, timeout=20).status_code == 403  # from another page
    answer = visitor.post(page + path, headers={"Origin": page}, timeout=20)
    assert answer.content == post(page, "/microsoft/script").content
    assert visitor.get(page + path, timeout=20).status_code == 404
    assert visitor.post(page + path, headers={"Origin": page}, timeout=20).status_code == 404
    assert visitor.get(f"{page}/script/x", timeout=20).status_code == 404
    assert "/login" in visitor.get(f"{page}/microsoft", timeout=20).url


def test_link_expires(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    links = Links(tmp_path, lambda: now)
    first, second = links.create("a"), links.create("b")
    now += timedelta(minutes=59)
    assert links.find(first) == "a" and links.use(first) and not links.use(first)
    now += timedelta(minutes=1)
    assert links.find(second) is None and not links.use(second)
    (tmp_path / "script-links.json").write_text("damaged")
    assert links.find(second) is None and links.find(links.create("c")) == "c"


def test_link_stays_valid_if_the_worker_is_off(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    with paired_worker():
        pass
    with serve_page(logged_in=False) as url:
        path = link(capsys)
        answer = requests.post(url + path, headers={"Origin": url}, timeout=30)
        assert answer.status_code == 503
        assert Links(Path(os.environ["OPV_STATE_DIR"])).find(path.rpartition("/")[2])


def test_link_needs_a_known_worker(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["script-link"]) == 2 and "none" in capsys.readouterr().err


@pytest.mark.skipif(not shutil.which("pwsh"), reason="needs PowerShell")
def test_script_in_powershell(setup: Setup, tmp_path: Path) -> None:
    pem = Path(os.environ["OPV_CERT_FILE"]).read_text()
    path = tmp_path / "script.ps1"
    path.write_bytes(make_script(TENANT, pem, ["mail", "sharepoint"]).content)
    for more in ([], ["-Script", str(path), "-Filled"]):
        result = subprocess.run(
            ["pwsh", "-NoProfile", "-File", str(POWERSHELL), *more],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr


# --- a new tenant


def test_command_for_a_new_tenant(page: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microsoft, "installed_version", lambda: "a" * 40)
    form = {"domain": " Example.COM ", "name": "Acme", "folder": "/mnt/backup/acme"}
    text = post(page, "/tenants/new", **form).text
    command = re.search(r"<pre>(wget[^<]+)</pre>", text)
    assert command and "&amp;&amp; bash /root/onpremvault-install.sh --new" in command[1]
    assert command[1].count("a" * 40) == 2
    assert command[1].endswith("--domain example.com --hostname opv-acme --data /mnt/backup/acme")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        *(
            ("domain", value)
            for value in ("", "x", "a b.com", "a.com;reboot", "$(id).com", "-a.com")
        ),
        *(("name", value) for value in ("a b", "a;b", "-x", "$x")),
        *(("folder", value) for value in ("mnt", "/mnt/a b", "/mnt/$(id)", "/mnt/a\nb")),
    ],
)
def test_command_never_contains_anything_strange(name: str, value: str) -> None:
    command, problems = install_command({"domain": "example.com", name: value})
    assert command == "" and len(problems) == 1


def test_page_only_shows_how_to_remove(page: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microsoft, "installed_version", lambda: "a" * 40)
    text = browser.get(f"{page}/tenants/remove", timeout=20).text
    (command,) = re.findall(r"<pre>(wget[^<]+)</pre>", text)
    assert re.search(r" --remove-worker [0-9a-f-]{36}$", command) and command.count("a" * 40) == 1
    assert "--delete-archive" not in command and "--delete-archive" in text
    assert "<form" not in text.partition("<main")[2].partition("</main")[0]
    assert post(page, "/tenants/remove").status_code == 405


def test_command_for_a_domain_with_other_letters() -> None:
    assert "--domain xn--" in install_command({"domain": "čaj.example"})[0]


def test_certificate_is_for_people_to_compare(page: str) -> None:
    pem = Path(os.environ["OPV_CERT_FILE"]).read_text()
    der = base64.b64decode("".join(pem.split("\n")[1:-2]))
    shown = browser.get(f"{page}/microsoft", timeout=20).text
    assert hashlib.sha1(der).hexdigest().upper() in shown
