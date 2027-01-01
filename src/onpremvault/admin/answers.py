"""Checks every field of a worker's answer. A worker can be taken over, so nothing is trusted."""

import json
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from onpremvault.history.reader import PART_FIELDS, SAMPLE_FIELDS, SIGN_IN_FIELDS

HIGHEST = 2**63 - 1
MAX_TEXT = 1000
MAX_LONG_TEXT = 20_000  # the list of permissions
MAX_ROWS = 100_000

OUTCOMES = ("running", "ok", "problem", "failed", "busy", "stopped", "interrupted")
ATTEMPT_TEXTS = ("trigger", "message", "run", "mailboxes", "sites", "onedrives", "cause")
ATTEMPT_NUMBERS = ("items", "size", "added", "changed", "deleted", "errors")
PART_TEXTS = ("kind", "key", "name", "state")


class BadAnswer(ValueError):
    """An answer is not what the API promises. The text never quotes it."""


def record(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BadAnswer("an object is missing")
    return value


def rows(value: object) -> list[Any]:
    if not isinstance(value, list) or len(value) > MAX_ROWS:
        raise BadAnswer("a list is missing or too long")
    return value


def number(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= HIGHEST:
        raise BadAnswer("a number is not valid")
    return value


def number_or_none(value: object) -> int | None:
    return None if value is None else number(value)


def text(value: object, longest: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or len(value) > longest:
        raise BadAnswer("a text is missing or too long")
    if "\0" in value or any("\ud800" <= sign <= "\udfff" for sign in value):
        raise BadAnswer("a text contains characters that are not allowed")
    return value


def text_or_none(value: object, longest: int = MAX_TEXT) -> str | None:
    return None if value is None else text(value, longest)


def one_of(value: object, known: Collection[str]) -> str:
    if not isinstance(value, str) or value not in known:
        raise BadAnswer("a value is not known")
    return value


def flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise BadAnswer("a yes or no is missing")
    return value


def moment(value: object) -> datetime:
    try:
        when = datetime.fromisoformat(text(value, 100))
    except ValueError as error:
        raise BadAnswer("a time is not valid") from error
    if when.tzinfo is None or not 2000 <= when.year <= 2200:
        raise BadAnswer("a time is not valid")
    return when.astimezone(UTC)


def time_text(value: object) -> str:
    """Return a time in the format of the history, so that times sort as text."""
    return moment(value).isoformat(timespec="milliseconds")


# --- status


@dataclass(frozen=True)
class RunningPart:
    name: str
    state: str
    stored: int
    stored_size: int
    errors: int | None


@dataclass(frozen=True)
class Running:
    """The backup that runs now."""

    id: int
    started: datetime
    trigger: str
    stoppable: bool
    parts: list[RunningPart] = field(default_factory=list)


@dataclass(frozen=True)
class Status:
    """What a worker says about itself now. Values are None if it does not know them."""

    active: bool = False
    running: Running | None = None
    free: int | None = None
    free_warn: int = 0
    free_min: int = 0
    certificate_expires: datetime | None = None
    settings_locked: bool = False
    waiting: bool = False  # for the client ID of a new tenant
    settings_changed: datetime | None = None


def read_status(answer: dict[str, Any]) -> Status:
    backup, disk, expires = record(answer.get("backup")), answer.get("disk"), None
    if answer.get("certificate_expires") is not None:
        expires = moment(answer["certificate_expires"])
    limits = record(disk) if disk is not None else {}
    running = None
    if backup.get("running") is not None:
        found = record(backup["running"])
        running = Running(
            number(found.get("id")),
            moment(found.get("started")),
            text(found.get("trigger")),
            flag(found.get("stoppable")),
            [_running_part(record(part)) for part in rows(found.get("parts"))],
        )
    return Status(
        flag(backup.get("active")),
        running,
        number(limits.get("free")) if limits else None,
        number(limits.get("warn")) if limits else 0,
        number(limits.get("min")) if limits else 0,
        expires,
        flag(answer.get("settings_locked")),
        flag(answer.get("waiting", False)),  # these two are newer than the first version
        moment(changed) if (changed := answer.get("settings_changed")) is not None else None,
    )


# --- settings


@dataclass(frozen=True)
class Settings:
    """What a worker backs up. Everything but the client ID is a list."""

    client_id: str
    lists: dict[str, list[str]]
    revision: str
    locked: bool
    knows_onedrive: bool = True  # an older worker would refuse these settings


LISTS = ("features", "mailboxes", "mailboxes_excluded", "sites", "sites_excluded")
ONEDRIVE_LISTS = ("onedrives", "onedrives_excluded")


def read_settings(answer: dict[str, Any]) -> Settings:
    found = record(answer.get("settings"))
    return Settings(
        text(found.get("client_id")),
        {name: [text(entry) for entry in rows(found.get(name))] for name in LISTS}
        | {name: [text(entry) for entry in rows(found.get(name, []))] for name in ONEDRIVE_LISTS},
        text(answer.get("revision")),
        flag(answer.get("locked")),
        all(name in found for name in ONEDRIVE_LISTS),
    )


# --- sizes of OneDrives


@dataclass(frozen=True)
class DriveSizes:
    """The used space by address, the largest first."""

    state: str  # none, running, done or failed
    users: list[tuple[str, int]] = field(default_factory=list)
    failed: int = 0
    time: datetime | None = None
    cause: str | None = None

    @property
    def total(self) -> int:
        return sum(used for _, used in self.users)


def read_sizes(answer: dict[str, Any]) -> DriveSizes:
    state = one_of(answer.get("state"), ("none", "running", "done", "failed"))
    if state != "done":
        return DriveSizes(state, cause=text_or_none(answer.get("cause"), 50))
    users = []
    for row in rows(answer.get("users")):
        if len(rows(row)) != 2:
            raise BadAnswer("a size is not valid")
        users.append((text(row[0]), number(row[1])))
    users.sort(key=lambda user: (-user[1], user[0]))
    return DriveSizes(state, users, number(answer.get("failed")), moment(answer.get("time")))


def _running_part(part: dict[str, Any]) -> RunningPart:
    return RunningPart(
        text(part.get("name")),
        text(part.get("state")),
        number(part.get("stored")),
        number(part.get("stored_size")),
        number_or_none(part.get("errors")),
    )


# --- history


@dataclass(frozen=True)
class Portion:
    """New and changed entries of a history, as they go into the tables of the copy."""

    history: str
    last: int
    more: bool
    attempts: list[dict[str, Any]]
    samples: list[dict[str, Any]]
    sign_ins: list[dict[str, Any]]
    unfinished: list[tuple[str, int]]


def read_portion(answer: dict[str, Any]) -> Portion:
    return Portion(
        text(answer.get("history"), 100),
        number(answer.get("last")),
        flag(answer.get("more")),
        [_attempt(record(row)) for row in rows(answer.get("attempts"))],
        [_sample(record(row)) for row in rows(answer.get("samples"))],
        [_sign_in(record(row)) for row in rows(answer.get("sign_ins"))],
        [_unfinished(rows(row)) for row in rows(answer.get("unfinished"))],
    )


def _attempt(row: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {name: text_or_none(row.get(name)) for name in ATTEMPT_TEXTS}
    values |= {name: number_or_none(row.get(name)) for name in ATTEMPT_NUMBERS}
    values["trigger"] = text(row.get("trigger"))
    code = row.get("exit_code")
    if code is not None and (not isinstance(code, int) or not -1000 <= code <= 1000):
        raise BadAnswer("an exit code is not valid")
    return values | {
        "number": number(row.get("number")),
        "id": number(row.get("id")),
        "started": time_text(row.get("started")),
        "finished": time_text(row["finished"]) if row.get("finished") is not None else None,
        "exit_code": code,
        "outcome": one_of(row.get("outcome"), OUTCOMES),
        "parts": [_part(record(part)) for part in rows(row.get("parts"))],
        "messages": [_message(rows(message)) for message in rows(row.get("messages"))],
    }


def _part(part: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {name: text(part.get(name)) for name in PART_TEXTS}
    values["kind"] = one_of(values["kind"], ("mailbox", "site", "onedrive"))
    for name in PART_FIELDS:
        if name in ("complete", "stored", "stored_size"):
            values[name] = number(part.get(name))
        elif name == "cause":  # an older worker does not send it
            values[name] = text_or_none(part.get(name), 50)
        elif name not in PART_TEXTS:
            values[name] = number_or_none(part.get(name))
    return values


def _message(row: list[Any]) -> tuple[str, str]:
    if len(row) != 2:
        raise BadAnswer("a message is not valid")
    return text(row[0], 20), text(row[1])


def _sample(row: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {
        "time": time_text(row.get("time")),
        "source": text(row.get("source")),
        "free": number_or_none(row.get("free")),
        "archive_size": number_or_none(row.get("archive_size")),
        "disk": text_or_none(row.get("disk")),
        "certificate_expires": None,
        "permissions": text_or_none(row.get("permissions"), MAX_LONG_TEXT),
    }
    if row.get("certificate_expires") is not None:
        values["certificate_expires"] = time_text(row["certificate_expires"])
    if values["permissions"] is not None:
        _check_permissions(values["permissions"])
    assert set(values) == set(SAMPLE_FIELDS)
    return values | {"row": number(row.get("row"))}


def _check_permissions(content: str) -> None:
    try:
        found = json.loads(content)
    except (ValueError, RecursionError) as error:
        raise BadAnswer("the permissions are not valid") from error
    for row in rows(found):
        if len(rows(row)) != 3:
            raise BadAnswer("the permissions are not valid")
        for value in row:
            text(value)


def _sign_in(row: dict[str, Any]) -> dict[str, Any]:
    values = {
        "time": time_text(row.get("time")),
        "source": text(row.get("source")),
        "cause": text_or_none(row.get("cause")),
    }
    assert set(values) == set(SIGN_IN_FIELDS)
    return values | {"row": number(row.get("row"))}


def _unfinished(row: list[Any]) -> tuple[str, int]:
    if len(row) != 2:
        raise BadAnswer("an unfinished attempt is not valid")
    return one_of(row[1], ("running", "interrupted")), number(row[0])
