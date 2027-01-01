"""The installer for Proxmox, with a made-up host: which commands it runs, and when it refuses."""

import os
import re
import shutil
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from certs import write_certificate

DEPLOY = Path(__file__).parents[1] / "deploy/proxmox"
UNITS = DEPLOY / "units"
SSHD = shutil.which("sshd", path="/usr/sbin:/usr/local/sbin:/sbin")
ID = "11111111-2222-3333-4444-555555555555"
TEMPLATE = "debian-13-standard_13.1-2_amd64.tar.zst"

# Every fake command writes its arguments to the log if it would change something.
FAKES = {
    "curl": """echo "curl $*" >>"$HOST/../asked"
case $* in
    *//login.microsoftonline.com/example.com/*)
        base=https://login.microsoftonline.com id=99999999-8888-7777-6666-555555555555
        printf '{"token_endpoint":"%s/%s/oauth2/v2.0/token"}' $base $id ;;
    *) echo '{"error":"invalid_tenant","error_description":"Not found"}'; exit "${OFFLINE:-0}" ;;
esac""",
    "id": "echo 0",
    "uname": "echo x86_64",
    "pveversion": "echo pve-manager/${PVE:-9.1.4}/abc",
    "timedatectl": "echo Europe/Zagreb",
    "ip": '[ "$3" = vmbr0 ]',
    "findmnt": 'echo "${TARGET:-/mnt/disk}"',
    "stat": 'echo "${FOLDER_OWNER:-100850:100850}"',
    "chown": 'echo "chown $*" >>"$LOG"',
    "sleep": ":",
    "pvesh": """
case $2 in
    /nodes/*) [ -z "$NO_LIST" ] || exit 1
        cat "$HOST/../backups-$6" 2>/dev/null || echo '[]' ;;
    *) [ "$4" = "$TAKEN" ] || echo "$4" ;;
esac""",
    "flock": ":",
    "vzdump": '''echo "vzdump $*" >>"$LOG"; [ -z "$VZDUMP_FAILS" ] || exit 1
echo "local:backup/vzdump-lxc-$1.tar.zst" >>"$HOST/../dumps"''',
    "pvesm": """
case $1 in
    list) echo Volid; [ ! -e "$HOST/../dumps" ] || cat "$HOST/../dumps" ;;
    path) echo "/dump/${2##*/}" ;;
    *) echo "Name Type Status"
        [ "$3" != backup ] || [ -z "$NO_BACKUPS" ] || exit 0
        echo "local dir active"
        [ "$3" = backup ] || echo "local-lvm lvmthin active" ;;
esac""",
    "pveam": f"""
case $1 in
    available) echo "system debian-12-standard_12.7-1_amd64.tar.zst"
        echo "system debian-13-standard_13.0-1_amd64.tar.zst"; echo "system {TEMPLATE}" ;;
    list) echo "NAME SIZE"; [ -z "$HAVE_TEMPLATE" ] || echo "local:vztmpl/{TEMPLATE}  120MB" ;;
    *) echo "pveam $*" >>"$LOG" ;;
esac""",
    "pct": """
dir=$HOST/$2
if [ -n "$FAIL" ] && [[ "$*" == *$FAIL* ]]; then echo "injected: $*" >&2; exit 1; fi
case $1 in
    mount) echo "mount $2" >>"$LOG" ;;
    unmount) echo "unmount $2" >>"$LOG" ;;
    destroy) echo "destroy ${*:2}" >>"$LOG"; rm -r "$dir" ;;
    list) echo "VMID Status Lock Name"; for d in "$HOST"/*/; do
        [ -d "$d" ] && echo "$(basename "$d") running x"; done; exit 0 ;;
    config) cat "$dir/config" 2>/dev/null ;;
    status) echo "status: $(cat "$dir/status")" ;;
    create) printf '%s\\n' "$*" >>"$LOG"; mkdir "$dir"; echo stopped >"$dir/status"
        shift 3; while [ $# -gt 0 ]; do echo "${1#--}: $2"; shift 2; done >"$dir/config" ;;
    start) echo "start $2" >>"$LOG"; echo running >"$dir/status" ;;
    stop) echo "stop $2" >>"$LOG"; echo stopped >"$dir/status" ;;
    pull) echo "pull $*" >>"$LOG"; echo SECRET >"$4"
        chmod "$6" "$4"; stat_of "$4" >>"$LOG" ;;
    push) echo "push $*" >>"$LOG"
        case $3 in "$OPV_TEST_RUN"/*) cat "$3" >>"$HOST/../pushed" ;; esac ;;
    exec) shift 3
        [ "$(cat "$dir/status")" = running ] || exit 1
        case "$*" in
            "cat /etc/onpremvault/role") cat "$dir/role" ;;
            "cat /etc/onpremvault/backup"*) cat "$dir/noted" ;;
            "test -e "*) [ -e "$dir/env" ] ;;
            "grep -q ^OPV_ARCHIVE_ID"*) grep -q ARCHIVE "$dir/env" 2>/dev/null ;;
            getent*) ;;
            "sed -n s/^OPV_WEB_ALLOW"*) cat "$dir/allow" ;;
            "sed -n s/^OPV_ARCHIVE_ID"*) echo "$(basename "$dir")-1" ;;
            "sed -n s/^OPV_TENANT_ID"*) cat "$dir/tenant" ;;
            "sed -n s/^OnCalendar"*) cat "$dir/time" ;;
            "hostname -I") echo "192.0.2.7 2001:db8::1" ;;
            *OPV_WEB_PORT*) echo 8443 ;;
            hostname) echo onpremvault ;;
            *fingerprint*) echo "sha1 Fingerprint=AA:BB:CC" ;;
            *pgrep*) [ -z "$STARTS" ] || [ ! -e "$dir/paused" ] || { echo busy; exit; }
                cat "$dir/pgrep" 2>/dev/null || echo free ;;
            *"systemctl stop"*) echo "pause $(basename "$dir")" >>"$LOG"; touch "$dir/paused" ;;
            *"systemctl start"*) echo "resume $(basename "$dir")" >>"$LOG" ;;
            *"unpair --help") [ -z "$OLD_ADMIN" ] ;;
            "cat /etc/onpremvault/opv.env") cat "$dir/opv.env" 2>/dev/null ;;
            "cat "*cert.pem) cat "$dir/cert" 2>/dev/null || echo "-----BEGIN CERTIFICATE-----" ;;
            "test -s "*) [ -n "$KEYS" ] ;;
            "date +%Z") echo CET ;;
            *--version) echo "opv 1.0" ;;
            "/usr/local/bin/opv workers") cat "$dir/workers"; exit 0 ;;
            *backup-before-split) echo "exec note" >>"$LOG"; echo "${*: -2:1}" >"$dir/noted" ;;
            *setup.sh*) echo "$LC_ALL" >"$dir/locale"
                echo "exec $(basename "$dir") ${*//$'\\n'/ }" >>"$LOG"
                [ -z "$SETUP_FAILS" ] || exit 1
                [ "$BUSY" != "$(basename "$dir")" ] || exit 3
                echo ARCHIVE >"$dir/env"
                while [ $# -gt 0 ]; do case $1 in
                    --role) [ -e "$dir/role" ] || [ -e "$dir/page" ] || echo "$2" >"$dir/role" ;;
                    --web-allow) echo "$2" >"$dir/allow" ;;
                    --tenant-id) echo "$2" >"$dir/tenant" ;;
                    --backup-time) echo "$2" >"$dir/time" ;;
                esac; shift; done ;;
            *"split.sh give"*) echo "exec $*" >>"$LOG"; echo off >"$dir/page" ;;
            *"split.sh undo"*) echo "exec $*" >>"$LOG"; echo on >"$dir/page" ;;
            *"split.sh take"*) echo "exec $*" >>"$LOG"
                echo "x  archive 101-1  OK" >"$dir/workers" ;;
            *"split.sh done"*) echo "exec $*" >>"$LOG"
                if [ -e "$dir/page" ]; then rm "$dir/page"; echo worker >"$dir/role"
                else echo admin >"$dir/role"; fi ;;
            *script-link*) echo "/script/LINK-$(sed 's/.* //' <<<"$*")" ;;
            *"opv pair"*) echo "exec pair" >>"$LOG"
                from=$(sed -n 's/^pull pull \\([0-9]*\\) .*/\\1/p' "$LOG" | tail -n 1)
                echo "x  archive $from-1  OK" >>"$dir/workers" ;;
            *) echo "exec ${*//$'\\n'/ }" >>"$LOG" ;;
        esac ;;
esac""",
    "stat_of": '/usr/bin/stat -c "file %a" "$1"',
}


