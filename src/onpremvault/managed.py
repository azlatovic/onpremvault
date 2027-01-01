"""The settings that can be changed while opv is in use; see docs/adr/0002.

They are stored in ``worker.json`` in OPV_CONFIG_DIR and win over the environment.
"""

import fcntl
import hashlib
import json
import logging
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from onpremvault.config import (
    ConfigError,
    load_connection_config,
    load_mailbox_config,
    load_onedrive_config,
    load_site_config,
    load_storage_config,
    parse_features,
)
from onpremvault.graph.auth import (
    AuthError,
    CertificateTokenSource,
    SignInUnavailable,
    load_certificate,
)
from onpremvault.local import config_folder, prepare_private, read_private
from onpremvault.sharepoint.sites import covers
from onpremvault.storage import ArchiveError, record_settings_change

log = logging.getLogger(__name__)

FILE = "worker.json"
CLIENT_ID = "client_id"
LOCKED = "OPV_WORKER_SETTINGS_LOCKED"
EXPORTS = "OPV_WORKER_EXPORTS"
# The file from which the environment of the services comes on a server; see is_locked.
ENV_FILE = "OPV_ENV_FILE"
DEFAULT_ENV_FILE = "/etc/onpremvault/opv.env"

# Exactly these can be changed. All but the client ID are lists.
NAMES = {
    CLIENT_ID: "OPV_CLIENT_ID",
    "features": "OPV_FEATURES",
    "mailboxes": "OPV_MAILBOXES",
    "mailboxes_excluded": "OPV_MAILBOX_EXCLUDE",
    "sites": "OPV_SITES",
    "sites_excluded": "OPV_SITE_EXCLUDE",
    "onedrives": "OPV_ONEDRIVES",
    "onedrives_excluded": "OPV_ONEDRIVE_EXCLUDE",
}
MAIL_FEATURES = frozenset({"mail", "calendar", "contacts"})
MAX_ENTRIES = 10_000
MAX_LENGTH = 1000

_GUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")

Value = str | list[str]


class Refused(Exception):
    """The new settings are not accepted. ``reasons`` are sentences for people."""

    def __init__(self, *reasons: str) -> None:
        super().__init__("\n".join(reasons))
        self.reasons = list(reasons)


class Conflict(Exception):
    """The settings are not those that the change was based on."""


class Locked(Exception):
    """Only ``opv settings`` may change the settings."""


class Unavailable(Exception):
    """The change cannot be checked or recorded now."""


@dataclass(frozen=True)
class Managed:
    """What the file contains. ``changed`` is None if nothing was ever changed."""

    settings: dict[str, Value]
    changed: datetime | None = None


def load_managed(env: Mapping[str, str]) -> Managed:
    """Read the file. Raises ``ConfigError`` if it is damaged: guessing could back up too little."""
    path = config_folder(env) / FILE
    try:
        data = read_private(path)
        if data is None:
            return Managed({})
        settings = data["settings"]
        if not isinstance(settings, dict) or _shape_problems(settings):
            raise ValueError(f"{path} is damaged")
        return Managed(settings, datetime.fromisoformat(data["changed"]).astimezone(UTC))
    except (KeyError, TypeError) as error:
        raise ConfigError(f"{path} is damaged") from error
    except (OSError, ValueError) as error:
        raise ConfigError(f"the settings cannot be read: {error}") from error


