"""Settings read from ``OPV_*`` environment variables."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from onpremvault.features import DEFAULT_FEATURES, FEATURES, Feature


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
