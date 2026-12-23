"""A test setup for whole backups: fake tenant, archive and clock."""

import base64
import json
import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from archive_tools import (
    TENANT,
    Clock,
    dump_index,
    open_archive,
    read_changes,
    read_content,
    read_manifest,
)
from fake_mailbox import FakeTenant

from onpremvault import backup_command
from onpremvault.backup import BackupResult, back_up
from onpremvault.config import MailboxConfig
from onpremvault.graph.client import GraphClient
from onpremvault.storage import Archive, create_archive


class Tokens:
    def get_token(self) -> str:
        return "secret-token"

    def discard_token(self) -> None:
        pass


class Setup:
    """Runs backups of a fake tenant and reads the archive without the storage API."""

    def __init__(self, folder: Path, tenant: FakeTenant) -> None:
        self.data = folder / "data"
        self.data.mkdir()
        self.index = folder / "index"
        self.tenant = tenant
        self.clock = Clock()
        self.features = ["mail"]
        self.mailboxes = MailboxConfig(None)
        self.run_id = ""

    def create(self) -> None:
        """Create the archive and put its ID into the environment."""
        os.environ["OPV_ARCHIVE_ID"] = create_archive(self.data, tenant_id=TENANT)

    def open(self) -> Archive:
        return open_archive(self.data, self.index, clock=self.clock)

    def client(self) -> GraphClient:
        return GraphClient(Tokens(), base_url=self.tenant.server.url, sleep=lambda _: None)

    def back_up(self, **expected: int) -> BackupResult:
        """Run a backup; ``expected`` are the wanted totals, everything not named must be 0."""
        self.tenant.forget_requests()
        with self.open() as archive:
            result = back_up(self.client(), archive, self.mailboxes, self.features)
        self.clock.advance(days=1)
        self.run_id = result.run.run_id
        names = ("added", "changed", "deleted", "errors")
        found = {name: getattr(result.run, name) for name in names if getattr(result.run, name)}
        assert found == expected
        return result

    def manifest(self) -> dict[str, dict[str, Any]]:
        return read_manifest(self.data, self.run_id)

    def paths(self) -> dict[str, str]:
        """Return the content of all current items by path, without the hashes in the names."""
        return {
            re.sub(r"_[0-9a-f]{8}(\.\w+)$", r"\1", entry["path"]): read_content(
                self.data, entry
            ).decode()
            for entry in self.manifest().values()
        }

    def changes(self) -> list[tuple[str, str]]:
        return [(line["op"], line["key"]) for line in read_changes(self.data, self.run_id)]

    def downloads(self) -> list[str]:
        return self.tenant.requests(r"\$value$")

    def stored_files(self) -> int:
        return sum(path.is_file() for path in (self.data / "store").rglob("*"))

    def check_reindex(self) -> None:
        live = dump_index(self.index)
        with self.open() as archive:
            assert archive.reindex().problems == []
        assert dump_index(self.index) == live


# --- the command

ALL = ("Mail.Read", "Calendars.Read", "Contacts.Read", "User.Read.All", "Sites.Read.All")


class RoleTokens(Tokens):
    """Tokens that carry Graph permissions."""

    def __init__(self, *roles: str) -> None:
        claims = base64.urlsafe_b64encode(json.dumps({"roles": roles}).encode()).decode()
        self.token = f"x.{claims}.x"

    def get_token(self) -> str:
        return self.token


def grant(monkeypatch: pytest.MonkeyPatch, *roles: str) -> None:
    monkeypatch.setattr(backup_command, "sign_in", lambda config: RoleTokens(*roles))


@contextmanager
def two_mailboxes() -> Iterator[FakeTenant]:
    """A tenant with two users who have one mail each."""
    tenant = FakeTenant()
    for n, name in enumerate(("ana", "biro")):
        box = tenant.add_mailbox(f"u{n}", f"{name}@example.com")
        box.add_folder(f"in{n}", "Tajna mapa")
        box.add(f"m{n}", f"in{n}", "Tajni predmet", mime=b"x" * 1500)
    with tenant.server:
        yield tenant


@contextmanager
def command_setup(
    folder: Path, tenant: FakeTenant, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Setup]:
    """Set the environment of ``opv`` to a fake tenant and an empty data folder."""
    for name in ("cert.pem", "key.pem"):
        (folder / name).write_text("placeholder")
    settings = {
        "OPV_TENANT_ID": TENANT,
        "OPV_ARCHIVE_ID": "",
        "OPV_CLIENT_ID": "client",
        "OPV_CERT_FILE": str(folder / "cert.pem"),
        "OPV_KEY_FILE": str(folder / "key.pem"),
        "OPV_FEATURES": "",
        "OPV_MAILBOXES": "all",
        "OPV_MAILBOX_EXCLUDE": "",
        "OPV_DATA_DIR": str(folder / "data"),
        "OPV_INDEX_DIR": str(folder / "index"),
        "OPV_HARDLINKS": "",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    grant(monkeypatch, *ALL)
    monkeypatch.setattr(
        backup_command,
        "connect",
        lambda tokens: GraphClient(tokens, base_url=tenant.server.url, sleep=lambda _: None),
    )
    logger = logging.getLogger("onpremvault")
    level = logger.level
    yield Setup(folder, tenant)
    logger.setLevel(level)
