"""A test setup for SharePoint backups."""

from pathlib import Path
from typing import Any

from archive_tools import (
    Clock,
    check_records,
    dump_index,
    open_archive,
    read_changes,
    read_content,
    read_manifest,
)
from backup_tools import Tokens
from fake_sharepoint import FakeSharePoint

from onpremvault.backup import BackupResult, back_up
from onpremvault.config import MailboxConfig, SiteConfig
from onpremvault.graph.client import GraphClient
from onpremvault.storage import Archive


class SharePointSetup:
    """Runs backups of a fake SharePoint and reads the archive without the storage API."""

    def __init__(self, folder: Path, sharepoint: FakeSharePoint) -> None:
        self.data = folder / "data"
        self.data.mkdir()
        self.index = folder / "index"
        self.sharepoint = sharepoint
        self.clock = Clock()
        self.sites: SiteConfig | None = SiteConfig(None)
        self.onedrives: MailboxConfig | None = None
        self.options: dict[str, Any] = {}
        self.run_id = ""

    def open(self) -> Archive:
        return open_archive(self.data, self.index, clock=self.clock, **self.options)

    def client(self) -> GraphClient:
        url = self.sharepoint.server.url
        return GraphClient(Tokens(), base_url=url, sleep=lambda _: None)

    def back_up(self, **expected: int) -> BackupResult:
        """Run a backup and check the totals (what is not named must be 0) and all records."""
        self.sharepoint.forget_requests()
        with self.open() as archive:
            result = back_up(
                self.client(), archive, None, [], self.sites, onedrive_config=self.onedrives
            )
        self.clock.advance(days=1)
        self.run_id = result.run.run_id
        names = ("added", "changed", "deleted", "errors")
        found = {name: getattr(result.run, name) for name in names if getattr(result.run, name)}
        assert found == expected
        check_records(self.data)
        return result

    def manifest(self) -> dict[str, dict[str, Any]]:
        return read_manifest(self.data, self.run_id)

    def entry(self, id: str, drive: str = "d1") -> dict[str, Any]:
        return self.manifest()[f"sp:{drive}:{id}"]

    def files(self) -> dict[str, bytes]:
        """Return the content of all current items by path."""
        return {
            entry["path"].removeprefix("sharepoint/"): read_content(self.data, entry)
            for entry in self.manifest().values()
        }

    def paths(self) -> list[str]:
        return sorted(self.files())

    def changes(self) -> list[dict[str, Any]]:
        return read_changes(self.data, self.run_id)

    def stored_files(self) -> int:
        return sum(path.is_file() for path in (self.data / "store").rglob("*"))

    def check_reindex(self) -> None:
        live = dump_index(self.index)
        with self.open() as archive:
            assert archive.reindex().problems == []
        assert dump_index(self.index) == live
