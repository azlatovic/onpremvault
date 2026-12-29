"""Settings read from ``OPV_*`` environment variables."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from ipaddress import ip_address
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

from onpremvault.features import DEFAULT_FEATURES, FEATURES, Feature
from onpremvault.storage import Guard, Retention


class ConfigError(Exception):
    """The configuration is incomplete or invalid; the message lists every problem."""


@dataclass(frozen=True)
class ConnectionConfig:
    """What is needed to sign in to Microsoft Graph, and the enabled features."""

    tenant_id: str
    client_id: str
    cert_file: Path
    key_file: Path
    features: tuple[Feature, ...]


def load_connection_config(env: Mapping[str, str]) -> ConnectionConfig:
    """Read the connection settings from ``env``, reporting all problems at once."""
    problems: list[str] = []

    def required(name: str) -> str:
        value = env.get(name, "").strip()
        if not value:
            problems.append(f"{name} is not set")
        return value

    def readable_file(name: str) -> Path:
        value = required(name)
        path = Path(value)
        if value and not path.is_file():
            problems.append(f"{name}: no such file: {path}")
        elif value and not os.access(path, os.R_OK):
            problems.append(f"{name}: file is not readable: {path}")
        return path

    tenant_id = required("OPV_TENANT_ID")
    client_id = required("OPV_CLIENT_ID")
    cert_file = readable_file("OPV_CERT_FILE")
    key_file = readable_file("OPV_KEY_FILE")
    features = _parse_features(env.get("OPV_FEATURES", ""), problems)

    if problems:
        raise ConfigError("\n".join(problems))
    return ConnectionConfig(tenant_id, client_id, cert_file, key_file, features)


@dataclass(frozen=True)
class StorageConfig:
    """Where the archive and its index are, and how the archive is written."""

    data_dir: Path
    index_dir: Path
    hardlinks: Literal["auto", "off"]
    retention: Retention
    guard: Guard


def load_storage_config(env: Mapping[str, str]) -> StorageConfig:
    """Read the storage settings from ``env``, reporting all problems at once."""
    problems: list[str] = []

    def folder(name: str) -> Path:
        value = env.get(name, "").strip()
        if not value:
            problems.append(f"{name} is not set")
        elif not Path(value).is_absolute():
            problems.append(f"{name} must be an absolute path: {value}")
        return Path(value)

    def keep(name: str, default: int | None) -> int | None:
        value = env.get(name, "").strip().lower()
        if not value:
            return default
        if value == "all":
            return None
        if not (value.isascii() and value.isdigit()):
            problems.append(f"{name} must be a number or 'all': {value}")
            return default
        return int(value)

    def size(name: str, default: int) -> int:
        value = env.get(name, "").strip().upper()
        if not value:
            return default
        match = _SIZE.fullmatch(value)
        if not match:
            problems.append(f"{name} must be a size such as 500M, 10G or 1T: {value}")
            return default
        return int(match[1]) << _SHIFT[match[2]]

    data_dir = folder("OPV_DATA_DIR")
    index_dir = folder("OPV_INDEX_DIR")
    hardlinks = env.get("OPV_HARDLINKS", "").strip().lower() or "auto"
    if hardlinks not in ("auto", "off"):
        problems.append(f"OPV_HARDLINKS must be 'auto' or 'off': {hardlinks}")
    default = Retention()
    retention = Retention(
        daily=keep("OPV_KEEP_DAILY", default.daily),
        weekly=keep("OPV_KEEP_WEEKLY", default.weekly),
        monthly=keep("OPV_KEEP_MONTHLY", default.monthly),
    )
    unmounted = env.get("OPV_ALLOW_UNMOUNTED", "").strip()
    if unmounted not in ("", "0", "1"):
        problems.append(f"OPV_ALLOW_UNMOUNTED must be 1 or empty: {unmounted}")
    guard = Guard(
        archive_id=env.get("OPV_ARCHIVE_ID", "").strip() or None,
        tenant_id=env.get("OPV_TENANT_ID", "").strip() or None,
        allow_unmounted=unmounted == "1",
        free_warn=size("OPV_FREE_WARN", Guard.free_warn),
        free_min=size("OPV_FREE_MIN", Guard.free_min),
    )

    if problems:
        raise ConfigError("\n".join(problems))
    return StorageConfig(
        data_dir, index_dir, "off" if hardlinks == "off" else "auto", retention, guard
    )


@dataclass(frozen=True)
class MailboxConfig:
    """Which mailboxes to back up. ``wanted`` is None for all; entries are lower case."""

    wanted: tuple[str, ...] | None
    excluded: tuple[str, ...] = ()


def load_mailbox_config(env: Mapping[str, str]) -> MailboxConfig:
    """Read the mailbox selection from ``env``, reporting all problems at once."""
    problems: list[str] = []

    def entries(name: str) -> tuple[str, ...]:
        parts = [part.strip().lower() for part in env.get(name, "").split(",")]
        return tuple(dict.fromkeys(part for part in parts if part))

    def check(name: str, values: tuple[str, ...]) -> None:
        wrong = [value for value in values if not _MAILBOX.fullmatch(value)]
        if wrong:
            problems.append(f"{name}: not an address or user ID: {', '.join(wrong)}")

    wanted, excluded = entries("OPV_MAILBOXES"), entries("OPV_MAILBOX_EXCLUDE")
    if not wanted:
        problems.append("OPV_MAILBOXES is not set: use 'all' or a comma list of addresses")
    elif wanted != ("all",):
        check("OPV_MAILBOXES", wanted)
    check("OPV_MAILBOX_EXCLUDE", excluded)

    if problems:
        raise ConfigError("\n".join(problems))
    return MailboxConfig(None if wanted == ("all",) else wanted, excluded)


@dataclass(frozen=True)
class SiteConfig:
    """Which SharePoint sites to back up, as URLs in lower case. ``wanted`` is None for all."""

    wanted: tuple[str, ...] | None
    excluded: tuple[str, ...] = ()


def load_site_config(env: Mapping[str, str]) -> SiteConfig:
    """Read the site selection from ``env``, reporting all problems at once."""
    problems: list[str] = []

    def urls(name: str, value: str) -> tuple[str, ...]:
        found = []
        for text in filter(None, (part.strip() for part in value.split(","))):
            parts = urlsplit(text)
            if parts.scheme.lower() != "https" or "." not in parts.netloc or parts.query:
                problems.append(f"{name}: not the address of a site (https://...): {text}")
            else:
                found.append(site_url(text))
        return tuple(dict.fromkeys(found))

    value = env.get("OPV_SITES", "").strip()
    wanted = None
    if not value:
        problems.append(
            "OPV_SITES is not set: use 'all' or a comma list of site addresses, or leave "
            "'sharepoint' out of OPV_FEATURES"
        )
    elif value.lower() != "all":
        wanted = urls("OPV_SITES", value)
        if not wanted and not problems:
            problems.append("OPV_SITES contains no site addresses")
    excluded = urls("OPV_SITE_EXCLUDE", env.get("OPV_SITE_EXCLUDE", ""))

    if problems:
        raise ConfigError("\n".join(problems))
    return SiteConfig(wanted, excluded)


def state_folder(env: Mapping[str, str]) -> Path:
    """Return the local folder for the history of backups. It must not be in the archive."""
    value = env.get("OPV_STATE_DIR", "").strip()
    if not value:
        base = env.get("XDG_STATE_HOME", "").strip() or str(Path.home() / ".local" / "state")
        value = str(Path(base) / "onpremvault")
    folder = Path(value)
    if not folder.is_absolute():
        raise ConfigError(f"OPV_STATE_DIR must be an absolute path: {value}")
    data = env.get("OPV_DATA_DIR", "").strip()
    if data and folder.resolve().is_relative_to(Path(data).resolve()):
        raise ConfigError(f"OPV_STATE_DIR must not be inside OPV_DATA_DIR: {value}")
    return folder


@dataclass(frozen=True)
class WebConfig:
    """Where the status page listens, and when a mailbox or site counts as overdue."""

    host: str
    port: int
    max_age: timedelta


def load_web_config(env: Mapping[str, str]) -> WebConfig:
    """Read the settings of the status page from ``env``, reporting all problems at once."""
    problems: list[str] = []

    def number(name: str, default: int, highest: int) -> int:
        value = env.get(name, "").strip()
        if not value:
            return default
        if not (value.isascii() and value.isdigit() and 1 <= int(value) <= highest):
            problems.append(f"{name} must be a number from 1 to {highest}: {value}")
            return default
        return int(value)

    host = env.get("OPV_WEB_HOST", "").strip() or "127.0.0.1"
    try:
        local = ip_address(host).is_loopback
    except ValueError:
        local = False
    if not local:
        problems.append(
            f"OPV_WEB_HOST must be a loopback address such as 127.0.0.1: {host}. The status page "
            "is not encrypted, so other computers must use a tunnel, for example of SSH."
        )
    port = number("OPV_WEB_PORT", 8080, 65535)
    hours = number("OPV_STATUS_MAX_AGE_HOURS", 26, 24 * 365)

    if problems:
        raise ConfigError("\n".join(problems))
    return WebConfig(host, port, timedelta(hours=hours))


def site_url(text: str) -> str:
    """Write the address of a site in one way, so that addresses can be compared."""
    parts = urlsplit(text)
    return f"https://{parts.netloc}{unquote(parts.path).rstrip('/')}".lower()


_SIZE = re.compile(r"([0-9]+)([MGT]?)")
_SHIFT = {"": 0, "M": 20, "G": 30, "T": 40}
_MAILBOX = re.compile(r"[^@\s/]+@[^@\s/]+|[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _parse_features(value: str, problems: list[str]) -> tuple[Feature, ...]:
    """Parse a comma list of feature names; an empty value means the defaults."""
    if not value.strip():
        return DEFAULT_FEATURES
    names = {name.strip().lower() for name in value.split(",")} - {""}
    unknown = sorted(names - FEATURES.keys())
    if unknown:
        problems.append(
            f"OPV_FEATURES: unknown feature: {', '.join(unknown)} (known: {', '.join(FEATURES)})"
        )
    elif not names:
        problems.append("OPV_FEATURES contains no feature names")
    return tuple(feature for name, feature in FEATURES.items() if name in names)
