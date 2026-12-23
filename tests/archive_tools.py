"""Helpers for storage tests. They read the archive's files directly, not through the API."""

import gzip
import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from onpremvault.storage import Archive, Guard, create_archive

TENANT = "tenant"
START = datetime(2026, 12, 22, 0, 30, tzinfo=UTC)


class Clock:
    """A clock that moves only when told to."""

    def __init__(self, now: datetime = START) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def open_archive(data: Path, index: Path, **options: Any) -> Archive:  # noqa: ANN401
    """Open the archive in ``data`` with its own ID; create one if the folder is empty."""
    if not any(data.iterdir()):
        create_archive(data, guard())
    return Archive.open(data, index, guard=guard(archive_id(data)), **options)


def guard(archive_id: str | None = None) -> Guard:
    """Expect an archive of the test tenant, on any disk."""
    return Guard(archive_id, TENANT, allow_unmounted=True, free_warn=0, free_min=0)


def archive_id(data: Path) -> str | None:
    """Return the recorded ID, or None."""
    try:
        return json.loads((data / ".system/install.json").read_text()).get("archive_id")
    except (OSError, ValueError):
        return None


def read_manifest(data: Path, run_id: str) -> dict[str, dict[str, Any]]:
    """Return the items of a manifest by key."""
    with gzip.open(data / "runs" / run_id / "manifest.jsonl.gz", "rt", encoding="utf-8") as file:
        header, *items = [json.loads(line) for line in file]
    assert header["run"] == run_id
    assert header["items"] == len(items)
    return {item["key"]: item for item in items}


def read_changes(data: Path, run_id: str) -> list[dict[str, Any]]:
    """Return the complete lines of a change list."""
    text = (data / "runs" / run_id / "changes.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines(keepends=True) if line.endswith("\n")]


def content_path(data: Path, entry: dict[str, Any]) -> Path:
    """Find the content of a manifest or change line: always at ``store`` (ADR 0001)."""
    return data / "store" / entry["store"]


def read_content(data: Path, entry: dict[str, Any]) -> bytes:
    """Return the content of a manifest or change line, checked against its hash."""
    content = content_path(data, entry).read_bytes()
    assert hashlib.sha256(content).hexdigest() == entry["sha256"]
    assert entry["op"] == "deleted" if "size" not in entry else len(content) == entry["size"]
    return content


def check_records(data: Path) -> dict[str, str]:
    """Check that every ``store`` path in every record exists and has the recorded hash.

    Covers all complete lines of all change lists (also of unfinished runs, and deletions) and
    all manifests. Returns the hash by path.
    """
    found: dict[str, str] = {}
    for run in sorted((data / "runs").iterdir()):
        records = read_changes(data, run.name) if (run / "changes.jsonl").exists() else []
        if (run / "manifest.jsonl.gz").exists():
            records += read_manifest(data, run.name).values()
        for record in records:
            assert "version_store" not in record
            read_content(data, record)
            assert found.setdefault(record["store"], record["sha256"]) == record["sha256"]
            assert content_path(data, record).stat().st_mode & 0o777 == 0o444
    return found


def read_tree(root: Path) -> dict[str, bytes]:
    """Return every file below ``root`` with its content."""
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def stored_contents(data: Path) -> set[bytes]:
    """Return the distinct contents in ``store/``, wherever they are."""
    return set(read_tree(data / "store").values())


def dump_index(index: Path) -> dict[str, list[tuple[Any, ...]]]:
    """Return the state in the index that must be the same after a reindex."""
    with sqlite3.connect(index / "index.sqlite") as db:
        return {
            table: sorted(db.execute(f"SELECT * FROM {table}").fetchall(), key=repr)
            for table in ("items", "runs")
        }


def index_rows(index: Path, key: str) -> list[tuple[str, str, str | None]]:
    """Return (sha256, valid_from_run, valid_to_run) of every row for ``key``, oldest first."""
    with sqlite3.connect(index / "index.sqlite") as db:
        return db.execute(
            "SELECT sha256, valid_from_run, valid_to_run FROM items WHERE key = ? "
            "ORDER BY valid_from_run",
            (key,),
        ).fetchall()