class Host:
    """A folder with fake commands, and the containers they know."""

    def __init__(self, tmp_path: Path) -> None:
        self.bin, self.etc, self.containers = (tmp_path / n for n in ("bin", "etc", "containers"))
        for folder in (self.bin, self.etc, self.containers):
            folder.mkdir()
        for name, script in FAKES.items():
            path = self.bin / name
            path.write_text(f"#!/bin/bash\n{script}\n")
            path.chmod(0o755)
        for name in ("subuid", "subgid"):
            (self.etc / name).write_text("root:100000:65536\n")
        self.log = tmp_path / "log"
        self.data = tmp_path / "disk/onpremvault"
        self.data.parent.mkdir()
        self.env: dict[str, str] = {}

    def run(self, *arguments: str, answers: str = "", exit_code: int = 0) -> tuple[str, list[str]]:
        """Run the installer; return what it said and what it would have changed."""
        self.log.write_text("")
        done = subprocess.run(
            [DEPLOY / "install.sh", *arguments],
            input=answers,
            capture_output=True,
            text=True,
            timeout=60,
            env={
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "LOG": str(self.log),
                "HOST": str(self.containers),
                "OPV_TEST_ETC": str(self.etc),
                "OPV_TEST_RUN": str(self.etc),
                "OPV_TEST_LXC": str(self.containers.parent / "lxc"),
                **self.env,
            },
        )
        text = done.stdout + done.stderr
        assert done.returncode == exit_code, text
        return text, self.log.read_text().splitlines()

    def install(
        self, *arguments: str, answers: str | None = None, exit_code: int = 0
    ) -> tuple[str, list[str]]:
        answers = ANSWERS if answers is None else answers
        return self.run("--data", str(self.data), *arguments, answers=answers, exit_code=exit_code)

    def container(self, id: int, config: str) -> None:
        folder = self.containers / str(id)
        folder.mkdir()
        (folder / "config").write_text(config)
        (folder / "status").write_text("running")

    def archive(self) -> None:
        (self.data / ".system").mkdir(parents=True)
        (self.data / ".system/install.json").write_text(f'{{"archive_id": "{ID}"}}')
        (self.data / "store").mkdir()


ANSWERS = f"\n{ID}\n{ID}\n\n\n\n\ny\n"
GIVEN = f"\n{ID}\n{ID}\n\n\n\n"  # the answers if the networks of the page are known


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def setups(log: list[str]) -> dict[str, str]:
    """Return the options that setup.sh got, by container, in the order of the calls."""
    found = (re.fullmatch(r"exec (\d+) bash \S*/setup.sh (.*)", line) for line in log)
    return {match[1]: match[2] for match in found if match}


def files(folder: Path) -> dict[str, tuple[int, float]]:
    return {str(path): (path.lstat().st_mode, path.lstat().st_mtime) for path in folder.rglob("*")}


def test_new_installation(host: Host) -> None:
    text, log = host.install()
    assert host.data.is_dir() and stat.S_IMODE(host.data.stat().st_mode) == 0o750
    admin, worker = (line for line in log if line.startswith("create"))
    assert log[:3] == ["pveam update", f"pveam download local {TEMPLATE}", admin]
    assert log.index(f"chown 100850:100850 {host.data}") < log.index(worker)
    assert admin.startswith(f"create 100 local:vztmpl/{TEMPLATE} --unprivileged 1 ")
    assert worker.startswith(f"create 101 local:vztmpl/{TEMPLATE} --unprivileged 1 ")
    for part in ("--timezone host", "--tags onpremvault", "--features nesting=1"):
        assert part in admin and part in worker
    assert "--net0 name=eth0,bridge=vmbr0,ip=dhcp " in worker
    assert "--hostname onpremvault" in worker and "--rootfs local-lvm:16" in worker
    assert "--hostname opv-admin" in admin and "--rootfs local-lvm:8" in admin
    assert f"--mp0 {host.data},mp=/data" in worker
    assert "--mp" not in admin and str(host.data) not in admin  # no way to the archive
    assert list(setups(log).items()) == [
        ("100", "--timezone Europe/Zagreb --web-allow own --role admin"),
        (
            "101",
            "--timezone Europe/Zagreb --role worker --admin-address 192.0.2.7 --backup-time 01:30 "
            f"--tenant-id {ID} --client-id {ID} --mailboxes all --sites all",
        ),
    ]
    for part in (
        *("AABBCC", "web-password", "Send test mail", "ADD it", "https://192.0.2.7:8443/"),
        *("container 100", "container 101 (onpremvault), 192.0.2.7", "01:30 CET"),
    ):
        assert part in text


def test_token_only_passes_through_private_files(host: Host) -> None:
    text, log = host.install()
    assert "exec pair" in log and "file 600" in log
    assert (host.log.parent / "pushed").read_text() == "SECRET\n"
    assert "SECRET" not in text + "".join(log)
    assert not [path for path in host.etc.iterdir() if path.is_dir()]  # removed again


