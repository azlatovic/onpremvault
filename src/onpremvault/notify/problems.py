"""Which problems are worth a mail. They never name subjects, files, folders or IDs.

They do name mailboxes and sites; ``without_names`` replaces these with numbers.
"""

import logging
import sqlite3
from collections import Counter
from collections.abc import Container, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from onpremvault.admin.answers import Status
from onpremvault.admin.copy import Contact
from onpremvault.causes import CONNECTION as CONNECTION_CAUSES
from onpremvault.causes import DEPARTED, LOCKED, cause_text
from onpremvault.causes import PERMISSION as MISSING_PERMISSION
from onpremvault.history.reader import FINISHED, Attempt, History, SignIn
from onpremvault.storage.guard import size_text

log = logging.getLogger(__name__)

EXPIRY_WARNING = timedelta(days=30)
# A disk around the limit would otherwise cause a mail with every backup.
ENOUGH_AGAIN = 1.1
# A restart or an upgrade of a worker is no problem.
UNREACHABLE_AFTER = timedelta(minutes=30)

# The beginnings of the keys. A key stands for one problem, for as long as it exists.
FAILED, ERRORS, OVERDUE, SPACE, CERTIFICATE, HISTORY, CONNECTION, PERMISSION, UNREACHABLE, LOCK = (
    ALL
) = (
    *("failed", "errors", "overdue", "space", "certificate", "history"),
    *("connection", "permission", "unreachable", "locked"),
)


@dataclass
class Findings:
    """The problems right now, and the kinds that could not be checked this time."""

    problems: dict[str, str] = field(default_factory=dict)
    unknown: set[str] = field(default_factory=set)

    def is_solved(self, key: str) -> bool:
        return key not in self.problems and key.partition(":")[0] not in self.unknown


def find_problems(
    history: History,
    contact: Contact,
    max_age: timedelta,
    now: datetime,
    watching_since: datetime,
    known: Container[str],
) -> Findings:
    """Look at what one worker says about its backups, its disk and its certificate.

    ``watching_since`` is when the checks began: a backup that never ran leaves no history.
    ``known`` are the problems that somebody was told about already.
    """
    found = Findings()
    if contact.problem or contact.status is None:
        # What is known is old, so nothing is new and nothing is solved.
        found.unknown |= set(ALL) - {UNREACHABLE}
        since = contact.failing_since or now
        if now - since >= UNREACHABLE_AFTER or UNREACHABLE in known:
            reason = contact.problem or "it did not answer in time"
            found.problems[UNREACHABLE] = (
                f"The worker cannot be used since {_time(since)}: {reason}. Its scheduled backups "
                "do not depend on this, but nobody is told about other problems until it is solved."
            )
        return found
    try:
        if not contact.history_ok:
            raise sqlite3.DatabaseError("the worker cannot read it")
        if contact.status.waiting and history.last_success() is None:
            # A new tenant without its app yet: nothing can run, and somebody is working on it.
            found.unknown |= {FAILED, ERRORS, OVERDUE, LOCK, CONNECTION, PERMISSION}
        else:
            since = history.expected_since(watching_since, contact.status.settings_changed)
            _check_history(found, history, now, max_age, since)
    except sqlite3.Error as error:
        log.error("the history of backups cannot be read: %s", error)
        found.unknown |= {FAILED, ERRORS, OVERDUE, LOCK, CONNECTION, PERMISSION}
        found.problems[HISTORY] = (
            "The history of backups cannot be read, so failed backups are not noticed."
        )
    _check_space(found, contact.status, SPACE in known)
    _check_certificate(found, contact.status, now)
    return found


def _check_history(
    found: Findings, history: History, now: datetime, max_age: timedelta, since: datetime
) -> None:
    attempts = history.attempts(limit=200)
    # Somebody stopped it, or it did not start because of another one: no problem.
    ended = [a for a in attempts if a.outcome not in ("running", "stopped", "busy")]
    failed = ended[0] if ended and ended[0].outcome not in FINISHED else None
    if not _check_sign_in(found, history.sign_in(), failed) and failed:
        found.problems[FAILED] = _failure(failed)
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
    if history.is_first_backup():
        found.unknown.add(OVERDUE)  # it takes as long as it takes: nothing new, nothing solved
    elif not statuses and history.last_success() is None and now - since > max_age:
        found.problems[OVERDUE] = f"There was no successful backup for more than {hours} hours."


