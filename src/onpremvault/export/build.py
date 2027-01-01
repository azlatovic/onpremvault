"""Writing the one file of an export: a ZIP with the items, or with an MBOX for each folder."""

import hashlib
import io
import logging
import zipfile
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from itertools import groupby
from pathlib import Path
from typing import IO, BinaryIO

from onpremvault.export.plan import Plan, Planned
from onpremvault.export.selection import Selection
from onpremvault.storage import ArchiveError
from onpremvault.storage.names import key_suffix
from onpremvault.text import parse_time

log = logging.getLogger(__name__)

CHUNK = 1 << 20
IN_MEMORY = 16 << 20  # a file up to this size is read only once
LARGE = 1 << 31  # from here on, the sizes need ZIP64
# The fastest level: most of a mail are attachments as text, and more effort hardly helps there.
LEVEL = 1
TEXTS = (".eml", ".ics", ".vcf", ".json", ".txt", ".csv", ".htm", ".html", ".xml", ".mbox")
REPORT = "export.txt"


@dataclass
class Result:
    items: int = 0
    left_out: list[str] = field(default_factory=list)


class Unreadable(Exception):
    """Content that is missing or damaged, found before anything of it was written."""


def build(
    target: BinaryIO,
    store: Path,
    plan: Plan,
    selection: Selection,
    title: str,
    progress: Callable[[int, int], None],
) -> Result:
    """Write the export. ``progress`` gets the number of items and bytes read; it can raise."""
    result = Result()
    size = 0

    def done(file: Planned, number: int, problem: str | None) -> None:
        nonlocal size
        size += file.size
        if problem is None:
            plan.set_done(number)
            result.items += 1
        else:
            log.warning("%s: left out of the export: %s", file.key, problem)
            result.left_out.append(f"{file.path}: {problem}")
        progress(result.items + len(result.left_out), size)

    def advance(read: int) -> None:
        progress(result.items + len(result.left_out), size + read)

    with zipfile.ZipFile(target, "w", allowZip64=True) as archive:
        names: set[str] = set()
        for folder, files in groupby(plan.files(), key=lambda each: each[1]):
            mails = []
            for number, _, file in files:
                if selection.format == "mbox" and file.kind == "mail":
                    mails.append((number, file))
                else:
                    done(file, number, _add_file(archive, store, file, advance))
            if mails:
                _add_mbox(archive, store, _free_name(folder, names), mails, done, advance)
        archive.writestr(
            _info(REPORT, datetime.now().astimezone()), _report(title, plan, selection, result)
        )
    return result


def _free_name(folder: str, used: set[str]) -> str:
    """Return the name of an MBOX; folders can differ only in case."""
    name = f"{folder}.mbox"
    if name.casefold() in used:
        name = f"{folder}~{key_suffix(folder)}.mbox"
    used.add(name.casefold())
    return name


def _add_file(
    archive: zipfile.ZipFile, store: Path, file: Planned, advance: Callable[[int], None]
) -> str | None:
    """Add one item; return why that is not possible."""
    try:
        content = _open_checked(store, file)
    except Unreadable as error:
        return str(error)
    with closing(content):
        info = _info(file.path, parse_time(file.modified))
        with archive.open(info, "w", force_zip64=file.size >= LARGE) as target:
            for chunk in _checked_again(content, file, advance):
                target.write(chunk)
    return None


def _add_mbox(
    archive: zipfile.ZipFile,
    store: Path,
    name: str,
    mails: list[tuple[int, Planned]],
    done: Callable[[Planned, int, str | None], None],
    advance: Callable[[int], None],
) -> None:
    newest = parse_time(mails[-1][1].modified)
    with archive.open(_info(name, newest), "w", force_zip64=True) as target:
        for number, file in mails:
            try:
                content = _open_checked(store, file)
            except Unreadable as error:
                done(file, number, str(error))
                continue
            with closing(content):
                received = parse_time(file.modified)
                target.write(f"From MAILER-DAEMON {received:%a %b %d %H:%M:%S %Y}\n".encode())
                write_mboxrd(target, _checked_again(content, file, advance))
            done(file, number, None)


