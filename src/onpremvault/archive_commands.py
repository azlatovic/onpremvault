"""``opv view``, ``opv reindex`` and ``opv gc``.

Exit codes: 0 success, 1 problems found in the archive, 2 the command could not run.
"""

import argparse
import sys
from collections.abc import Callable, Mapping
from datetime import datetime, time
from pathlib import Path

from onpremvault.config import ConfigError, load_storage_config
from onpremvault.storage import Archive, ArchiveError


def parse_time(value: str) -> datetime:
    """Read a local date (meaning the end of that day) or a date with a time."""
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date: {value}") from None
    if len(value) <= len("YYYY-MM-DD"):
        when = datetime.combine(when, time.max)
    return when if when.tzinfo else when.astimezone()


def run_view(env: Mapping[str, str], when: datetime, folder: Path) -> int:
    """Build a view and say which run it shows."""

    def view(archive: Archive) -> list[str]:
        result = archive.view(when, folder)
        print(f"{folder}: {result.items} items from run {result.run_id} (UTC)")
        return result.problems

    return _run(env, view)


def run_reindex(env: Mapping[str, str]) -> int:
    """Rebuild the index."""

    def reindex(archive: Archive) -> list[str]:
        report = archive.reindex()
        print(f"Index rebuilt: {report.runs} runs, {report.items} current items")
        return report.problems

    return _run(env, reindex)


def run_gc(env: Mapping[str, str]) -> int:
    """List unreferenced content."""

    def gc(archive: Archive) -> list[str]:
        report = archive.gc()
        for file in report.files:
            print(file)
        print(f"{len(report.files)} unreferenced files, {report.size} bytes. Nothing was deleted.")
        return []

    return _run(env, gc)


def _run(env: Mapping[str, str], command: Callable[[Archive], list[str]]) -> int:
    try:
        config = load_storage_config(env)
        with Archive.open(
            config.data_dir,
            config.index_dir,
            hardlinks=config.hardlinks,
            retention=config.retention,
        ) as archive:
            problems = command(archive)
    except (ConfigError, ArchiveError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    for problem in problems:
        print(f"PROBLEM: {problem}", file=sys.stderr)
    return 1 if problems else 0
