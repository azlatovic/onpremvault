"""``opv export``, ``opv export-confirm``, and ``opv export-job``, which the worker starts."""

import argparse
import json
import os
import re
import socket
import sqlite3
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from onpremvault.commands import show_progress
from onpremvault.config import ConfigError, StorageConfig, load_storage_config
from onpremvault.export.job import (
    CONTENT,
    PROCESS,
    PROGRESS,
    REQUEST,
    run_export,
    staging_folder,
    write_progress,
)
from onpremvault.export.selection import (
    EVERYTHING,
    FORMATS,
    SOURCES,
    WrongSelection,
    read_selection,
)
from onpremvault.processes import Terminated, process_identity, terminate_like_interrupt
from onpremvault.storage import ArchiveError, NotEnoughSpace, describe_error
from onpremvault.storage.exports import (
    COMPLETED,
    CONFIRMED,
    REQUESTED,
    export_lock,
    new_export_id,
    read_exports,
    record_export,
)
from onpremvault.storage.guard import size_text
from onpremvault.storage.lines import check_right_archive
from onpremvault.storage.names import safe_name

NICE = 15  # backups come first
_HASH = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{64}(?![0-9A-Fa-f])")


def add_parsers(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    export = commands.add_parser(
        "export",
        help="copy mail or files from the archive into one ZIP",
        description="Write a part of the archive as one ZIP into a folder, and record it in the "
        "archive. Nothing in the archive is changed. Exit code: 0 all good, 1 something was left "
        "out because it is damaged, 2 there is no export.",
    )
    export.add_argument("source", choices=tuple(SOURCES))
    export.add_argument(
        "owners",
        nargs="+",
        metavar="name",
        help="mailboxes, sites or users as in the archive; or all",
    )
    export.add_argument(
        "--to", type=Path, required=True, metavar="FOLDER", help="where to write it"
    )
    export.add_argument(
        "--folder", action="append", help="only this folder and those below it; can be repeated"
    )
    export.add_argument(
        "--date", help=f"state at the end of this day (default: today), or '{EVERYTHING}'"
    )
    export.add_argument("--from", dest="first", help="mail and events from this day on")
    export.add_argument("--until", help="mail and events up to this day")
    export.add_argument("--pim", action="store_true", help="also calendars and contacts")
    export.add_argument(
        "--format", choices=FORMATS, default="zip", help="mbox: one per mail folder"
    )
    confirm = commands.add_parser(
        "export-confirm",
        help="confirm that the file of an export has arrived intact",
        description="Read the SHA-256 of the saved file from standard input, for example the "
        "output of sha256sum or Get-FileHash, and record it if it is right.",
    )
    confirm.add_argument("export", help="ID of the export, such as 2027-01-04_0912")
    job = commands.add_parser("export-job")  # for the worker only, so without help
    job.add_argument("export")
    job.add_argument("--lock", type=int, required=True)


def run(env: Mapping[str, str], args: argparse.Namespace) -> int:
    show_progress()
    command: Callable[[StorageConfig, argparse.Namespace], int] = {
        "export": _export,
        "export-confirm": _confirm,
        "export-job": _job,
    }[args.command]
    try:
        config = load_storage_config(env)
        with terminate_like_interrupt():
            return command(config, args)
    except (ConfigError, WrongSelection, ArchiveError, NotEnoughSpace) as error:
        print(f"ERROR: {error}", file=sys.stderr)
    except (OSError, sqlite3.Error) as error:
        print(f"ERROR: {describe_error(error)}", file=sys.stderr)
    except KeyboardInterrupt as error:
        print("Stopped." if isinstance(error, Terminated) else "\nStopped.", file=sys.stderr)
    return 2


def _export(config: StorageConfig, args: argparse.Namespace) -> int:
    selection = read_selection(
        {
            "source": args.source,
            "owners": None if args.owners == ["all"] else args.owners,
            "folders": args.folder,
            "state": args.date or datetime.now().astimezone().date().isoformat(),
            "received": [args.first, args.until],
            "pim": args.pim,
            "format": args.format,
        }
    )
    folder = args.to.resolve()
    if not folder.is_dir():
        raise WrongSelection(f"{args.to} is not a folder")
    data = config.data_dir.resolve()
    if any(folder.is_relative_to(data / name) for name in ("store", "runs", ".system", "exports")):
        raise WrongSelection("The file must not be inside the archive.")
    check_right_archive(config.data_dir, config.guard)
    lock = export_lock(config.data_dir)
    lock.acquire()
    try:
        now = datetime.now(UTC)
        export = new_export_id(config.data_dir, now)
        name = f"{safe_name(socket.gethostname())}_{export}.zip"
        details = {"by": "shell", "selection": selection.to_json()}
        record_export(config.data_dir, config.guard, export, REQUESTED, now, details)
        done = run_export(config, export, selection, folder / name, title=f"OnPremVault {export}")
    finally:
        lock.release()
    print(f"{done.path}: {done.items} items, {size_text(done.size)}")
    print(f"SHA-256: {done.sha256}")
    print(
        f"After copying it elsewhere, confirm it with: sha256sum FILE | opv export-confirm {export}"
    )
    if done.left_out:
        print(f"PROBLEM: {done.left_out} items are left out; see export.txt in it", file=sys.stderr)
    return 1 if done.left_out else 0


def find_hash(text: str) -> str | None:
    """Return the only SHA-256 in a text, also if a narrow window has broken it into lines."""
    found = {match.lower() for match in _HASH.findall(text)}
    if not found:
        found = {match.lower() for match in _HASH.findall(re.sub(r"\s*\n\s*", "", text))}
    return found.pop() if len(found) == 1 else None


def confirm_export(config: StorageConfig, export: str, sha256: str, now: datetime) -> bool | None:
    """Record that somebody has the right file; None if there is no such export.

    Also possible when the file is not there any more: its hash is in the record.
    """
    check_right_archive(config.data_dir, config.guard)
    record = read_exports(config.data_dir).get(export)
    if record is None or COMPLETED not in record.steps:
        return None
    if sha256 != record.steps[COMPLETED]["sha256"]:
        return False
    if CONFIRMED not in record.steps:
        record_export(config.data_dir, config.guard, export, CONFIRMED, now)
    return True


def _confirm(config: StorageConfig, args: argparse.Namespace) -> int:
    sha256 = find_hash(sys.stdin.read(100_000))
    if sha256 is None:
        raise WrongSelection("there is not exactly one SHA-256 in the input")
    result = confirm_export(config, args.export, sha256, datetime.now(UTC))
    if result is None:
        raise WrongSelection(f"there is no complete export {args.export}")
    if not result:
        print("ERROR: the file is not the one that was exported", file=sys.stderr)
        return 1
    print(f"Export {args.export} is confirmed.")
    return 0


def _job(config: StorageConfig, args: argparse.Namespace) -> int:
    """Run what the worker has recorded and prepared; its lock is taken over."""
    lock = export_lock(config.data_dir)
    lock.adopt(args.lock)
    try:
        os.nice(NICE)
        folder = staging_folder(config, args.export)
        process = {"pid": os.getpid(), "process": process_identity(os.getpid())}
        (folder / PROCESS).write_text(json.dumps(process))
        request = json.loads((folder / REQUEST).read_bytes())
        done = run_export(
            config,
            args.export,
            read_selection(request["selection"]),
            folder / CONTENT,
            title=f"OnPremVault {args.export}",
            report=lambda progress: write_progress(folder / PROGRESS, progress),
        )
    finally:
        lock.release()
    print(f"{args.export}: {done.items} items, {size_text(done.size)}, {done.left_out} left out")
    return 0