def effective_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return the environment with the stored settings in the place of its own."""
    stored = load_managed(env).settings
    return dict(env) | {NAMES[name]: _text(value) for name, value in stored.items()}


def current_settings(env: Mapping[str, str]) -> dict[str, Value]:
    """Return the settings that apply now, in the form in which they can be changed."""
    values = effective_env(env)
    found: dict[str, Value] = {}
    for name, variable in NAMES.items():
        text = values.get(variable, "").strip()
        parts = [part.strip() for part in text.split(",")]
        found[name] = text if name == CLIENT_ID else [part for part in parts if part]
    if not found["features"]:
        found["features"] = [feature.name for feature in parse_features("", [])]
    return found


WAITING_TEXT = (
    "This worker is waiting for Microsoft 365: enter the client ID on the status page, under "
    "Settings > Microsoft 365, or with 'opv settings client_id=...'."
)


def is_waiting(env: Mapping[str, str]) -> bool:
    """Tell whether this is a new worker whose app in Microsoft 365 does not exist yet.

    Only an ID that is empty on purpose counts. One that is not set at all is an error, so that a
    lost setting does not silently stop the backups.
    """
    if "OPV_CLIENT_ID" not in env:
        return False
    try:
        return not effective_env(env)["OPV_CLIENT_ID"].strip()
    except ConfigError:
        return False  # the backup itself reports it


def revision_of(settings: Mapping[str, Value]) -> str:
    """Name the settings by their content, so that a change in the environment counts, too."""
    text = json.dumps(settings, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def is_locked(env: Mapping[str, str]) -> bool:
    """Tell whether only ``opv settings`` may change them. Anything but 0 or empty locks them.

    A service has the environment from when it was started. So the file it came from counts, too:
    the lock applies as soon as it is written there, not only after a restart.
    """
    return env.get(LOCKED, "").strip() not in ("", "0") or _is_locked_in_file(env)


def _is_locked_in_file(env: Mapping[str, str]) -> bool:
    try:
        value = _value_in_file(env, LOCKED)
    except OSError as error:
        log.error("the settings count as locked, because their file cannot be read: %s", error)
        return True
    return (value or "") not in ("", "0")


def exports_allowed(env: Mapping[str, str]) -> bool:
    """Tell whether the admin may ask for exports. Only 1 allows them.

    If the settings came from a file, only what is there now counts, so that turning exports off
    needs no restart. Without the file, or if it cannot be read, see ``is_locked``.
    """
    try:
        value = _value_in_file(env, EXPORTS)
    except OSError as error:
        log.error("exports are off, because the settings cannot be read: %s", error)
        return False
    return (env.get(EXPORTS, "").strip() if value is None else value) == "1"


def _value_in_file(env: Mapping[str, str], name: str) -> str | None:
    """Return what the file of the environment says now: empty if nothing, None without a file."""
    path = Path(env.get(ENV_FILE, "").strip() or DEFAULT_ENV_FILE)
    try:
        lines = path.read_text("utf-8", errors="replace").splitlines()
    except (FileNotFoundError, NotADirectoryError):
        return None  # the environment comes from somewhere else
    line_of = re.compile(rf"\s*(?:export\s+)?{name}\s*=(.*)")
    values = [match[1] for line in lines if (match := line_of.match(line))]
    return values[-1].strip().strip("\"'").strip() if values else ""


def try_sign_in(env: Mapping[str, str]) -> None:
    """Sign in with the settings; raises ``AuthError`` or ``ConfigError``."""
    config = load_connection_config(env)
    certificate = load_certificate(config.cert_file)
    CertificateTokenSource(
        config.tenant_id, config.client_id, certificate, config.key_file
    ).get_token()


def change_settings(
    env: Mapping[str, str],
    changes: Mapping[str, object],
    *,
    by: str,
    revision: str | None = None,
    respect_lock: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sign_in: Callable[[Mapping[str, str]], None] = try_sign_in,
) -> dict[str, Value]:
    """Check the changes, record them in the archive, and only then store them.

    ``revision`` is what the change is based on. Returns the settings that apply now. Whatever is
    refused leaves no record. ``respect_lock`` is for everybody but ``opv settings``.
    """

    def check_lock() -> None:
        if respect_lock and is_locked(env):
            raise Locked

    check_lock()
    if reasons := _shape_problems(changes):
        raise Refused(*reasons)
    with _only_one(env):
        before = current_settings(env)
        if revision is not None and revision != revision_of(before):
            raise Conflict("The settings have changed in the meantime. Load them again.")
        wanted: dict[str, Value] = {name: _tidy(value) for name, value in changes.items()}
        after = before | wanted
        changed = {name: after[name] for name in NAMES if after[name] != before[name]}
        if not changed:
            return before
        new_env = dict(env) | {NAMES[name]: _text(value) for name, value in after.items()}
        if reasons := _problems(new_env, after, CLIENT_ID in changed):
            raise Refused(*reasons)
        if CLIENT_ID in changed:
            _check_client(new_env, sign_in)
        now = clock().astimezone(UTC)
        stored = load_managed(env).settings | changed
        try:
            storage = load_storage_config(env)
            content = {"changed": now.isoformat(), "settings": stored}
            with prepare_private(config_folder(env) / FILE, content) as put_in_place:
                check_lock()  # again: waiting for others and signing in can take a while
                record_settings_change(
                    storage.data_dir,
                    storage.guard,
                    {
                        "time": now.isoformat(timespec="seconds"),
                        "by": by,
                        "old": {name: before[name] for name in changed},
                        "new": changed,
                    },
                )
                put_in_place()
        except (ArchiveError, ConfigError, OSError) as error:
            raise Unavailable(
                "The change cannot be recorded in the archive or stored, so nothing was changed."
            ) from error
        return after


def _check_client(env: Mapping[str, str], sign_in: Callable[[Mapping[str, str]], None]) -> None:
    try:
        sign_in(env)
    except SignInUnavailable as error:
        raise Unavailable(
            "Microsoft 365 cannot be reached, so the new client ID cannot be checked."
        ) from error
    except (AuthError, ConfigError) as error:
        raise Refused(
            "Signing in with this client ID does not work. Is it the app of this tenant, and does "
            "it have the certificate?"
        ) from error


def _shape_problems(changes: Mapping[str, object]) -> list[str]:
    """Check names and types only. The text is safe to show: values are not repeated."""
    if any(name not in NAMES for name in changes):
        return [f"Only these settings can be changed: {', '.join(NAMES)}."]
    problems = []
    for name, value in changes.items():
        if name == CLIENT_ID:
            good = isinstance(value, str) and len(value) <= MAX_LENGTH
        else:
            good = (
                isinstance(value, list)
                and len(value) <= MAX_ENTRIES
                and all(isinstance(entry, str) and _is_entry(entry) for entry in value)
            )
        if not good:
            kind = "a text" if name == CLIENT_ID else "a list of texts without commas"
            problems.append(f"{name}: must be {kind}.")
    return problems


def _is_entry(text: str) -> bool:
    return 0 < len(text.strip()) and len(text) <= MAX_LENGTH and "," not in text and _plain(text)


def _plain(text: str) -> bool:
    return text.isprintable()


def _tidy(value: object) -> Value:
    if isinstance(value, str):
        return value.strip()
    assert isinstance(value, list)
    return list(dict.fromkeys(entry.strip() for entry in value))


def _text(value: Value) -> str:
    return value if isinstance(value, str) else ",".join(value)


def _problems(env: Mapping[str, str], settings: Mapping[str, Value], new_client: bool) -> list[str]:
    """Check with the rules of ``opv backup``, and that something is left to back up."""
    problems: list[str] = []
    if not settings["features"]:
        return ["features: choose at least one."]
    if new_client and not _GUID.fullmatch(str(settings[CLIENT_ID])):
        problems.append("client_id: not an ID such as 00000000-0000-0000-0000-000000000000.")
    enabled = {feature.name for feature in parse_features(env["OPV_FEATURES"], problems)}
    mailboxes = sites = onedrives = False
    try:
        if enabled & MAIL_FEATURES:
            boxes = load_mailbox_config(env)
            left = boxes.wanted is None or set(boxes.wanted) - set(boxes.excluded)
            mailboxes = bool(left) and "users" in enabled  # nobody is found without it
    except ConfigError as error:
        problems += str(error).splitlines()
    try:
        if "sharepoint" in enabled:
            config = load_site_config(env)
            sites = config.wanted is None or any(
                not any(covers(excluded, url) for excluded in config.excluded)
                for url in config.wanted
            )
    except ConfigError as error:
        problems += str(error).splitlines()
    try:
        if "onedrive" in enabled:
            users = load_onedrive_config(env)
            left = users.wanted is None or set(users.wanted) - set(users.excluded)
            onedrives = bool(left) and "users" in enabled
    except ConfigError as error:
        problems += str(error).splitlines()
    if not problems and not mailboxes and not sites and not onedrives:
        problems.append(
            "Nothing would be backed up: no mailbox, no site and no OneDrive is left. Mailboxes "
            "and OneDrives also need the feature 'users'."
        )
    return problems


@contextmanager
def _only_one(env: Mapping[str, str]) -> Iterator[None]:
    """Let changes wait for each other, also those of other processes."""
    folder = config_folder(env)
    try:
        folder.mkdir(0o700, parents=True, exist_ok=True)
        descriptor = os.open(folder / "worker.lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as error:
        raise Unavailable("The folder for settings cannot be written.") from error
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


# --- the command


def parse_assignments(arguments: Sequence[str]) -> dict[str, Value]:
    """Read ``name=value`` arguments; lists have commas."""
    changes: dict[str, Value] = {}
    for argument in arguments:
        name, found, text = argument.partition("=")
        if not found:
            raise Refused(f"{argument}: write name=value")
        parts = [part.strip() for part in text.split(",")]
        changes[name] = text if name == CLIENT_ID else [part for part in parts if part]
    return changes


def run_settings(env: Mapping[str, str], arguments: Sequence[str]) -> int:
    """``opv settings``: show the settings, or change them, also if the API may not."""
    try:
        if arguments:
            change_settings(env, parse_assignments(arguments), by="local")
            print("Saved. The next backup uses it.\n")
        stored = load_managed(env).settings
        for name, value in current_settings(env).items():
            source = "" if name in stored else f"   (from {NAMES[name]})"
            print(f"  {name:<19} {_text(value) or '–'}{source}")
        if is_locked(env):
            print(f"\nThe admin cannot change them ({LOCKED}).")
    except (Refused, Conflict, Unavailable, ConfigError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        if isinstance(error, Unavailable) and error.__cause__:
            print(f"  {error.__cause__}", file=sys.stderr)
        return 2
    return 0


def describe_sources(env: Mapping[str, str]) -> str:
    """Say which settings do not come from the environment."""
    stored = load_managed(env).settings
    return ", ".join(NAMES[name] for name in NAMES if name in stored)


def changed_at(env: Mapping[str, str]) -> datetime | None:
    return load_managed(env).changed