def write_mboxrd(target: IO[bytes], chunks: Iterator[bytes]) -> None:
    """Write one message: lines like ``>>From `` get one more ``>``, which readers remove.

    Ends with an empty line. A message without a line break at its end gets one.
    """
    start = b""  # of a line that can still become one of those
    at_start, ended = True, True
    for chunk in chunks:
        lines = (start + chunk).split(b"\n")
        start = b""
        out = []
        for number, line in enumerate(lines):
            last = number == len(lines) - 1
            if last and (not line or (at_start and b"From ".startswith(line.lstrip(b">")))):
                start = line  # the rest of it comes with the next chunk
                break
            out.append(_quoted(line) if at_start else line)
            if not last:
                out.append(b"\n")
            at_start = not last
        target.write(b"".join(out))
        ended = at_start
    if start:
        target.write(_quoted(start))
        ended = False
    target.write(b"\n" if ended else b"\n\n")


def _quoted(line: bytes) -> bytes:
    return b">" + line if line.lstrip(b">").startswith(b"From ") else line


def _open_checked(store: Path, file: Planned) -> BinaryIO:
    """Open content whose hash is right. Raises ``Unreadable``."""
    try:
        source = (store / file.store).open("rb")
    except OSError as error:
        raise Unreadable(f"the content cannot be opened ({error.strerror})") from error
    try:
        if file.size <= IN_MEMORY:
            with source:
                content = source.read(file.size + 1)
            if hashlib.sha256(content).hexdigest() != file.sha256:
                raise Unreadable("the content is damaged")
            return io.BytesIO(content)
        digest = hashlib.sha256()
        while chunk := source.read(CHUNK):
            digest.update(chunk)
        if digest.hexdigest() != file.sha256:
            raise Unreadable("the content is damaged")
        source.seek(0)
        return source
    except OSError as error:
        source.close()
        raise Unreadable(f"the content cannot be read ({error.strerror})") from error
    except Unreadable:
        source.close()
        raise


def _checked_again(
    source: BinaryIO, file: Planned, advance: Callable[[int], None]
) -> Iterator[bytes]:
    """Yield the content and compare it again: now it goes into the export."""
    digest = hashlib.sha256()
    read = 0
    while chunk := source.read(CHUNK):
        digest.update(chunk)
        read += len(chunk)
        yield chunk
        advance(read)
    if digest.hexdigest() != file.sha256:
        raise ArchiveError("the disk returned different content for the same file")


def _info(name: str, when: datetime) -> zipfile.ZipInfo:
    local = when.astimezone()
    if not 1980 <= local.year <= 2107:
        local = local.replace(year=1980, month=1, day=1)
    info = zipfile.ZipInfo(name, local.timetuple()[:6])
    info.external_attr = 0o644 << 16
    if name.lower().endswith(TEXTS):
        info.compress_type = zipfile.ZIP_DEFLATED
        info.compress_level = LEVEL
    return info


def _report(title: str, plan: Plan, selection: Selection, result: Result) -> str:
    """Describe the export for whoever opens it."""
    first, last = selection.received
    lines = [
        title,
        "",
        f"Source: {selection.source}",
        f"Chosen: {'all' if selection.owners is None else ', '.join(selection.owners)}",
        f"Folders: {'all' if selection.folders is None else ', '.join(selection.folders)}",
        f"State: {selection.state or 'everything ever archived'}"
        + (f", from the backup {plan.totals.run} (UTC)" if plan.totals.run else ""),
    ]
    if first or last:
        lines.append(f"Dates: from {first or 'the beginning'} to {last or 'the end'}")
    lines += [f"Format: {selection.format}", "", f"Items: {result.items}"]
    if result.left_out:
        lines += ["", f"Left out, because of problems with the archive: {len(result.left_out)}"]
        lines += [f"- {text}" for text in result.left_out]
    return "\r\n".join(lines) + "\r\n"
