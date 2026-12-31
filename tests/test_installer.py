"""The installer for Proxmox, with a made-up host: which commands it runs, and when it refuses."""

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).parents[1] / "deploy/proxmox"
UNITS = DEPLOY / "units"
SSHD = shutil.which("sshd", path="/usr/sbin:/usr/local/sbin:/sbin")
ID = "11111111-2222-3333-4444-555555555555"
TEMPLATE = "debian-13-standard_13.1-2_amd64.tar.zst"

# Every fake command writes its arguments to the log if it would change something.
FAKES = {
    "id": "echo 0",
    "uname": "echo x86_64",
    "pveversion": "echo pve-manager/${PVE:-9.1.4}/abc",
    "timedatectl": "echo Europe/Zagreb",
    "ip": '[ "$3" = vmbr0 ]',
    "findmnt": 'echo "${TARGET:-/mnt/disk}"',
    "stat": 'echo "${FOLDER_OWNER:-100850:100850}"',
    "chown": 'echo "chown $*" >>"$LOG"',
    "sleep": ":",
    "pvesh": "echo 105",
    "pvesm": 'echo "Name Type Status"; echo "local dir active"; echo "local-lvm lvmthin active"',
    "pveam": f"""
case $1 in
    available) echo "system debian-12-standard_12.7-1_amd64.tar.zst"
        echo "system debian-13-standard_13.0-1_amd64.tar.zst"; echo "system {TEMPLATE}" ;;
    list) echo "NAME SIZE"; [ -z "$HAVE_TEMPLATE" ] || echo "local:vztmpl/{TEMPLATE}  120MB" ;;
    *) echo "pveam $*" >>"$LOG" ;;
esac""",
    "pct": """
dir=$HOST/$2
case $1 in
    list) echo "VMID Status Lock Name"; for d in "$HOST"/*/; do
        [ -d "$d" ] && echo "$(basename "$d") running x"; done; exit 0 ;;
    config) cat "$dir/config" 2>/dev/null ;;
    status) echo "status: $(cat "$dir/status")" ;;
    create) printf '%s\\n' "$*" >>"$LOG"; mkdir "$dir"; echo stopped >"$dir/status"
        shift 3; while [ $# -gt 0 ]; do echo "${1#--}: $2"; shift 2; done >"$dir/config" ;;
    start) echo "start $2" >>"$LOG"; echo running >"$dir/status" ;;
    push) echo "push $*" >>"$LOG" ;;
    exec) shift 3
        [ "$(cat "$dir/status")" = running ] || exit 1
        case "$*" in
            "test -e "*) [ -e "$dir/env" ] ;;
            "grep -q ^OPV_ARCHIVE_ID"*) grep -q ARCHIVE "$dir/env" 2>/dev/null ;;
            getent*) ;;
            "grep -q ^OPV_WEB_ALLOW"*) grep -q WEB "$dir/env" 2>/dev/null ;;
            "hostname -I") echo "192.0.2.7 2001:db8::1" ;;
            *OPV_WEB_PORT*) echo 8443 ;;
            *OPV_WEB_ALLOW*) echo 192.0.2.0/24 ;;
            hostname) echo onpremvault ;;
            *fingerprint*) echo "sha1 Fingerprint=AA:BB:CC" ;;
            "cat "*cert.pem) echo "-----BEGIN CERTIFICATE-----" ;;
            "test -s "*) [ -n "$KEYS" ] ;;
            "date +%Z") echo CET ;;
            *--version) echo "opv 1.0" ;;
            *setup.sh*) echo "$LC_ALL" >"$dir/locale"
                echo "exec ${*//$'\\n'/ }" >>"$LOG"; [ -z "$SETUP_FAILS" ] || exit 1
                echo "ARCHIVE WEB" >"$dir/env" ;;
            *) echo "exec ${*//$'\\n'/ }" >>"$LOG" ;;
        esac ;;
esac""",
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


ANSWERS = f"{ID}\n{ID}\n\n\n\ny\n"


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def files(folder: Path) -> dict[str, tuple[int, float]]:
    return {str(path): (path.lstat().st_mode, path.lstat().st_mtime) for path in folder.rglob("*")}


def test_new_installation(host: Host) -> None:
    text, log = host.install()
    assert host.data.is_dir() and stat.S_IMODE(host.data.stat().st_mode) == 0o750
    assert log[:3] == [
        f"chown 100850:100850 {host.data}",
        "pveam update",
        f"pveam download local {TEMPLATE}",
    ]
    create = log[3]
    assert create.startswith(f"create 105 local:vztmpl/{TEMPLATE} --unprivileged 1 ")
    for part in (
        "--timezone host",
        "--hostname onpremvault",
        "--rootfs local-lvm:16",
        "--net0 name=eth0,bridge=vmbr0,ip=dhcp ",
        f"--mp0 {host.data},mp=/data",
        "--tags onpremvault",
        "--features nesting=1",
    ):
        assert part in create
    assert log[4] == "start 105"
    assert log[-1].endswith(
        f"setup.sh --timezone Europe/Zagreb --tenant-id {ID} --client-id {ID} "
        "--mailboxes all --sites all --web-allow own"
    )
    assert "Created: container 105 (onpremvault), address 192.0.2.7" in text
    for part in (
        "AABBCC",
        "web-password",
        "Send test mail",
        "ADD it",
        "https://192.0.2.7:8443/",
        "time zone CET",
    ):
        assert part in text


def test_all_parameters(host: Host, tmp_path: Path) -> None:
    key = tmp_path / "id.pub"
    key.write_text("ssh-ed25519 AAAA x")
    host.env = {"HAVE_TEMPLATE": "1", "KEYS": "1"}
    text, log = host.run(
        *("--data", str(host.data), "--ctid", "321", "--hostname", "backup-1", "--bridge", "vmbr0"),
        *("--storage", "local", "--disk", "32", "--memory", "4096", "--cores", "4", "--yes"),
        *("--ip", "192.0.2.10/24", "--gateway", "192.0.2.1", "--ssh-key", str(key)),
        *("--tenant-id", ID, "--client-id", ID, "--mailboxes", "a@example.com", "--sites", "none"),
        *("--ref", "v1.2", "--web-allow", "192.0.2.0/24,2001:db8::/32"),
    )
    assert not any("download" in line for line in log)
    create = next(line for line in log if line.startswith("create"))
    assert "create 321 " in create and "--rootfs local:32" in create
    assert "ip=192.0.2.10/24,gw=192.0.2.1 " in create and "--hostname backup-1" in create
    assert "--memory 4096" in create and "--cores 4" in create
    assert any(line.startswith("push") and "tunnel.pub" in line for line in log)
    assert "ssh -N -L 8443:127.0.0.1:8443 tunnel@192.0.2.7" in text
    assert log[-1].endswith(
        "--mailboxes a@example.com --sites none --web-allow 192.0.2.0/24,2001:db8::/32"
    )
    assert "WARNING" not in text


def test_dry_run_changes_nothing(host: Host) -> None:
    text, log = host.run("--dry-run", "--data", str(host.data), "--ip", "192.0.2.10/24",
                         "--gateway", "192.0.2.1", "--hostname", "backup-1")  # fmt: skip
    assert log == [] and not host.data.exists() and list(host.containers.iterdir()) == []
    for part in ("105", "backup-1", "16 GB on local-lvm", "192.0.2.10/24, gateway 192.0.2.1"):
        assert part in text
    assert "vmbr0" in text and "Europe/Zagreb" in text and "nothing was changed" in text
    _, real = host.install("--ip", "192.0.2.10/24", "--gateway", "192.0.2.1", "--hostname",
                           "backup-1")  # fmt: skip
    shown = re.findall(r"would run: (\S+ \S+)", text)
    assert [each.split()[0] for each in shown].count("pct") == sum(
        line.split()[0] in ("create", "start", "exec", "push") for line in real
    )


def test_again_is_an_upgrade(host: Host) -> None:
    host.install()
    (host.data / "store").mkdir()
    before = files(host.data.parent)
    for arguments in ([], ["--ctid", "105"], ["--data", str(host.data), "--ref", "v2"]):
        text, log = host.run(*arguments, answers="y\n")
        assert "Upgraded: container 105" in text and "Next steps" not in text
        assert all(line.startswith("exec") for line in log)
        assert log[-1].endswith("setup.sh --timezone Europe/Zagreb")
    assert files(host.data.parent) == before


def test_upgrade_starts_a_stopped_container(host: Host) -> None:
    host.install()
    (host.containers / "105/status").write_text("stopped")
    assert host.run("--dry-run")[1] == []
    assert host.run(answers="y\n")[1][0] == "start 105"


def test_locale_of_the_host_stays_outside(host: Host) -> None:
    host.env = {"LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    host.install()
    assert (host.containers / "105/locale").read_text() == "C.UTF-8\n"
    setup = (DEPLOY / "setup.sh").read_text()
    assert setup.index("export LC_ALL=C.UTF-8") < setup.index("apt-get")


def test_continue_after_a_failure(host: Host) -> None:
    host.env = {"SETUP_FAILS": "1"}
    assert "safely run the same command again" in host.install(exit_code=1)[0]
    host.env = {}
    text, log = host.run(answers=ANSWERS)
    assert not any(line.startswith(("create", "pveam")) for line in log)
    assert f"--tenant-id {ID}" in log[-1] and "Next steps" in text


def test_foreign_containers(host: Host) -> None:
    host.container(105, "tags: web\nhostname: onpremvault\n")
    host.container(106, "hostname: x\n")
    host.container(107, "tags: not-onpremvault;onpremvault2\n")
    for id in ("105", "106", "107"):
        text, log = host.install("--ctid", id, exit_code=2)
        assert "has not created it" in text and log == []
    host.container(108, "tags: a;onpremvault;b\nmp0: /mnt/x,mp=/data\n")
    host.container(109, "tags: onpremvault\nmp0: /mnt/y,mp=/data\n")
    assert "several" in host.run(exit_code=2)[0]
    assert "uses the data folder /mnt/x" in host.install("--ctid", "108", exit_code=2)[0]
    text, log = host.run("--ctid", "109", "--memory", "1", exit_code=2)
    assert "--memory can only be used for a new one" in text and log == []


def test_existing_archive(host: Host) -> None:
    host.archive()
    before = files(host.data)
    answers = ANSWERS.removesuffix("y\n")
    text, log = host.install(answers=f"{answers}wrong\n", exit_code=2)
    assert "not confirmed" in text and log == []
    text, log = host.install(answers=f"{answers}{ID[:8]}\ny\n")
    assert not any(line.startswith("chown") for line in log)
    assert log[-1].endswith(f"--archive {ID}")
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

GIVEN = f"{ID}\n{ID}\n\n\n"  # the answers if --web-allow is given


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
    assert log[-1].endswith(f"--web-allow {networks}")
    if warned:
        (host.containers / "105/env").unlink()
        text, log = host.run("--web-allow", networks, answers=f"{GIVEN}y\nn\n", exit_code=2)
        assert "choose other networks" in text
        assert not any(line.startswith("exec") for line in log)


def test_warning_with_a_fixed_address(host: Host) -> None:
    fixed = ("--ip", "192.0.2.10/24", "--gateway", "192.0.2.1", "--web-allow", "198.51.100.0/24")
    text, log = host.install(*fixed, answers=f"{GIVEN}\n", exit_code=2)
    assert "(192.0.2.10)" in text and log == [] and not host.data.exists()
    text, log = host.install(*fixed, "--dry-run")
    assert "WARNING" in text and log == []
    text, log = host.install(*fixed, "--yes")
    assert text.count("WARNING") == 1 and "Created" in text


def test_wrong_networks_are_asked_again(host: Host) -> None:
    text, log = host.install(answers=f"{GIVEN}192.0.2.7/24\nx y\n192.0.2.0/24\ny\n")
    assert "the network is 192.0.2.0/24" in text and log[-1].endswith("--web-allow 192.0.2.0/24")


def test_networks_can_be_changed_later(host: Host) -> None:
    host.install()
    text, log = host.run("--web-allow", "192.0.2.0/25", answers="y\n")
    assert log[-1].endswith("setup.sh --timezone Europe/Zagreb --web-allow 192.0.2.0/25")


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
    enabled = (DEPLOY / "setup.sh").read_text().rpartition("systemctl enable")[2]
    assert all(f"{timer}.timer" in enabled for timer in timers)
    assert "/opv check --connection\n" in (UNITS / "opv-check.service").read_text()
