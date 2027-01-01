"""The kind of a problem comes from the type of the error, never from its text."""

import errno
import os
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from archive_tools import guard
from backup_tools import ALL, Setup, command_setup, grant, two_mailboxes
from certs import write_certificate

from onpremvault import backup_command, causes
from onpremvault.causes import cause_of, cause_text
from onpremvault.cli import main
from onpremvault.config import ConfigError, MissingPermission
from onpremvault.graph import auth
from onpremvault.graph.auth import (
    AuthError,
    CertificateProblem,
    CertificateTokenSource,
    SignInUnavailable,
    load_certificate,
    with_patience,
)
from onpremvault.graph.client import GraphError
from onpremvault.history import History
from onpremvault.storage import Archive, ArchiveError, DamagedFile, NotEnoughSpace, create_archive
from onpremvault.storage import guard as storage_guard

SECRET = "/data/store/Tajna.eml 11111111-2222-3333-4444-555555555555"


@pytest.mark.parametrize(
    ("error", "cause"),
    [
        (AuthError(SECRET), "sign-in"),
        (CertificateProblem(SECRET), "certificate"),
        (SignInUnavailable(SECRET), "network"),
        (ConfigError(SECRET), "settings"),
        (MissingPermission(SECRET), "permission"),
        (GraphError(SECRET, 401, "x"), "sign-in"),
        (GraphError(SECRET, 403, "x"), "permission"),
        (GraphError(SECRET, 429, "x"), "network"),
        (GraphError(SECRET, 503, "x"), "network"),
        (GraphError(SECRET, 0, "ConnectionError"), "network"),
        (GraphError(SECRET, 400, "x"), "other"),
        (OSError(errno.ENOSPC, SECRET), "disk-full"),
        (OSError(errno.EDQUOT, SECRET), "disk-full"),
        (OSError(errno.EROFS, SECRET), "disk-failed"),
        (OSError(errno.EIO, SECRET), "disk-failed"),
        (OSError(errno.ENOENT, SECRET), "other"),
        (NotEnoughSpace(SECRET), "disk-full"),
        (DamagedFile(SECRET), "archive"),
        (ArchiveError(SECRET), "archive"),
        (sqlite3.OperationalError(SECRET), "index"),
        (KeyError(SECRET), "other"),
    ],
)
def test_types(error: Exception, cause: str) -> None:
    assert cause_of(error) == cause
    assert "Tajna" not in cause_text(cause) and "1111" not in cause_text(cause)


def test_every_cause_has_a_text() -> None:
    codes = {
        value
        for name, value in vars(causes).items()
        if name.isupper() and not name.startswith("_") and isinstance(value, str)
    }
    texts = {cause_text(code) for code in codes}
    assert len(codes) == len(texts) == 15
    assert cause_text("from a newer version") == cause_text(None) == cause_text("other")


# --- errors that really happen


def cause_of_opening(data: Path, archive_id: str, **values: object) -> str:
    with pytest.raises((ArchiveError, OSError)) as caught:
        expected = replace(guard(), **{"archive_id": archive_id, **values})
        with Archive.open(data, data.with_name("index"), guard=expected) as archive:
            archive.check()
    return cause_of(caught.value)


def test_disk_and_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    data.mkdir()
    archive_id = create_archive(data, guard())
    assert cause_of_opening(tmp_path / "gone", archive_id) == "disk-missing"
    assert cause_of_opening(data, archive_id, free_min=1 << 60) == "disk-full"
    assert cause_of_opening(data, archive_id.replace(archive_id[0], "x")) == "wrong-archive"
    assert cause_of_opening(data, archive_id, tenant_id="another") == "wrong-archive"

    mounts = tmp_path / "mountinfo"
    mounts.write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n")
    monkeypatch.setattr(storage_guard, "MOUNTINFO", mounts)
    assert cause_of_opening(data, archive_id, allow_unmounted=False) == "disk-missing"
    (data / ".system/install.json").unlink()
    assert cause_of_opening(data, archive_id) == "wrong-archive"


