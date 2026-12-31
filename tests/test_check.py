"""``opv check`` with sign-in replaced by a stub."""

import base64
import errno
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from archive_tools import guard, read_tree
from certs import write_certificate

from onpremvault import check
from onpremvault.cli import main
from onpremvault.features import DEFAULT_FEATURES
from onpremvault.graph import auth
from onpremvault.graph.auth import AuthError, SignInUnavailable
from onpremvault.graph.permissions import is_read_only
from onpremvault.history import History
from onpremvault.storage import create_archive
from onpremvault.storage import guard as storage_guard
from onpremvault.storage.disk import Disk

ALL_FIVE = [feature.permission for feature in DEFAULT_FEATURES]


class Setup:
    """The environment ``opv check`` runs in."""

    def __init__(self, directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.directory = directory
        self.monkeypatch = monkeypatch
        self.roles = list(ALL_FIVE)
        self.error: AuthError | None = None
        monkeypatch.setenv("OPV_TENANT_ID", "tenant")
        monkeypatch.setenv("OPV_CLIENT_ID", "client")
        monkeypatch.delenv("OPV_FEATURES", raising=False)
        self.data = directory / "data"
        self.data.mkdir()
        monkeypatch.setenv("OPV_DATA_DIR", str(self.data))
        monkeypatch.setenv("OPV_INDEX_DIR", str(directory / "index"))
        monkeypatch.setenv("OPV_ARCHIVE_ID", create_archive(self.data, guard()))
        # Not the filesystem of the machine that runs the tests.
        self.mount("xfs")
        self.certificate_expires_in(timedelta(days=365))

    def certificate_expires_in(self, period: timedelta) -> None:
        cert_file, key_file = write_certificate(self.directory, datetime.now(UTC) + period)
        self.monkeypatch.setenv("OPV_CERT_FILE", str(cert_file))
        self.monkeypatch.setenv("OPV_KEY_FILE", str(key_file))

    def mount(self, filesystem: str) -> None:
        mountinfo = self.directory / "mountinfo"
        mountinfo.write_text(f"1 0 8:1 / {self.data} rw - {filesystem} /dev/sdb1 rw\n")
        self.monkeypatch.setattr(storage_guard, "MOUNTINFO", mountinfo)

    def token(self) -> str:
        if self.error:
            raise self.error
        claims = json.dumps({"roles": self.roles}).encode()
        return f"header.{base64.urlsafe_b64encode(claims).decode()}.signature"


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    result = Setup(tmp_path, monkeypatch)

    class StubTokenSource:
        def __init__(self, *args: object) -> None:
            pass

        def get_token(self) -> str:
            return result.token()

    monkeypatch.setattr(check, "CertificateTokenSource", StubTokenSource)
    return result


def test_all_permissions_granted(setup: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check"]) == 0

    output = capsys.readouterr().out
    expires = datetime.now(UTC) + timedelta(days=365)
    assert f"expires {expires:%Y-%m-%d}" in output
    assert "5 of 5 permissions granted" in output
    assert "WARNING" not in output
    assert "todo" not in output
    assert "sizing" not in output


def test_missing_permission(setup: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    setup.roles.remove("Contacts.Read")

    assert main(["check"]) == 1

    output = capsys.readouterr().out
    assert "4 of 5 permissions granted" in output
    assert "these features will be skipped: contacts" in output


def test_only_enabled_features_are_checked(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OPV_FEATURES", "mail,todo,sizing")
    setup.roles = ["Mail.Read", "Tasks.Read.All", "Reports.Read.All"]

    assert main(["check"]) == 0
    assert "3 of 3 permissions granted" in capsys.readouterr().out


def test_unneeded_permissions_are_reported(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    setup.roles += ["Mail.ReadWrite", "Files.Read.All"]

    assert main(["check"]) == 0

    output = capsys.readouterr().out
    assert "Mail.ReadWrite is not a read-only permission" in output
    assert "Files.Read.All is granted but no enabled feature needs it" in output


def test_write_permission_does_not_replace_the_read_one(setup: Setup) -> None:
    setup.roles[setup.roles.index("Mail.Read")] = "Mail.ReadWrite"

    assert main(["check"]) == 1


@pytest.mark.parametrize(
    ("days", "code", "warning"),
    [
        (31, 0, None),
        (29, 1, "the certificate expires in 28 days"),
        (-1, 1, "the certificate has expired"),
    ],
)
def test_certificate_expiry(
    setup: Setup,
    capsys: pytest.CaptureFixture[str],
    days: int,
    code: int,
    warning: str | None,
) -> None:
    setup.certificate_expires_in(timedelta(days=days))

    assert main(["check"]) == code

    output = capsys.readouterr().out
    assert warning in output if warning else "WARNING" not in output


def test_configuration_error(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("OPV_CLIENT_ID")

    assert main(["check"]) == 2
    assert "OPV_CLIENT_ID is not set" in capsys.readouterr().err


def test_sign_in_error(setup: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    setup.error = AuthError("Sign-in failed: invalid_client")

    assert main(["check"]) == 2

    output = capsys.readouterr()
    assert "Certificate: expires" in output.out
    assert "Sign-in failed: invalid_client" in output.err


@pytest.mark.parametrize(
    ("permission", "expected"),
    [
        ("Mail.Read", True),
        ("Sites.Read.All", True),
        ("Mail.ReadBasic.All", True),
        ("Mail.ReadWrite", False),
        ("Mail.Send", False),
        ("Sites.FullControl.All", False),
        ("full_access_as_app", False),
    ],
)
def test_is_read_only(permission: str, expected: bool) -> None:
    assert is_read_only(permission) is expected


# --- storage


def test_connection_only(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    """The regular check never touches the disk, not even a missing one."""
    before = read_tree(setup.data)
    history = History(Path(os.environ["OPV_STATE_DIR"]))

    def cause() -> str | None:
        sign_in = history.sign_in()
        assert sign_in
        return sign_in.cause

    assert main(["check", "--connection"]) == 0
    assert read_tree(setup.data) == before and "free" not in history.system().values
    assert cause() is None
    monkeypatch.setenv("OPV_DATA_DIR", str(setup.directory / "gone"))
    setup.roles.remove("Mail.Read")
    assert main(["check", "--connection"]) == 1
    assert cause() == "permission"

    waited: list[float] = []
    monkeypatch.setattr(auth.time, "sleep", waited.append)
    monkeypatch.setattr(auth, "PAUSES", (0, 0))
    setup.error = AuthError("refused")
    assert main(["check", "--connection"]) == 2
    assert (cause(), waited) == ("sign-in", [])
    setup.error = SignInUnavailable("down")
    assert main(["check", "--connection"]) == 2
    assert cause() == "network"


def test_storage(setup: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    before = read_tree(setup.data)
    assert main(["check"]) == 0

    output = capsys.readouterr().out
    assert f"xfs mounted at {setup.data}" in output
    assert "Write test  OK" in output
    assert "Hardlinks   supported" in output
    assert "5 of 5 permissions granted" in output
    assert read_tree(setup.data) == before


@pytest.mark.parametrize("filesystem", ["nfs4", "cifs"])
def test_network_filesystem_is_only_a_warning(
    setup: Setup, capsys: pytest.CaptureFixture[str], filesystem: str
) -> None:
    setup.mount(filesystem)
    assert main(["check"]) == 0
    assert f"network filesystem ({filesystem})" in capsys.readouterr().out


def test_no_hardlinks(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(self: Disk, source: Path, target: Path) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(Disk, "link", refuse)
    assert main(["check"]) == 0
    assert "Hardlinks   not supported" in capsys.readouterr().out


@pytest.mark.parametrize(("free", "code"), [(60, 0), (40, 1), (5, 2)])
def test_free_space(
    setup: Setup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    free: int,
    code: int,
) -> None:
    monkeypatch.setenv("OPV_FREE_WARN", "")  # the defaults: 50G and 10G
    monkeypatch.setenv("OPV_FREE_MIN", "")
    monkeypatch.setattr(Disk, "free_space", lambda self, path: free << 30)
    assert main(["check"]) == code
    captured = capsys.readouterr()
    assert ("only" in captured.out + captured.err) == (code > 0)


@pytest.mark.parametrize(
    "problem",
    ["unmounted", "no marker", "wrong ID", "no ID", "tenant", "no settings", "EIO", "gone"],
)
def test_storage_problem_does_not_hide_the_rest(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], problem: str
) -> None:
    def fail(self: Disk, path: Path) -> bytes:
        raise OSError(errno.EIO, "Input/output error", str(path))

    if problem == "unmounted":
        monkeypatch.setenv("OPV_ALLOW_UNMOUNTED", "")
        storage_guard.MOUNTINFO.write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n")
    elif problem == "no marker":
        (setup.data / ".system/install.json").unlink()
    elif problem == "wrong ID":
        monkeypatch.setenv("OPV_ARCHIVE_ID", "other")
    elif problem == "no ID":
        monkeypatch.delenv("OPV_ARCHIVE_ID")
    elif problem == "tenant":
        monkeypatch.setenv("OPV_TENANT_ID", "other")
    elif problem == "no settings":
        monkeypatch.delenv("OPV_DATA_DIR")
    elif problem == "EIO":
        monkeypatch.setattr(Disk, "read", fail)
    else:
        setup.data.rename(setup.data.with_name("moved"))

    assert main(["check"]) == 2

    captured = capsys.readouterr()
    assert "ERROR" in captured.err
    assert "5 of 5 permissions granted" in captured.out
    assert "Write test" not in captured.out


def test_connection_problem_does_not_hide_the_storage(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    setup.error = AuthError("Sign-in failed")
    assert main(["check"]) == 2
    assert "Write test  OK" in capsys.readouterr().out
