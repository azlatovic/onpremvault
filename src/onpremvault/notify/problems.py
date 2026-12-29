"""Which problems are worth a mail. They never name subjects, files, folders or IDs."""

import logging
import shutil
import sqlite3
from collections.abc import Container, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from onpremvault.config import ConfigError, load_storage_config, load_web_config, state_folder
from onpremvault.graph.auth import AuthError, load_certificate
from onpremvault.history.reader import FINISHED, Attempt, History
from onpremvault.storage import ArchiveError
from onpremvault.storage.guard import check_identity, check_mount, size_text

log = logging.getLogger(__name__)

EXPIRY_WARNING = timedelta(days=30)
# A disk around the limit would otherwise cause a mail with every backup.
ENOUGH_AGAIN = 1.1

# The beginnings of the keys. A key stands for one problem, for as long as it exists.
FAILED, ERRORS, OVERDUE, SPACE, CERTIFICATE, HISTORY = (
    *("failed", "errors", "overdue", "space", "certificate", "history"),
)


@dataclass
class Findings:
    """The problems right now, and the kinds that could not be checked this time."""

    problems: dict[str, str] = field(default_factory=dict)
    unknown: set[str] = field(default_factory=set)

    def is_solved(self, key: str) -> bool:
        return key not in self.problems and key.partition(":")[0] not in self.unknown


def find_problems(
    env: Mapping[str, str], now: datetime, watching_since: datetime, known: Container[str]
) -> Findings:
    """Look at the history, the disk and the certificate.

    ``watching_since`` is when the checks began: a backup that never ran leaves no history.
    ``known`` are the problems that somebody was told about already.
    """
    found = Findings()
    max_age = load_web_config(env).max_age
    try:
        _check_history(found, History(state_folder(env)), now, max_age, watching_since)
    except sqlite3.Error as error:
        log.error("the history of backups cannot be read: %s", error)
        found.unknown |= {FAILED, ERRORS, OVERDUE}
        found.problems[HISTORY] = (
            "The history of backups cannot be read, so failed backups are not noticed."
        )
    _check_space(found, env, SPACE in known)
    _check_certificate(found, env, now)
    return found


def _check_history(
    found: Findings, history: History, now: datetime, max_age: timedelta, since: datetime
) -> None:
    attempts = history.attempts(limit=200)
    # Somebody stopped it, or it did not start because of another one: no problem.
    ended = [a for a in attempts if a.outcome not in ("running", "stopped", "busy")]
    if ended and ended[0].outcome not in FINISHED:
        found.problems[FAILED] = _failure(ended[0])
    if finished := next((a for a in ended if a.outcome in FINISHED), None):
        _check_errors(found, history, finished)

    hours = max_age // timedelta(hours=1)
    statuses = history.statuses(now, max_age)
    for status in statuses:
        if status.level == "critical":
            last = f"the last one was {_time(status.last_success)}"
            found.problems[f"{OVERDUE}:{status.part.kind}:{status.part.key}"] = (
                f"No successful backup for more than {hours} hours: {_line(status.name)}; "
                f"{last if status.last_success else 'there never was one'}."
            )
    if not statuses and history.last_success() is None:
        began = min([since, *(a.started for a in attempts)])
        if now - began > max_age:
            found.problems[OVERDUE] = f"There was no successful backup for more than {hours} hours."


def _failure(attempt: Attempt) -> str:
    # Without the message of the attempt: it can contain paths and IDs.
    if attempt.outcome == "interrupted":
        return f"The backup of {_time(attempt.started)} was interrupted before its end."
    code = "" if attempt.exit_code is None else f" (exit code {attempt.exit_code})"
    return f"The backup of {_time(attempt.started)} failed{code}."


def _check_errors(found: Findings, history: History, attempt: Attempt) -> None:
    named = False
    for part in history.parts(attempt.id):
        if part.errors or not part.complete:
            named = True
            what = f"{part.errors} errors" if part.errors else "not complete"
            found.problems[f"{ERRORS}:{part.kind}:{part.key}"] = (
                f"The backup of {_time(attempt.started)} had errors: {_line(part.name)}, {what}."
            )
    if attempt.outcome == "problem" and not named:
        found.problems[ERRORS] = (
            f"The backup of {_time(attempt.started)} ended with a problem, for example a missing "
            "permission or mailbox."
        )


def _check_space(found: Findings, env: Mapping[str, str], known: bool) -> None:
    try:
        config = load_storage_config(env)
        # Without its disk, the folder would show the free space of another one.
        check_identity(config.data_dir, config.guard)
        check_mount(config.data_dir, config.guard)
        free = shutil.disk_usage(config.data_dir).free
    except (ConfigError, ArchiveError, OSError) as error:
        log.warning("the free space is not checked: %s", error)
        found.unknown.add(SPACE)
        return
    limit = config.guard.free_warn
    if free < limit * (ENOUGH_AGAIN if known else 1):
        found.problems[SPACE] = (
            f"Only {size_text(free)} are free on the disk of the archive; this warning comes below "
            f"{size_text(limit)}. Below {size_text(config.guard.free_min)}, backups stop."
        )


def _check_certificate(found: Findings, env: Mapping[str, str], now: datetime) -> None:
    path = env.get("OPV_CERT_FILE", "").strip()
    try:
        expires = load_certificate(Path(path)).expires if path else None
    except AuthError as error:
        log.warning("the certificate is not checked: %s", error)
        expires = None
    if expires is None:
        found.unknown.add(CERTIFICATE)
    elif expires - now <= EXPIRY_WARNING:
        verb = "expired" if expires <= now else "expires"
        found.problems[CERTIFICATE] = (
            f"The certificate for Microsoft 365 {verb} on {expires.date()}. "
            "Without a valid one there are no backups."
        )


def _time(when: datetime | None) -> str:
    return when.astimezone().strftime("%Y-%m-%d %H:%M") if when else "–"


def _line(name: str) -> str:
    return " ".join(name.split())[:200]