def test_all_parameters(host: Host, tmp_path: Path) -> None:
    key = tmp_path / "id.pub"
    key.write_text("ssh-ed25519 AAAA x")
    host.env = {"HAVE_TEMPLATE": "1", "KEYS": "1"}
    text, log = host.run(
        *("--data", str(host.data), "--ctid", "321", "--hostname", "backup-1", "--bridge", "vmbr0"),
        *("--storage", "local", "--disk", "32", "--memory", "4096", "--cores", "4", "--yes"),
        *("--ip", "192.0.2.10/24", "--gateway", "192.0.2.1", "--ssh-key", str(key)),
        *("--tenant-id", ID, "--client-id", ID, "--mailboxes", "a@example.com", "--sites", "none"),
        *("--ref", "v1.2", "--web-allow", "192.0.2.0/24,2001:db8::/32", "--admin-ctid", "300"),
        *("--admin-ip", "192.0.2.9/24", "--admin-gateway", "192.0.2.1", "--admin-hostname", "adm"),
        *("--backup-time", "23:15"),
    )
    assert not any("download" in line for line in log)
    admin, create = (line for line in log if line.startswith("create"))
    assert "create 300 " in admin and "ip=192.0.2.9/24,gw=192.0.2.1 " in admin
    assert "--hostname adm " in admin and "--rootfs local:8" in admin
    assert "create 321 " in create and "--rootfs local:32" in create
    assert "ip=192.0.2.10/24,gw=192.0.2.1 " in create and "--hostname backup-1" in create
    assert "--memory 4096" in create and "--cores 4" in create
    assert any(line.startswith("push") and "tunnel.pub" in line for line in log)
    assert "ssh -N -L 8443:127.0.0.1:8443 tunnel@192.0.2.7" in text
    assert setups(log)["321"].endswith("--mailboxes a@example.com --sites none")
    assert "--backup-time 23:15 " in setups(log)["321"]
    assert "--web-allow 192.0.2.0/24,2001:db8::/32" in setups(log)["300"]
    assert "WARNING" not in text


def test_exports_are_a_choice(host: Host) -> None:
    text, log = host.install()
    assert "--exports" not in setups(log)["101"]
    data = str(host.data.parent / "second")
    more = ("--data", data, "--tenant-id", ID, "--client-id", ID)
    _, log = host.run(*more, "--mailboxes", "all", "--sites", "all", answers="maybe\nyes\ny\n")
    assert setups(log)["102"].endswith("--sites all --exports yes")
    setup = (DEPLOY / "setup.sh").read_text()
    assert "sites='' exports=no " in setup and "OPV_WORKER_EXPORTS=" in setup


def test_dry_run_changes_nothing(host: Host) -> None:
    text, log = host.run("--dry-run", "--data", str(host.data), "--ip", "192.0.2.10/24",
                         "--gateway", "192.0.2.1", "--hostname", "backup-1")  # fmt: skip
    assert log == [] and not host.data.exists() and list(host.containers.iterdir()) == []
    for part in (
        "100",
        "101",
        "backup-1",
        "16 GB on local-lvm",
        "192.0.2.10/24, gateway 192.0.2.1",
    ):
        assert part in text
    assert "vmbr0" in text and "Europe/Zagreb" in text and "nothing was changed" in text
    _, real = host.install("--ip", "192.0.2.10/24", "--gateway", "192.0.2.1", "--hostname",
                           "backup-1")  # fmt: skip
    shown = re.findall(r"would run: (\S+ \S+)", text)
    assert sum(each.startswith("pct ") for each in shown) == sum(
        line.split()[0] in ("create", "start", "exec") for line in real
    )


def test_again_is_an_upgrade(host: Host) -> None:
    host.install()
    (host.data / "store").mkdir()
    before = files(host.data.parent)
    for arguments in ([], ["--ctid", "101"], ["--data", str(host.data), "--ref", "v2"]):
        text, log = host.run(*arguments, answers="y\n")
        assert "Next steps" not in text and all(line.startswith("exec") for line in log)
        expected = {"101": "--timezone Europe/Zagreb --admin-address 192.0.2.7"}
        if not arguments:
            expected["100"] = "--timezone Europe/Zagreb --role admin"
        assert list(setups(log).items()) == list(expected.items())  # first the worker
        assert "exec pair" not in log
    assert files(host.data.parent) == before
    assert list(setups(host.run("--ctid", "100", answers="y\n")[1])) == ["100"]


def test_upgrade_starts_a_stopped_container(host: Host) -> None:
    host.install()
    for id in ("100", "101"):
        (host.containers / id / "status").write_text("stopped")
    assert host.run("--dry-run")[1] == []
    assert host.run(answers="y\n")[1][:2] == ["start 100", "start 101"]


