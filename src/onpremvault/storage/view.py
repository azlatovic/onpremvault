"""Building a normal folder with the state of an earlier run."""

import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from onpremvault.storage.disk import FOLDER_MODE
from onpremvault.storage.errors import ArchiveError
from onpremvault.storage.format import (
    MANIFEST,
    Entry,
    is_finished,
    list_runs,
    read_manifest,
    read_run_info,
)
from onpremvault.storage.names import key_suffix, with_suffix
from onpremvault.storage.run import find_content


@dataclass
class ViewResult:
    """What a view contains. ``problems`` lists content that could not be shown."""

    run_id: str
    items: int = 0
    problems: list[str] = field(default_factory=list)


def find_run(data: Path, when: datetime) -> str:
    """Return the newest run with a manifest that started at or before ``when``."""
    for run_id in reversed(list_runs(data / "runs")):
        folder = data / "runs" / run_id
        if not is_finished(folder) or not (folder / MANIFEST).exists():
            continue
        if read_run_info(folder).started_at <= when:
            return run_id
    raise ArchiveError("there is no run with a full manifest at or before that time")


def build_view(data: Path, when: datetime, target: Path, *, links: bool) -> ViewResult:
    """Fill ``target`` with hardlinks or copies of everything that existed at ``when``."""
    run_id = find_run(data, when)
    target = target.absolute()
    if target.resolve().is_relative_to(data.resolve() / "store") or target.resolve().is_relative_to(
        data.resolve() / "runs"
    ):
        raise ArchiveError("the view must be outside store/ and runs/")
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ArchiveError(f"{target} is not an empty folder")

    # Read twice instead of keeping the whole manifest in memory; this also checks it first.
    manifest = data / "runs" / run_id
    folders = {
        parent.casefold() for entry in read_manifest(manifest) for parent in _parents(entry.path)
    }
    target.mkdir(FOLDER_MODE, parents=True, exist_ok=True)
    result = ViewResult(run_id)
    used: set[str] = set()
    for entry in read_manifest(manifest):
        path = entry.path
        if path.casefold() in used or path.casefold() in folders:
            path = with_suffix(path, key_suffix(entry.key))
        used.add(path.casefold())
        destination = target / path
        destination.parent.mkdir(FOLDER_MODE, parents=True, exist_ok=True)
        if problem := _materialise(data / "store", entry, destination, links):
            result.problems.append(f"{entry.path}: {problem}")
        else:
            result.items += 1
    return result


def _parents(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:n]) for n in range(1, len(parts))]


def _materialise(store: Path, entry: Entry, target: Path, links: bool) -> str | None:
    """Create one file of the view; return a description if that is impossible."""
    for _ in range(2):  # a running backup may move the file between finding and using it
        source = find_content(store, entry)
        try:
            if source.stat().st_size != entry.size:
                continue
            if links:
                try:
                    os.link(source, target)
                    return None
                except FileNotFoundError:
                    raise
                except OSError:
                    pass
            shutil.copyfile(source, target)
            shutil.copystat(source, target)
            target.chmod(0o640)
            return None
        except (FileNotFoundError, NotADirectoryError):
            continue
    return "content is missing or has the wrong size"