def test_certificate_and_key(tmp_path: Path) -> None:
    cert_file, key_file = write_certificate(tmp_path, datetime.now(UTC) + timedelta(days=9))
    certificate = load_certificate(cert_file)
    with pytest.raises(CertificateProblem):
        load_certificate(tmp_path / "missing.pem")
    with pytest.raises(CertificateProblem):
        CertificateTokenSource("t", "c", certificate, tmp_path / "missing.pem")


@pytest.mark.parametrize(("days", "kind"), [(9, AuthError), (-1, CertificateProblem)])
def test_refused_with_an_expired_certificate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, days: int, kind: type[AuthError]
) -> None:
    class Refusing:
        def __init__(self, *_: object, **__: object) -> None:
            pass

        def acquire_token_for_client(self, scopes: list[str]) -> dict[str, str]:
            return {"error": "invalid_client", "error_description": "AADSTS"}

    monkeypatch.setattr(auth.msal, "ConfidentialClientApplication", Refusing)
    cert_file, key_file = write_certificate(tmp_path, datetime.now(UTC) + timedelta(days=days))
    source = CertificateTokenSource("t", "c", load_certificate(cert_file), key_file)
    with pytest.raises(AuthError) as caught:
        source.get_token()
    assert type(caught.value) is kind


# --- patience


def test_patience() -> None:
    waited: list[float] = []
    answers: list[Exception | str] = [SignInUnavailable("down"), SignInUnavailable("down"), "ok"]

    def sign_in() -> str:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert with_patience(sign_in, waited.append) == "ok"
    assert waited == [10, 30]
    answers[:] = [SignInUnavailable("down")] * 9
    with pytest.raises(SignInUnavailable):
        with_patience(sign_in, waited.append)
    assert waited == [10, 30, 10, 30, 60]
    answers[:] = [AuthError("refused"), "ok"]  # trying again would not help
    with pytest.raises(AuthError):
        with_patience(sign_in, waited.append)
    assert len(waited) == 5


# --- what a backup records


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:  # type: ignore[misc]
    monkeypatch.setattr(auth, "PAUSES", (0, 0))
    with two_mailboxes() as tenant, command_setup(tmp_path, tenant, monkeypatch) as setup:
        setup.create()
        yield setup


def recorded() -> tuple[str, str | None, str | None]:
    """Return outcome and cause of the last attempt, and the cause of the last sign-in."""
    history = History(Path(os.environ["OPV_STATE_DIR"]))
    attempt, sign_in = history.attempts(limit=1)[0], history.sign_in()
    return attempt.outcome, attempt.cause, sign_in.cause if sign_in else "none"


def test_backup_records_the_cause(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPV_MAILBOXES", "")
    assert main(["backup"]) == 2
    assert recorded() == ("failed", "settings", "none")
    monkeypatch.setenv("OPV_MAILBOXES", "all")
    assert main(["backup"]) == 0
    assert recorded() == ("ok", None, None)

    calls = []

    errors: list[AuthError] = []

    def fail(config: object) -> None:
        calls.append(1)
        raise errors[-1]

    for error, cause, tries in (
        (AuthError("no"), "sign-in", 1),
        (CertificateProblem("no"), "certificate", 1),
        (SignInUnavailable("no"), "network", 3),
    ):
        calls.clear()
        errors.append(error)
        monkeypatch.setattr(backup_command, "sign_in", fail)
        assert main(["backup"]) == 2
        assert (recorded(), len(calls)) == (("failed", cause, cause), tries)

    grant(monkeypatch, *(role for role in ALL if role != "Contacts.Read"))
    assert main(["backup"]) == 1
    assert recorded() == ("problem", "permission", "permission")
    grant(monkeypatch, *(role for role in ALL if role != "User.Read.All"))
    assert main(["backup"]) == 2
    assert recorded() == ("failed", "permission", "permission")
    monkeypatch.setenv("OPV_FEATURES", "mail")
    assert main(["backup"]) == 2
    assert recorded() == ("failed", "settings", None)  # nobody asked for 'users'