def _check_sign_in(found: Findings, last: SignIn | None, failed: Attempt | None) -> bool:
    """Look at the connection; return whether this also covers the failed backup.

    A regular check and a backup find the same problem, and that is one mail, not two. After a
    failed backup it is solved by the next one that works: a sign-in alone is not a backup.
    """
    cause = last.cause if last else None
    if cause in CONNECTION_CAUSES:
        found.unknown.add(PERMISSION)  # nobody can tell without signing in
    for key, causes in ((CONNECTION, CONNECTION_CAUSES), (PERMISSION, {MISSING_PERMISSION})):
        if failed and failed.cause in causes:
            found.problems[key] = _failure(failed)
        elif last and cause in causes:
            effect = "Backups cannot run" if key == CONNECTION else "Backups are not complete"
            found.problems[key] = (
                f"{_sentence(cause)} (checked {_time(last.time)}). {effect} until this is solved."
            )
    return failed is not None and failed.cause in CONNECTION_CAUSES | {MISSING_PERMISSION}


def _sentence(cause: str | None) -> str:
    text = cause_text(cause)
    return text[0].upper() + text[1:]


def _failure(attempt: Attempt) -> str:
    # Without the message of the attempt: it can contain paths and IDs.
    if attempt.outcome == "interrupted":
        return f"The backup of {_time(attempt.started)} was interrupted before its end."
    code = "" if attempt.exit_code is None else f" (exit code {attempt.exit_code})"
    reason = f": {cause_text(attempt.cause)}" if attempt.cause else ""
    return f"The backup of {_time(attempt.started)} failed{code}{reason}."


def _check_errors(found: Findings, history: History, attempt: Attempt) -> None:
    # A missing permission makes every mailbox incomplete; it is one problem with its own mail.
    permission = attempt.cause == MISSING_PERMISSION
    named = permission
    for part in history.parts(attempt.id):
        if part.cause == DEPARTED:
            continue  # there is nothing to back up any more
        locked = part.cause == LOCKED
        if locked:
            found.problems[f"{LOCK}:{part.kind}:{part.key}"] = (
                f"{_line(part.name)} is locked in Microsoft 365, for example because its user was "
                f"blocked or has left. It was not backed up on {_time(attempt.started)} and later. "
                "Its last state stays in the archive."
            )
        if part.errors or not (part.complete or permission or locked):
            named = True
            what = f"{part.errors} errors" if part.errors else "not complete"
            found.problems[f"{ERRORS}:{part.kind}:{part.key}"] = (
                f"The backup of {_time(attempt.started)} had errors: {_line(part.name)}, {what}."
            )
    if attempt.outcome == "problem" and not named:
        found.problems[ERRORS] = (
            f"The backup of {_time(attempt.started)} ended with a problem, for example a missing "
            "mailbox."
        )


def _check_space(found: Findings, status: Status, known: bool) -> None:
    if status.free is None:  # the worker does not see the right disk
        found.unknown.add(SPACE)
        return
    if status.free < status.free_warn * (ENOUGH_AGAIN if known else 1):
        found.problems[SPACE] = (
            f"Only {size_text(status.free)} are free on the disk of the archive; this warning "
            f"comes below {size_text(status.free_warn)}. Below {size_text(status.free_min)}, "
            "backups stop."
        )


def _check_certificate(found: Findings, status: Status, now: datetime) -> None:
    expires = status.certificate_expires
    if expires is None:
        found.unknown.add(CERTIFICATE)
    elif expires - now <= EXPIRY_WARNING:
        verb = "expired" if expires <= now else "expires"
        found.problems[CERTIFICATE] = (
            f"The certificate for Microsoft 365 {verb} on {expires.date()}. "
            "Without a valid one there are no backups."
        )


def without_names(problems: Mapping[str, str]) -> list[str]:
    """Return the texts with numbers instead of the names of mailboxes and sites.

    Built from the keys only, so a text with a name from before the setting cannot slip through.
    """
    parts = Counter(tuple(key.split(":")[:2]) for key in problems if ":" in key)
    lines = [text for key, text in problems.items() if ":" not in key]
    for (problem, kind), count in parts.items():
        what = f"{count} {kind if count == 1 else PLURALS.get(kind, kind)}"
        lines.append(f"{what}: {_NAMELESS.get(problem, 'a problem')}.")
    return lines


PLURALS = {"mailbox": "mailboxes", "site": "sites", "onedrive": "onedrives"}
_NAMELESS = {
    ERRORS: "errors in the last backup, or not complete",
    OVERDUE: "no successful backup for too long",
    LOCK: "locked in Microsoft 365, the last state is kept",
}


def _time(when: datetime | None) -> str:
    return when.astimezone().strftime("%Y-%m-%d %H:%M") if when else "–"


def _line(name: str) -> str:
    return " ".join(name.split())[:200]
