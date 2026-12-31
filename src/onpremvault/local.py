"""Settings and secrets that stay on this computer, never in the archive."""

import contextlib
import json
import os
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from onpremvault.config import ConfigError

FOLDER_MODE = 0o700


def config_folder(env: Mapping[str, str]) -> Path:
    """Return the folder for settings that ``opv web`` can change."""
    value = env.get("OPV_CONFIG_DIR", "").strip()
    if not value:
        base = env.get("XDG_CONFIG_HOME", "").strip() or str(Path.home() / ".config")
        value = str(Path(base) / "onpremvault")
    return _outside_the_archive("OPV_CONFIG_DIR", value, env)


def secrets_folder(env: Mapping[str, str]) -> Path:
    """Return the folder for passwords and their hashes."""
    value = env.get("OPV_SECRETS_DIR", "").strip() or str(config_folder(env) / "secrets")
    return _outside_the_archive("OPV_SECRETS_DIR", value, env)


def _outside_the_archive(name: str, value: str, env: Mapping[str, str]) -> Path:
    folder = Path(value)
    if not folder.is_absolute():
        raise ConfigError(f"{name} must be an absolute path: {value}")
    data = env.get("OPV_DATA_DIR", "").strip()
    if data and folder.resolve().is_relative_to(Path(data).resolve()):
        raise ConfigError(f"{name} must not be inside OPV_DATA_DIR: {value}")
    return folder


def write_private(path: Path, data: Mapping[str, Any]) -> None:
    """Replace a JSON file completely or not at all; only its owner can read it."""
    with prepare_private(path, data) as put_in_place:
        put_in_place()


@contextmanager
def prepare_private(path: Path, data: Mapping[str, Any]) -> Iterator[Callable[[], None]]:
    """Write the new content beside the file; it replaces the file only when that is called.

    So whatever can fail, such as a full disk, fails before something else relies on it.
    """
    path.parent.mkdir(FOLDER_MODE, parents=True, exist_ok=True)
    # mkstemp creates the file with mode 0600, so it is never readable for others.
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(json.dumps(data, indent=2, ensure_ascii=False).encode() + b"\n")
            file.flush()
            os.fsync(file.fileno())
        yield lambda: _replace(temporary, path)
    finally:
        with contextlib.suppress(OSError):  # it is gone if it was put in place
            os.unlink(temporary)


def _replace(temporary: str, path: Path) -> None:
    os.replace(temporary, path)
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def read_private(path: Path) -> dict[str, Any] | None:
    """Read a file of ``write_private``; None if there is none. Raises ``ValueError`` if damaged."""
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except ValueError as error:
        raise ValueError(f"{path} is damaged") from error
    if not isinstance(data, dict):
        raise ValueError(f"{path} is damaged")
    return data
