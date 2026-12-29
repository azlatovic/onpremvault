"""``.system/``: what is needed to set up the installation again. Never secrets."""

import gzip
import json
from collections.abc import Iterator, Mapping
from pathlib import Path

from onpremvault import __version__
from onpremvault.storage.disk import WRITABLE, Disk
from onpremvault.storage.errors import ArchiveError, raise_if_unreadable
from onpremvault.storage.format import FORMAT, RUN_FILE, is_finished, list_runs
from onpremvault.storage.guard import INSTALL_FILE, Guard
from onpremvault.storage.index import Index

COPY = ".sqlite.gz"
COPIES = 7  # of the index, and of the history of backups
SETTINGS_FILE = Path(".system", "config", "settings.json")

# Only these settings are ever written to the data disk. Never add a secret, or the path of one.
SAVED_SETTINGS = (
    "OPV_TENANT_ID",
    "OPV_CLIENT_ID",
    "OPV_FEATURES",
    "OPV_MAILBOXES",
    "OPV_MAILBOX_EXCLUDE",
    "OPV_SITES",
    "OPV_SITE_EXCLUDE",
    "OPV_HARDLINKS",
    "OPV_KEEP_DAILY",
    "OPV_KEEP_WEEKLY",
    "OPV_KEEP_MONTHLY",
)


# The same for the mail server: no password, and no path of the file with the password.
MAIL_FILE = Path(".system", "config", "smtp.json")
SAVED_MAIL = ("host", "port", "tls", "user", "sender", "recipients")


def check_format(data: Path) -> None:
    """Refuse an archive of another format version; an empty folder is fine."""
    found = _recorded_format(data)
    if found is None or found == FORMAT:
        return
    if found > FORMAT:
        raise ArchiveError(
            f"{data} has storage format {found}, but this version of opv uses format {FORMAT}. "
            "Use a newer version of opv."
        )
    raise ArchiveError(
        f"{data} has storage format {found}, but this version of opv uses format {FORMAT}. "
        f"Format {found} was used only during development and cannot be converted. Either set "
        "OPV_DATA_DIR and OPV_INDEX_DIR to new empty folders and keep the old archive, or empty "
        "both OPV_DATA_DIR and OPV_INDEX_DIR. Then run 'opv init' and 'opv backup', which "
        "downloads everything again."
    )


def _recorded_format(data: Path) -> int | None:
    """Return the format version of an archive, or None if there is no archive yet."""
    runs = data / "runs"
    run_ids = list_runs(runs)
    finished = [runs / run_id / RUN_FILE for run_id in run_ids if is_finished(runs / run_id)]
    for path in (data / INSTALL_FILE, *reversed(finished)):
        try:
            return int(json.loads(path.read_bytes())["format"])
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise_if_unreadable(error)
            continue  # damaged or missing; another file tells it too
    # Since format 2, install.json is older than any run. Before, it came after the first one.
    return 1 if run_ids and not finished else None


def save_settings(
    disk: Disk,
    data: Path,
    settings: Mapping[str, str],
    guard: Guard,
    mail: Mapping[str, object] | None = None,
) -> None:
    """Bring ``install.json`` and the files in ``config/`` up to date.

    ``mail`` are the settings of the mail server, empty if there are none. None means that they
    are not known; then the saved ones stay.
    """
    saved = {name: settings[name] for name in SAVED_SETTINGS if settings.get(name)}
    install = {
        "format": FORMAT,
        "tool": __version__,
        "tenant_id": guard.tenant_id,
        "client_id": saved.get("OPV_CLIENT_ID"),
        "archive_id": guard.archive_id,
    }
    write_json(disk, data, INSTALL_FILE, install)
    write_json(disk, data, SETTINGS_FILE, saved)
    if mail or (mail is not None and (data / MAIL_FILE).exists()):
        write_json(disk, data, MAIL_FILE, {name: mail[name] for name in SAVED_MAIL if name in mail})


def back_up_index(disk: Disk, data: Path, index: Index, run_id: str) -> None:
    """Save a compressed copy of the index and remove all but the newest copies."""
    # SQLite works on the local disk only; the data disk may be a network filesystem.
    local = index.path.with_name("backup.tmp")
    try:
        local.unlink(missing_ok=True)
        index.backup(local)
        save_copy(disk, data, "index", local, run_id)
    finally:
        local.unlink(missing_ok=True)


def save_copy(disk: Disk, data: Path, name: str, source: Path, run_id: str) -> None:
    """Save a compressed SQLite file in ``.system/<name>/`` and keep only the newest copies."""
    folder = data / ".system" / name
    disk.make_folder(folder, data)
    target = folder / f"{name}-{run_id}{COPY}"
    disk.write_atomic(target, _compressed(source), mode=WRITABLE, replace=True)
    # Without the ending: "..._0130.sqlite.gz" would sort after "..._0130-02.sqlite.gz".
    copies = sorted(path.name.removesuffix(COPY) for path in folder.glob(f"{name}-*{COPY}"))
    for old in copies[:-COPIES]:
        disk.unlink(folder / (old + COPY))


def write_json(disk: Disk, root: Path, name: Path, data: Mapping[str, object]) -> None:
    """Write a file in ``.system/``, unless it has this content already."""
    path = root / name
    disk.make_folder(path.parent, root)
    content = json.dumps(data, indent=2, ensure_ascii=False).encode() + b"\n"
    if not path.exists() or path.read_bytes() != content:
        disk.write_atomic(path, [content], mode=WRITABLE, replace=True)


def _compressed(path: Path) -> Iterator[bytes]:
    """Yield gzip members; together they are one valid gzip file."""
    with path.open("rb") as file:
        while chunk := file.read(8 << 20):
            yield gzip.compress(chunk, 6)
