"""Finding content that nothing refers to. This module only reports; it deletes nothing."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from onpremvault.storage.format import (
    CHANGES,
    MANIFEST,
    Entry,
    is_finished,
    list_runs,
    read_changes,
    read_manifest,
    read_run_info,
)
from onpremvault.storage.names import TEMP_PREFIX
from onpremvault.storage.run import find_content


@dataclass
class GarbageReport:
    """Files in ``store/`` that no manifest and no change list refers to."""

    files: list[str] = field(default_factory=list)
    size: int = 0


def find_garbage(data: Path) -> GarbageReport:
    """Compare ``store/`` with every reference; fails if any of them cannot be read."""
    store = data / "store"
    # Without regard to case: on some network shares the name on disk may differ in case.
    referenced = {
        find_content(store, entry).relative_to(store).as_posix().casefold()
        for entry in _all_references(data / "runs")
    }
    report = GarbageReport()
    for folder, _, files in store.walk():
        for name in files:
            path = (folder / name).relative_to(store).as_posix()
            if name.startswith(TEMP_PREFIX) or path.casefold() in referenced:
                continue
            report.files.append(path)
            report.size += (folder / name).stat().st_size
    report.files.sort()
    return report


def _all_references(runs: Path) -> Iterator[Entry]:
    for run_id in list_runs(runs):
        folder = runs / run_id
        info = read_run_info(folder) if is_finished(folder) else None
        if info or (folder / CHANGES).exists():
            for change in read_changes(folder, info, strict=True):
                if change.entry:
                    yield change.entry
        if (folder / MANIFEST).exists() and info:
            yield from read_manifest(folder)
