"""``opv check`` with sign-in replaced by a stub."""

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from certs import write_certificate

from onpremvault import check
from onpremvault.cli import main
from onpremvault.features import DEFAULT_FEATURES
from onpremvault.graph.auth import AuthError
from onpremvault.graph.permissions import is_read_only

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
        self.certificate_expires_in(timedelta(days=365))

    def certificate_expires_in(self, period: timedelta) -> None:
        cert_file, key_file = write_certificate(self.directory, datetime.now(UTC) + period)
        self.monkeypatch.setenv("OPV_CERT_FILE", str(cert_file))
        self.monkeypatch.setenv("OPV_KEY_FILE", str(key_file))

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
