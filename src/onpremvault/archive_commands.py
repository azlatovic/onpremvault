"""``opv init``, ``opv view``, ``opv reindex`` and ``opv gc``.

Exit codes: 0 success, 1 problems found in the archive, 2 the command could not run.
"""

import argparse
import sqlite3
import sys
from collections.abc import Callable, Mapping
from datetime import datetime, time
from pathlib import Path

from onpremvault.commands import show_progress
from onpremvault.config import ConfigError, load_storage_config
from onpremvault.storage import Archive, ArchiveError, create_archive, describe_error


def parse_time(value: str) -> datetime:
    """Read a local date (meaning the end of that day) or a date with a time."""
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date: {value}") from None
    if len(value) <= len("YYYY-MM-DD"):
        when = datetime.combine(when, time.max)
    return when if when.tzinfo else when.astimezone()


def run_init(env: Mapping[str, str], *, existing: bool = False) -> int:
    """Create an archive, or give an existing one an ID, and print the setting for it."""
    show_progress()
    try:
        config = load_storage_config(env)
        if not config.guard.tenant_id:
            raise ConfigError("OPV_TENANT_ID is not set")
        archive_id = create_archive(
            config.data_dir,
            config.guard,
            client_id=env.get("OPV_CLIENT_ID", "").strip() or None,
            existing=existing,
        )
    except (ConfigError, ArchiveError, OSError, sqlite3.Error) as error:
        print(f"ERROR: {describe_error(error)}", file=sys.stderr)
        return 2
    print(f"{config.data_dir}: {'archive ID added' if existing else 'archive created'}.")
    print("Put this line into .env, replacing any other OPV_ARCHIVE_ID, and load the file again:")
    print(f"OPV_ARCHIVE_ID={archive_id}")
    return 0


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


def run_gc(env: Mapping[str, str], *, delete: bool = False, yes: bool = False) -> int:
    """List unreferenced content; with ``delete`` also remove it, after a question."""

    def gc(archive: Archive) -> list[str]:
        report = archive.gc(to_delete=delete)
        for file in report.files:
            print(_printable(file))
        for file in report.kept:
            print(f"kept: {_printable(file)}")
        found = f"{len(report.files)} unreferenced files, {report.size} bytes."
        if not delete or not report.files:
            print(f"{found} Nothing was deleted.")
            return []
        print(found)
        # The archive is not locked here, so an open question cannot block a backup.
        if not yes and not _confirmed("Delete these files permanently? [y/N] "):
            print("Nothing was deleted.")
            return []
        result = archive.delete_garbage(report)
        print(f"{len(result.files)} files, {result.size} bytes deleted. Log: {result.log}")
        return []

    return _run(env, gc)


def _confirmed(question: str) -> bool:
    if not sys.stdin.isatty():
        raise ArchiveError("cannot ask for confirmation without a terminal; use --yes")
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:
        print()
        return False


def _printable(path: str) -> str:
    """Escape the bytes of a file name that are not valid UTF-8."""
    return path.encode(errors="backslashreplace").decode()


def _run(env: Mapping[str, str], command: Callable[[Archive], list[str]]) -> int:
    show_progress()
    try:
        config = load_storage_config(env)
        with Archive.open(
            config.data_dir,
            config.index_dir,
            guard=config.guard,
            hardlinks=config.hardlinks,
            retention=config.retention,
        ) as archive:
            problems = command(archive)
    except (ConfigError, ArchiveError, OSError, sqlite3.Error) as error:
        print(f"ERROR: {describe_error(error)}", file=sys.stderr)
        return 2
    for problem in problems:
        print(f"PROBLEM: {problem}", file=sys.stderr)
    return 1 if problems else 0