def test_locale_of_the_host_stays_outside(host: Host) -> None:
    host.env = {"LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    host.install()
    assert (host.containers / "101/locale").read_text() == "C.UTF-8\n"
    assert "\nexport LC_ALL=C.UTF-8 " in (DEPLOY / "common.sh").read_text()
    setup = (DEPLOY / "setup.sh").read_text()
    assert setup.index("/common.sh") < setup.index("apt-get")


def test_continue_after_a_failure(host: Host) -> None:
    host.env = {"SETUP_FAILS": "1"}
    assert "safely run the same command again" in host.install(exit_code=2)[0]
    host.env = {"FAIL": "exec 101 -- bash"}
    text, log = host.install(exit_code=2)
    assert [line for line in log if line.startswith("create")][0].startswith("create 101 ")
    host.env = {}
    text, log = host.run(answers=GIVEN + "y\n")
    assert not any(line.startswith(("create", "pveam")) for line in log)
    assert f"--tenant-id {ID}" in setups(log)["101"] and "Next steps" in text


def test_foreign_containers(host: Host) -> None:
    host.container(105, "tags: web\nhostname: onpremvault\n")
    host.container(106, "hostname: x\n")
    host.container(107, "tags: not-onpremvault;onpremvault2\n")
    for id in ("105", "106", "107"):
        text, log = host.install("--ctid", id, exit_code=2)
        assert "has not created it" in text and log == []
    host.container(108, "tags: a;onpremvault;b\nmp0: /mnt/x,mp=/data\n")
    host.container(109, "tags: onpremvault\nmp0: /mnt/y,mp=/data\n")
    for id in ("108", "109"):
        (host.containers / id / "env").touch()
    assert "two older installations" in host.run(exit_code=2)[0]
    for id in ("108", "109"):
        (host.containers / id / "role").write_text("worker")
        (host.containers / id / "env").write_text("ARCHIVE")
    assert "uses the data folder /mnt/x" in host.install("--ctid", "108", exit_code=2)[0]
    text, log = host.run("--ctid", "109", "--memory", "1", exit_code=2)
    assert "--memory can only be used for a new worker" in text and log == []


def test_existing_archive(host: Host) -> None:
    host.archive()
    before = files(host.data)
    answers = ANSWERS.removesuffix("y\n")
    text, log = host.install(answers=f"{answers}wrong\n", exit_code=2)
    assert "not confirmed" in text and log == []
    text, log = host.install(answers=f"{answers}{ID[:8]}\ny\n")
    assert not any(line.startswith("chown") for line in log)
    assert setups(log)["101"].endswith(f"--archive {ID}")
    assert files(host.data) == before


def test_archive_of_another_user(host: Host) -> None:
    host.archive()
    host.env = {"FOLDER_OWNER": "1000:1000"}
    text, log = host.install(exit_code=2)
    assert "belongs to 1000:1000" in text and log == []


def test_folder_with_other_files(host: Host) -> None:
    host.data.mkdir()
    (host.data / "photo.jpg").touch()
    text, log = host.install(exit_code=2)
    assert "not empty and not an archive" in text and log == []


def test_unreadable_folder_is_not_empty(host: Host) -> None:
    host.data.mkdir()
    (host.bin / "ls").write_text("#!/bin/bash\nexit 2\n")
    (host.bin / "ls").chmod(0o755)
    text, log = host.install(exit_code=2)
    assert "cannot read" in text and log == []


def test_data_disk_is_not_mounted(host: Host) -> None:
    host.env = {"TARGET": "/"}
    text, log = host.install(exit_code=2)
    assert "Is the data disk mounted?" in text and log == []


@pytest.mark.parametrize(
    ("arguments", "problem"),
    [
        (["--ip", "192.0.2.10/24"], "needs --gateway"),
        (["--gateway", "192.0.2.1"], "needs a fixed address"),
        (["--ip", "192.0.2.10"], "network size"),
        (["--bridge", "vmbr9"], "no bridge vmbr9"),
        (["--storage", "nope"], "storage nope"),
        (["--template-storage", "nope"], "storage nope"),
        (["--ctid", "7"], "--ctid"),
        (["--ctid", "100"], "reserved for the admin"),
        (["--admin-ctid", "7"], "--admin-ctid"),
        (["--admin-ip", "192.0.2.10/24"], "needs --admin-gateway"),
        (["--admin-hostname", "a_b"], "--admin-hostname"),
        (["--backup-time", "24:00"], "--backup-time"),
        (["--hostname", "a b"], "--hostname"),
        (["--ref", "-x"], "--ref"),
        (["--ref", "a;b"], "--ref"),
        (["--tenant-id", "x"], "--tenant-id"),
        (["--sites", 'a"$(id)'], "--sites"),
        (["--mailboxes", "a b"], "--mailboxes"),
        (["--cert", "/etc/hosts"], "--cert needs --key"),
        (["--key", "/nope", "--cert", "/etc/hosts"], "cannot read /nope"),
        (["--nonsense", "1"], "unknown option"),
        (["--web-allow", "192.0.2.7/24"], "the network is 192.0.2.0/24"),
        (["--web-allow", "192.0.2.0/33"], "Not a network"),
        (["--web-allow", "192.0.300.0/24"], "Not a network"),
        (["--web-allow", "192.0.2.0/24,all"], "Not a network"),
        (["--web-allow", '192.0.2.0/24"$(id)'], "Not a network"),
        (["--data"], "needs a value"),
        (["--data", "relative"], "full path"),
        (["--data", "/mnt/../etc"], "must be written as /etc"),
    ],
)
def test_wrong_options(host: Host, arguments: list[str], problem: str) -> None:
    text, log = host.install(*arguments, exit_code=2)
    assert problem in text and log == [] and not host.data.exists()


# --- who may open the status page


@pytest.mark.parametrize(
    ("networks", "warned"),
    [
        ("own", False),
        ("192.0.2.0/24", False),
        ("192.0.2.7", False),
        ("0.0.0.0/0", False),
        ("198.51.100.0/24,192.0.2.0/29", False),
        ("198.51.100.0/24", True),
        ("192.0.2.8/29,198.51.100.0/24", True),
        ("2001:db8::/32", True),
    ],
)
def test_warning_with_dhcp(host: Host, networks: str, warned: bool) -> None:
    """The address is known only after the start; the container is prepared only after a yes."""
    text, log = host.install("--web-allow", networks, answers=f"{GIVEN}y\ny\n")
    assert ("WARNING: the container's own address (192.0.2.7)" in text) is warned
    assert f"--web-allow {networks} " in setups(log)["100"]
    if warned:
        text, log = host.run(
            "--web-allow", networks, "--ctid", "100", answers="y\nn\n", exit_code=2
        )
        assert "choose other networks" in text
        assert not any(line.startswith("exec") for line in log)


def test_warning_with_a_fixed_address(host: Host) -> None:
    fixed = ("--admin-ip", "192.0.2.10/24", "--admin-gateway", "192.0.2.1")
    fixed += ("--web-allow", "198.51.100.0/24")
    text, log = host.install(*fixed, answers=f"{GIVEN}\n", exit_code=2)
    assert "(192.0.2.10)" in text and log == [] and not host.data.exists()
    text, log = host.install(*fixed, "--dry-run")
    assert "WARNING" in text and log == []
    text, log = host.install(*fixed, "--yes")
    assert text.count("WARNING") == 1 and "Next steps" in text


def test_wrong_networks_are_asked_again(host: Host) -> None:
    text, log = host.install(answers=f"{GIVEN}192.0.2.7/24\nx y\n192.0.2.0/24\ny\n")
    assert (
        "the network is 192.0.2.0/24" in text and "--web-allow 192.0.2.0/24 " in setups(log)["100"]
    )


def test_networks_can_be_changed_later(host: Host) -> None:
    host.install()
    text, log = host.run("--web-allow", "192.0.2.0/25", answers="y\n")
    assert "--web-allow 192.0.2.0/25 " in setups(log)["100"]


def test_wrong_networks_during_an_upgrade(host: Host) -> None:
    host.install()
    text, log = host.run("--web-allow", "192.0.2.7/24", answers="y\n", exit_code=2)
    assert "the network is 192.0.2.0/24" in text and log == []


def test_private_ssh_key_is_refused(host: Host, tmp_path: Path) -> None:
    key = tmp_path / "id"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----")
    assert "private key" in host.install("--ssh-key", str(key), exit_code=2)[0]


def test_old_proxmox_and_no(host: Host) -> None:
    host.env = {"PVE": "7.4.1"}
    assert "Proxmox VE 8" in host.install(exit_code=2)[0]
    host.env = {}
    text, log = host.install(answers=ANSWERS.replace("y\n", "\n"), exit_code=2)
    assert "nothing was changed" in text and log == [] and not host.data.exists()


def test_setup_refuses_a_proxmox_host(host: Host) -> None:
    done = subprocess.run(
        [DEPLOY / "setup.sh"],
        capture_output=True,
        text=True,
        env={"PATH": f"{host.bin}:/usr/bin:/bin"},
        timeout=10,
    )
    assert done.returncode == 2


# --- several workers


def test_more_workers(host: Host) -> None:
    host.install()
    times = []
    for number, name in ((102, "b"), (103, "c")):
        folder = host.data.parent / name
        text, log = host.run("--data", str(folder), answers=f"{GIVEN}y\n")
        created = [line for line in log if line.startswith("create")]
        assert len(created) == 1 and created[0].startswith(f"create {number} ")
        assert list(setups(log)) == [str(number)]  # nothing else is touched
        times.append(re.findall(r"--backup-time (\S+)", setups(log)[str(number)])[0])
        assert "exec pair" in log
    assert times == ["02:00", "02:30"]
    assert list(setups(host.run(answers="y\n")[1])) == ["101", "102", "103", "100"]
    text, log = host.run("--ctid", "102", "--backup-time", "05:00", answers="y\n")
    assert setups(log)["102"].endswith("--backup-time 05:00")
    for arguments, problem in (
        (["--backup-time", "05:00"], "choose it with --ctid"),
        (["--data", str(host.data / "x")], "is inside the archive of container 101"),
        (["--data", str(host.data.parent)], "contains the archive of container 101"),
        (["--data", str(host.data), "--ctid", "120"], "uses the data folder"),
        (["--ctid", "100", "--data", str(host.data)], "is the admin"),
        (["--admin-ctid", "150"], "the admin is container 100 already"),
        (["--admin-ip", "192.0.2.9/24", "--admin-gateway", "192.0.2.1"], "for a new admin"),
        (["--storage", "local"], "for new containers"),
    ):
        text, log = host.run(*arguments, exit_code=2)
        assert problem in text and log == []


def test_one_worker_does_not_stop_the_others(host: Host) -> None:
    host.install()
    for name in ("b", "c"):
        host.run("--data", str(host.data.parent / name), answers=f"{GIVEN}y\n")
    host.env = {"BUSY": "101", "FAIL": "exec 102 -- bash"}
    text, log = host.run(answers="y\n", exit_code=1)
    assert "Worker 101 was skipped, because a backup is running" in text
    assert "Worker 102 was not upgraded" in text
    assert list(setups(log)) == ["101", "103", "100"]


def test_connection_is_repaired(host: Host) -> None:
    host.install()
    (host.containers / "100/workers").write_text("x  archive 101-1  it cannot be reached\n")
    assert "exec pair" in host.run(answers="y\n")[1]
    assert "exec pair" not in host.run(answers="y\n")[1]


def test_numbers_in_use(host: Host) -> None:
    host.container(100, "hostname: web\n")
    text, log = host.install(exit_code=2)
    assert "container 100 is used by something else" in text and "--admin-ctid" in text
    assert log == [] and not host.data.exists()
    host.env = {"TAKEN": "101"}  # on another host of the cluster
    log = host.install("--admin-ctid", "150")[1]
    assert [line[:10] for line in log if line.startswith("create")] == ["create 150", "create 102"]


def test_lost_admin_is_replaced(host: Host) -> None:
    host.install()
    shutil.rmtree(host.containers / "100")
    text, log = host.run(answers="\ny\n")
    assert any(line.startswith("create 100 ") for line in log) and "exec pair" in log
    assert list(setups(log)) == ["100", "101"]


# --- another tenant

FOUND = "99999999-8888-7777-6666-555555555555"


def test_new_tenant(host: Host) -> None:
    host.install()
    answers = (
        "example.com\n\n\n\n\n\n\ny\n"  # folder, tenant, no app yet, mailboxes, sites, exports
    )
    text, log = host.run("--new", answers=answers)
    folder = host.data.parent / "example"
    assert folder.is_dir()
    created = [line for line in log if line.startswith("create")]
    assert len(created) == 1 and "--hostname opv-example " in created[0]
    assert f"--mp0 {folder},mp=/data" in created[0]
    assert f"--tenant-id {FOUND} --client-id  --mailboxes all" in setups(log)["102"]
    asked = (host.log.parent / "asked").read_text().splitlines()
    assert len(asked) == 1 and "login.microsoftonline.com/example.com/v2.0" in asked[0]
    assert "https://192.0.2.7:8443/script/LINK-" in text and "one hour" in text
    assert "is inside" not in text and "SECRET" not in text


def test_same_tenant_again(host: Host) -> None:
    host.install("--domain", "example.com", answers="\n\n\n\n\n\ny\n")
    folder = str(host.data.parent / "b")
    arguments = ("--new", "--domain", "example.com", "--data", folder)
    text, log = host.run(*arguments, answers="\n\n\n\n\ny\n")
    assert "worker 101 backs up this tenant already" in text
    assert "--hostname opv-example-102 " in "".join(log)
    folder = str(host.data.parent / "c")
    arguments = ("--new", "--tenant-id", ID, "--hostname", "opv-example", "--data", folder)
    text, log = host.run(*arguments, exit_code=2)
    assert "has the host name opv-example already" in text and log == []


def test_command_from_the_page(host: Host) -> None:
    host.install()
    folder = str(host.data.parent / "x")
    text, log = host.run(
        *("--new", "--ref", "a" * 40, "--domain", "Example.com", "--hostname", "opv-acme"),
        *("--data", folder),
        answers=f"\n{ID}\n\n\n\ny\n",
    )
    assert "--hostname opv-acme " in "".join(log) and f"--client-id {ID}" in setups(log)["102"]


@pytest.mark.parametrize("offline", ["0", "6"])
def test_unknown_domain(host: Host, offline: str) -> None:
    host.env = {"OFFLINE": offline}
    text, log = host.install("--domain", "unknown.example", answers=f"{ID}\n\n\n\n\n\ny\n")
    assert "does not know unknown.example, or cannot be reached" in text
    assert f"--tenant-id {ID} --client-id  " in setups(log)["101"]


def test_found_tenant_can_be_corrected(host: Host) -> None:
    text, log = host.install("--domain", "example.com", answers=f"{ID}\n\n\n\n\n\ny\n")
    assert FOUND in text and f"--tenant-id {ID}" in setups(log)["101"]


def test_archive_knows_its_tenant(host: Host) -> None:
    host.archive()
    marker = host.data / ".system/install.json"
    marker.write_text(f'{{"archive_id": "{ID}", "tenant_id": "{ID}"}}')
    for arguments in (["--tenant-id", FOUND], ["--domain", "example.com"]):
        text, log = host.install(*arguments, exit_code=2)
        assert "belongs to another tenant" in text and log == []
    text, log = host.install(answers=f"\n\n\n\n\n{ID[:8]}\ny\n")
    assert f"--tenant-id {ID}" in setups(log)["101"]
    assert not (host.log.parent / "asked").read_text().count("\n") > 1


def test_certificate_of_another_worker(host: Host, tmp_path: Path) -> None:
    host.install()
    cert, key = write_certificate(tmp_path, datetime.now(UTC) + timedelta(days=9))
    arguments = ("--new", "--data", str(host.data.parent / "b"), "--tenant-id", ID)
    arguments += ("--cert", str(cert), "--key", str(key))
    shutil.copy(cert, host.containers / "101/cert")
    text, log = host.run(*arguments, exit_code=2)
    assert "worker 101 uses this certificate" in text and log == []
    (host.containers / "101/cert").write_text("other")
    text, log = host.run(*arguments, answers="\n\n\n\ny\n")
    assert "WARNING: with --cert, the key exists in more than one place" in text
    assert "PRIVATE KEY" not in text


def test_new_needs_something_new(host: Host) -> None:
    host.install()
    for arguments, problem in (
        (["--ctid", "101"], "only for a new container"),
        (["--data", str(host.data)], "uses the data folder"),
        (["--domain", "a b"], "not a domain"),
    ):
        text, log = host.run("--new", *arguments, exit_code=2)
        assert problem in text and log == []
    host.env = {"TARGET": "/"}  # nothing beside the archive to suggest
    assert "no answer to: Folder" in host.run("--new", answers="example.com\n", exit_code=2)[0]


# --- the split of an older installation


@pytest.fixture
def older(host: Host) -> Host:
    """Everything in container 101, as before there was an admin container."""
    host.container(101, f"tags: onpremvault\nmp0: {host.data},mp=/data\n")
    host.data.mkdir()
    (host.data / "file").write_text("x")
    folder = host.containers / "101"
    (folder / "env").write_text("ARCHIVE")
    (folder / "allow").write_text("192.0.2.0/24")
    (folder / "page").write_text("on\n")
    return host


def steps(log: list[str]) -> list[str]:
    return re.findall(r"split\.sh (\w+)", "\n".join(log))


def test_split(older: Host) -> None:
    before = files(older.data)
    text, log = older.run(answers="y\ny\n")
    assert log[0].startswith("vzdump 101 --storage local ")
    assert "--remove 0 --protected 1" in log[0]  # no other backup is pruned
    assert "/dump/vzdump-lxc-101.tar.zst" in text
    assert list(setups(log).items()) == [
        ("101", "--timezone Europe/Zagreb"),
        ("100", "--timezone Europe/Zagreb --web-allow 192.0.2.0/24 --role admin-new"),
    ]
    assert steps(log) == ["give", "take", "done", "done"]
    assert "exec pair" not in log and "file 600" in log
    assert files(older.data) == before and not any("chown" in line for line in log)
    assert (older.containers / "101/role").read_text() == "worker\n"
    assert (older.containers / "100/role").read_text() == "admin\n"
    assert "The page has moved" in text and "SECRET" not in text + "".join(log)
    log = older.run(answers="y\n")[1]  # from now on, a normal upgrade
    assert list(setups(log)) == ["101", "100"] and steps(log) == []


def test_split_needs_a_backup(older: Host) -> None:
    text, log = older.run(answers="n\n", exit_code=2)
    assert "--no-backup" in text and log == []
    older.env = {"NO_BACKUPS": "1"}
    text, log = older.run("--yes", exit_code=2)
    assert "--no-backup" in text and log == []
    older.env = {"VZDUMP_FAILS": "1"}
    text, log = older.run("--yes", exit_code=1)
    assert len(log) == 1 and log[0].startswith("vzdump")  # nothing after it
    assert older.run("--backup-storage", "nope", "--yes", exit_code=2)[1] == []
    text, log = older.run("--no-backup", answers="y\n")
    assert "there is no way back" in text and not any("vzdump" in line for line in log)
    assert steps(log) == ["give", "take", "done", "done"]


@pytest.mark.parametrize(
    ("step", "undone"),
    [
        ("exec 101 -- bash /opt/onpremvault/repo/deploy/proxmox/setup.sh", False),
        ("create 100", False),
        ("start 100", False),
        ("exec 100 -- bash /opt/onpremvault/repo/deploy/proxmox/setup.sh", False),
        ("split.sh give", True),
        ("pull 101", True),
        ("push 100", True),
        ("split.sh take", True),
        ("101 -- bash /opt/onpremvault/repo/deploy/proxmox/split.sh done", True),
        ("100 -- bash /opt/onpremvault/repo/deploy/proxmox/split.sh done", False),
    ],
)
def test_split_fails_at_every_step(older: Host, step: str, undone: bool) -> None:
    older.env = {"FAIL": step}
    code = 2 if "setup.sh" in step or "101 -- bash" in step else 1
    text, log = older.run("--yes", exit_code=code)
    assert ("split.sh undo" in " ".join(log)) is undone
    assert ("stop 100" in log) is undone
    page = older.containers / "101/page"
    if step.startswith("100 -- bash"):
        assert not page.exists()  # it is a worker already; the rest can only go forward
    else:
        assert page.read_text() == "on\n"
    assert not [path for path in older.etc.iterdir() if path.is_dir()]
    older.env = {}
    text, log = older.run("--yes")
    assert (older.containers / "101/role").read_text() == "worker\n"
    assert (older.containers / "100/role").read_text() == "admin\n"
    dumps = (older.log.parent / "dumps").read_text().splitlines()
    assert len(dumps) == 1  # one Proxmox backup is enough


def test_split_comes_first(older: Host) -> None:
    for arguments in (
        ["--data", str(older.data.parent / "b")],
        ["--ctid", "105", "--data", "/x/y"],
    ):
        text, log = older.run(*arguments, exit_code=2)
        assert "upgrade the older installation in container 101 first" in text and log == []


def test_dry_run_of_a_split(older: Host) -> None:
    text, log = older.run("--dry-run")
    assert log == [] and "would run: vzdump 101" in text and "split.sh give" in text
    assert "becomes the worker" in text


# --- SSH and updates


@pytest.mark.skipif(not SSHD, reason="needs sshd")
def test_effective_ssh_settings(tmp_path: Path) -> None:
    key = tmp_path / "host_key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)

    def effective(user: str) -> set[str]:
        command = [SSHD, "-T", "-f", DEPLOY / "sshd.conf", "-h", key]
        command += ["-C", f"user={user},host=localhost,addr=127.0.0.1"]
        done = subprocess.run(command, capture_output=True, text=True, timeout=10)
        assert done.returncode == 0, done.stderr
        return set(done.stdout.splitlines())

    for user in ("root", "opv", "tunnel"):
        assert effective(user) >= {
            "passwordauthentication no",
            "kbdinteractiveauthentication no",
            "permitrootlogin no",
            "allowusers tunnel",
        }
    assert effective("tunnel") >= {
        "authenticationmethods publickey",
        "allowtcpforwarding local",
        "permitopen 127.0.0.1:8443 localhost:8443",
        "permittty no",
        "forcecommand /usr/sbin/nologin",
    }


def test_only_security_updates() -> None:
    text = (DEPLOY / "apt-security.conf").read_text()
    assert re.findall(r'"(origin=.*)"', text) == [
        "origin=Debian,codename=${distro_codename}-security,label=Debian-Security"
    ]


# --- the units


def test_schedule() -> None:
    assert "OnCalendar=*-*-* 01:30\n" in (UNITS / "opv-backup.timer").read_text()
    gc = (UNITS / "opv-gc.service").read_text()
    assert "/opv gc\n" in gc and "--delete" not in gc


def test_units() -> None:
    for path in UNITS.glob("*.service"):
        text = path.read_text()
        assert "User=opv\n" in text and "ProtectSystem=strict\n" in text, path.name
        writes = {"opv-backup.service", "opv-gc.service", "opv-worker.service"}
        assert ("ReadWritePaths=/data " in text) == (path.name in writes)
        page = path.name in ("opv-web.service", "opv-notify.service")
        assert ("InaccessiblePaths=-/data\n" in text) == page  # the side of the admin
    timers = {path.stem for path in UNITS.glob("*.timer")}
    assert timers == {"opv-backup", "opv-check", "opv-gc", "opv-notify"}
    enabled = re.findall(r"systemctl enable --quiet --now (.*)", (DEPLOY / "setup.sh").read_text())
    assert all(f"{timer}.timer" in " ".join(enabled) for timer in timers)
    assert "/opv check --connection\n" in (UNITS / "opv-check.service").read_text()


# --- removing a worker

OTHER = "22222222-2222-3333-4444-555555555555"


@pytest.fixture
def two(host: Host, tmp_path: Path) -> Host:
    """Admin 100 and the workers 101 and 102, each with an archive."""
    host.install()
    host.data = host.data.parent / "b"
    host.install(answers=f"{GIVEN}y\n")
    for number, folder, archive in ((101, "onpremvault", ID), (102, "b", OTHER)):
        data = host.data.parent / folder
        for name in (".system", "store/mail", "runs/2026-12-30_0030"):
            (data / name).mkdir(parents=True)
        (data / ".system/install.json").write_text(f'{{"archive_id": "{archive}"}}')
        (data / "store/mail/a.eml").write_text("a")
        (data / "runs/2026-12-30_0030/run.json").write_text("{}")
        settings = f'OPV_ARCHIVE_ID="{archive}"\nOPV_TENANT_ID="{FOUND}"\n'
        (host.containers / str(number) / "opv.env").write_text(settings)
    cert, _ = write_certificate(tmp_path, datetime.now(UTC) + timedelta(days=9))
    shutil.copy(cert, host.containers / "102/cert")
    (tmp_path / "backups-102").write_text(
        '[{"volid":"local:backup/vzdump-lxc-102-x.tar.zst","protected":1},'
        '{"volid":"local:backup/vzdump-lxc-102-y.tar.zst"}]'
    )
    return host


UNPAIR = f"exec /usr/local/bin/opv unpair {OTHER}"


@pytest.mark.parametrize("name", ["102", OTHER, OTHER.upper()])
def test_remove_worker(two: Host, tmp_path: Path, name: str) -> None:
    before = files(two.data.parent)
    others = files(two.containers / "100") | files(two.containers / "101")
    text, log = two.run("--remove-worker", name, answers="y\n")
    assert log == ["pause 102", UNPAIR, "stop 102", "destroy 102 --purge 1"]
    assert files(two.data.parent) == before  # the archive, too
    assert files(two.containers / "100") | files(two.containers / "101") == others
    pem = (tmp_path / "cert.pem").read_text()
    print_ = subprocess.run(
        ["openssl", "x509", "-noout", "-fingerprint", "-sha1"],
        input=pem,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert text.count(print_.strip().split("=")[1].replace(":", "")) == 2
    assert "vzdump-lxc-102-x.tar.zst  (protected)\n" in text
    assert "vzdump-lxc-102-y.tar.zst\n" in text
    assert f"install.sh --data {two.data}" in text


def test_removed_archive_can_be_used_again(two: Host) -> None:
    two.run("--remove-worker", "102", answers="y\n")
    text, log = two.install(answers=f"\n{FOUND}\n\n\n\n\n{OTHER[:8]}\ny\n")
    assert f"--archive {OTHER}" in setups(log)["102"]


@pytest.mark.parametrize("more", [[], ["--delete-archive"], ["--yes", "--delete-archive"]])
def test_dry_run_of_a_removal(two: Host, more: list[str]) -> None:
    before = files(two.data.parent), files(two.containers)
    text, log = two.run("--remove-worker", "102", "--dry-run", *more)
    assert log == [] and (files(two.data.parent), files(two.containers)) == before
    assert "would run: pct exec 100 -- /usr/local/bin/opv unpair" in text
    assert "would run: pct destroy 102 --purge 1" in text and "Dry run" in text
    assert ("would run: rm -rf" in text) == bool(more)
    (two.containers / "102/status").write_text("stopped")
    text, log = two.run("--remove-worker", "102", "--dry-run", *more)
    assert log == [] and "pct destroy 102" in text and "is not known" in text


@pytest.mark.parametrize("yes", [[], ["--yes"]])
def test_delete_the_archive(two: Host, tmp_path: Path, yes: list[str]) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("x")
    (two.data / "store/link").symlink_to(outside)
    (two.data / "runs/link").symlink_to(outside / "file")
    (two.data / ".system/config").symlink_to(two.data.parent / "onpremvault")
    arguments = ("--remove-worker", "102", "--delete-archive", *yes)
    for wrong in ("", "\n", "y\n", f"{ID[:8]}\ny\n", f"{OTHER[:7]}\ny\n"):
        text, log = two.run(*arguments, answers=wrong, exit_code=2)
        assert log == [] and "nothing was removed" in text and two.data.exists()
    others = files(outside) | files(two.data.parent / "onpremvault")
    text, log = two.run(*arguments, answers=f"{OTHER[:8]}\n" + ("" if yes else "y\n"))
    assert log == ["pause 102", f"{UNPAIR} --forget-history", "stop 102", "destroy 102 --purge 1"]
    assert not two.data.exists() and "There is no way back" in text
    assert files(outside) | files(two.data.parent / "onpremvault") == others


def test_an_archive_that_is_a_link_is_not_deleted(two: Host) -> None:
    real = two.data.rename(two.data.parent / "real")
    arguments = ("--remove-worker", "102", "--delete-archive")
    two.data.symlink_to(real)
    assert "contains a link" in two.run(*arguments, exit_code=2)[0]
    two.data.unlink()
    real.rename(two.data)
    system = two.data / ".system"
    system.rename(two.data.parent / "system")
    system.symlink_to(two.data.parent / "system")
    text, log = two.run(*arguments, exit_code=2)
    assert "contains a link" in text and log == []
    assert (two.data.parent / "system/install.json").exists()


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("other files", "not part of the archive: photos"),
        ("hidden files", "not part of the archive: .photos"),
        ("another archive", "is not the archive of worker 102"),
        ("empty", "Is its disk mounted?"),
        ("gone", "Is its disk mounted?"),
        ("mount", "another disk is mounted in the archive"),
        ("used inside", "container 101 uses"),
        ("used above", "container 101 uses"),
    ],
)
def test_archive_that_must_not_be_deleted(two: Host, problem: str, message: str) -> None:
    if problem in ("other files", "hidden files"):
        (two.data / message.split(": ")[1]).mkdir()
    elif problem == "another archive":
        (two.data / ".system/install.json").write_text(f'{{"archive_id": "{ID}"}}')
    elif problem in ("empty", "gone"):
        shutil.rmtree(two.data)
        if problem == "empty":
            two.data.mkdir()
    elif problem == "mount":
        two.env = {"TARGET": f"{two.data}/store/x"}
    else:
        path = two.data / "store" if problem == "used inside" else two.data.parent
        with (two.containers / "101/config").open("a") as config:
            config.write(f"mp3: {path},mp=/x\n")
    before = files(two.data.parent)
    text, log = two.run("--remove-worker", "102", "--delete-archive", exit_code=2)
    assert message in text and log == [] and files(two.data.parent) == before
    if problem != "mount":  # the container alone can be removed
        assert two.run("--remove-worker", "102", answers="y\n")[1][-1].startswith("destroy 102")


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("backup", "a backup of worker 102 is running"),
        ("no answer", "cannot find out whether a backup"),
        ("locked", "is locked by Proxmox (backup)"),
        ("protected", "is protected against removal"),
        ("foreign", "was not created by this script"),
        ("volume", "on a disk of the container itself"),
        ("both", "also has the status page"),
        ("old admin", "admin 100 is too old"),
        ("admin off", "admin 100 is not running"),
        ("no ID", "cannot find out the ID"),
    ],
)
def test_removal_is_refused(two: Host, problem: str, message: str) -> None:
    folder = two.containers / "102"
    config = folder / "config"
    if problem == "backup":
        (folder / "pgrep").write_text("busy")
    elif problem == "no answer":
        (folder / "pgrep").write_text("")
    elif problem == "locked":
        config.write_text(f"{config.read_text()}lock: backup\n")
    elif problem == "protected":
        config.write_text(f"{config.read_text()}protection: 1\n")
    elif problem == "foreign":
        config.write_text(config.read_text().replace("tags: onpremvault", "tags: web"))
    elif problem == "volume":
        config.write_text(re.sub("mp0: [^,]*", "mp0: local-lvm:vm-102-disk-1", config.read_text()))
    elif problem == "both":
        (folder / "role").unlink()
    elif problem == "old admin":
        two.env = {"OLD_ADMIN": "1"}
    elif problem == "admin off":
        (two.containers / "100/status").write_text("stopped")
    else:
        (folder / "opv.env").unlink()
        shutil.rmtree(two.data)
    text, log = two.run("--remove-worker", "102", "--yes", exit_code=2)
    assert message in text and log == [] and folder.exists()


