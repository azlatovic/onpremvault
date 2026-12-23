"""File names that are valid on Linux and on SMB/Windows."""

import hashlib
import os
import re
import unicodedata

MAX_NAME_BYTES = 180
TEMP_PREFIX = ".tmp-"
TEMP_NAME = re.compile(r"\.tmp-[0-9a-f]{16}")  # what the writer really uses
HASH_DIGITS = 12

_FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f\ud800-\udfff]')
_DEVICE = re.compile(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?", re.IGNORECASE)
_MAX_EXTENSION_BYTES = 20


def safe_name(name: str) -> str:
    """Turn any name into a valid file name. Safe names are returned unchanged."""
    name = _FORBIDDEN.sub("_", unicodedata.normalize("NFC", name)).strip().rstrip(". ")
    if not name:
        return "_"
    lower = name.lower()
    if lower.startswith(TEMP_PREFIX) or _DEVICE.fullmatch(name):
        name = "_" + name
    return _shorten(name)


def safe_path(path: str) -> str:
    """Apply ``safe_name`` to every part of a relative path with ``/`` separators."""
    return "/".join(safe_name(part) for part in path.split("/"))


def version_path(path: str, run_id: str, sha256: str, number: int = 1) -> str:
    """Return the name for new content if ``path`` is taken by other content.

    A ``number`` above 1 gives further names, in case that one is taken too.
    """
    end = f"~{number}" if number > 1 else ""
    return _insert(path, f".{run_id}.{sha256[:HASH_DIGITS]}{end}")


def with_suffix(path: str, suffix: str) -> str:
    """Insert ``~suffix`` before the extension of the last part of ``path``."""
    return _insert(path, f"~{suffix}")


def key_suffix(key: str) -> str:
    """Return a short, stable suffix that tells items with the same path apart."""
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:8]


def split_extension(name: str) -> tuple[str, str]:
    """Split off the extension, unless it is too long to be a real one."""
    stem, extension = os.path.splitext(name)
    if len(extension.encode()) > _MAX_EXTENSION_BYTES:
        return name, ""
    return stem, extension


def _insert(path: str, text: str) -> str:
    """Insert ``text`` before the extension of the last part, which stays short enough."""
    folder, slash, name = path.rpartition("/")
    stem, extension = split_extension(name)
    return f"{folder}{slash}{_fit(stem, text + extension)}"


def _shorten(name: str) -> str:
    return name if len(name.encode()) <= MAX_NAME_BYTES else _fit(*split_extension(name))


def _fit(stem: str, ending: str) -> str:
    """Join both; if that is too long, cut the stem, without splitting a character."""
    room = MAX_NAME_BYTES - len(ending.encode())
    if len(stem.encode()) > room:
        stem = stem.encode()[:room].decode(errors="ignore").rstrip(". ")
    return stem + ending
