"""An archive with mail, events, contacts and files, for tests of exports."""

import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from archive_tools import Clock, archive_id, guard, open_archive

from onpremvault.config import StorageConfig
from onpremvault.export.job import Finished, run_export
from onpremvault.export.selection import Selection
from onpremvault.storage import Archive, Item, Retention
from onpremvault.storage.exports import REQUESTED, export_lock, new_export_id, record_export

USER = "user@example.com"


def mail(
    id: str, subject: str = "", *, user: str = "u1", address: str = USER, folder: str = "Inbox",
    received: datetime = datetime(2026, 12, 1, 12, tzinfo=UTC), version: str = "1",
) -> Item:  # fmt: skip
    path = f"mail/{address}/{folder}/{subject or id}.eml"
    return Item(f"mail:{user}:{id}", f"mail:{user}:f", "mail", path, received, version)


def file(id: str, path: str, *, site: str = "s1", version: str = "1", area: str = "sp") -> Item:
    root = {"sp": "sharepoint", "od": "onedrive"}[area]
    when = datetime(2026, 12, 1, tzinfo=UTC)
    return Item(
        f"{area}:d-{site}:{id}", f"{area}:{site}:d", "file", f"{root}/{path}", when, version
    )


class Setup:
    """Runs made by hand: every ``run`` gets the whole state, and what is missing was deleted."""

    def __init__(self, tmp_path: Path) -> None:
        self.data, self.index = tmp_path / "data", tmp_path / "index"
        self.target = tmp_path / "target"
        for folder in (self.data, self.target):
            folder.mkdir()
        self.clock = Clock()
        with self.open():
            pass

    def open(self, **options: Any) -> Archive:  # noqa: ANN401
        return open_archive(self.data, self.index, clock=self.clock, **options)

    @property
    def config(self) -> StorageConfig:
        own = guard(archive_id(self.data))
        return StorageConfig(self.data, self.index, "auto", Retention(), own)

    def run(self, *items: tuple[Item, bytes], days: float = 1, **options: Any) -> str:  # noqa: ANN401
        with self.open(**options) as archive:
            run = archive.begin_run()
            for item, content in items:
                if not run.reuse(item):
                    run.put_item(item, io.BytesIO(content))
            known = {scope for prefix in PREFIXES for scope in run.scopes(prefix)}
            for scope in known | {item.scope for item, _ in items}:
                run.scope_complete(scope)
            run.finish_run()
        self.clock.advance(days=days)
        return run.run_id

    def export(self, selection: Selection, **options: Any) -> Finished:  # noqa: ANN401
        lock = export_lock(self.data)
        lock.acquire()
        try:
            self.id = new_export_id(self.data, self.clock())
            record_export(self.data, self.config.guard, self.id, REQUESTED, self.clock())
            return run_export(
                self.config, self.id, selection, self.target / f"{self.id}.zip",
                title="Test", clock=self.clock, **options,
            )  # fmt: skip
        finally:
            lock.release()

    def files(self, selection: Selection, **options: Any) -> dict[str, bytes]:  # noqa: ANN401
        """Export, check the hash, and return the content without the report."""
        done = self.export(selection, **options)
        assert hashlib.sha256(done.path.read_bytes()).hexdigest() == done.sha256
        with zipfile.ZipFile(done.path) as archive:
            assert archive.testzip() is None
            found = {name: archive.read(name) for name in archive.namelist()}
        self.report = found.pop("export.txt").decode()
        return found


PREFIXES = ("mail:", "calendar:", "calendar-ics:", "contact:", "contact-vcf:", "sp:", "od:")


def steps(data: Path) -> list[str]:
    path = data / ".system/exports.jsonl"
    return (
        [json.loads(line)["op"] for line in path.read_text().splitlines()] if path.exists() else []
    )