def test_backup_that_starts_at_the_last_moment(two: Host) -> None:
    two.env = {"STARTS": "1"}
    text, log = two.run("--remove-worker", "102", "--yes", exit_code=2)
    assert "is running" in text and log == ["pause 102", "resume 102"]


def test_removal_continues_after_a_failure(two: Host) -> None:
    arguments = ("--remove-worker", "102", "--delete-archive", "--yes")
    answer = f"{OTHER[:8]}\n"
    two.env = {"FAIL": "unpair 2"}
    log = two.run(*arguments, answers=answer, exit_code=2)[1]
    assert log == ["pause 102", "resume 102"] and two.data.exists()
    two.env = {"FAIL": "stop 102"}
    text, log = two.run(*arguments, answers=answer, exit_code=1)
    assert "You can run the same command again" in text and two.data.exists()
    two.env = {}
    assert two.run(*arguments, answers=answer)[1][-1].startswith("destroy 102")
    assert not two.data.exists()


def test_remove_a_stopped_worker(two: Host, tmp_path: Path) -> None:
    """It is not started, because that could begin a backup."""
    (two.containers / "102/status").write_text("stopped")
    root = tmp_path / "lxc/102/rootfs"
    (root / "etc/onpremvault").mkdir(parents=True)
    (root / "var/lib/onpremvault/secrets").mkdir(parents=True)
    shutil.copy(two.containers / "102/opv.env", root / "etc/onpremvault/opv.env")
    cert = root / "var/lib/onpremvault/secrets/cert.pem"
    cert.symlink_to(tmp_path / "cert.pem")  # a link to a file of the host
    assert "no certificate that can be read" in two.run("--remove-worker", "102", exit_code=2)[0]
    cert.unlink()
    shutil.copy(tmp_path / "cert.pem", cert)
    text, log = two.run("--remove-worker", "102", answers="y\n")
    assert log == ["mount 102", "unmount 102", UNPAIR, "destroy 102 --purge 1"]
    assert "(thumbprint)" in text


def test_remove_the_admin_or_nothing(two: Host) -> None:
    for arguments, problem in (
        (["100"], "The admin is never removed"),
        (["150"], "there is no container 150"),
        ([FOUND], "no worker on this host has the archive"),
        (["x"], "needs the number"),
        (["102", "--data", "/mnt/x"], "--data cannot be used with"),
        (["102", "--new"], "--new cannot be used with"),
    ):
        text, log = two.run("--remove-worker", *arguments, exit_code=2)
        assert problem in text and log == []
    text, log = two.run("--delete-archive", exit_code=2)
    assert "needs --remove-worker" in text and log == []
    text, log = two.run("--remove-worker", "102", answers="n\n", exit_code=2)
    assert "nothing was removed" in text and "again" not in text and log == []


def test_unreadable_list_of_backups(two: Host) -> None:
    two.env = {"NO_LIST": "1"}
    assert "local: cannot be read" in two.run("--remove-worker", "102", "--yes")[0]
