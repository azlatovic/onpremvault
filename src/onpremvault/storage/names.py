"""File names that are valid on Linux and on SMB/Windows."""

import hashlib
import os
import re
import unicodedata

MAX_NAME_BYTES = 180
VERSIONS_FOLDER = ".versions"
TEMP_PREFIX = ".tmp-"

_FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f\ud800-\udfff]')
_DEVICE = re.compile(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?", re.IGNORECASE)
_MAX_EXTENSION_BYTES = 20


def safe_name(name: str) -> str:
    """Turn any name into a valid file name. Safe names are returned unchanged."""
    name = _FORBIDDEN.sub("_", unicodedata.normalize("NFC", name)).strip().rstrip(". ")
    if not name:
        return "_"
    lower = name.lower()
    if lower == VERSIONS_FOLDER or lower.startswith(TEMP_PREFIX) or _DEVICE.fullmatch(name):
        name = "_" + name
    return _shorten(name)


def safe_path(path: str) -> str:
    """Apply ``safe_name`` to every part of a relative path with ``/`` separators."""
    return "/".join(safe_name(part) for part in path.split("/"))


def version_path(path: str, run_id: str, sha256: str) -> str:
    """Return where the content written to ``path`` in this run goes once superseded."""
    folder, _, name = path.rpartition("/")
    stem, extension = split_extension(name)
    parts = [folder] if folder else []
    return "/".join([*parts, VERSIONS_FOLDER, f"{stem}.{run_id}.{sha256[:12]}{extension}"])


def with_suffix(path: str, suffix: str) -> str:
    """Insert ``~suffix`` before the extension of the last part of ``path``."""
    folder, slash, name = path.rpartition("/")
    stem, extension = split_extension(name)
    return f"{folder}{slash}{stem}~{suffix}{extension}"


def key_suffix(key: str) -> str:
    """Return a short, stable suffix that tells items with the same path apart."""
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:8]


def split_extension(name: str) -> tuple[str, str]:
    """Split off the extension, unless it is too long to be a real one."""
    stem, extension = os.path.splitext(name)
    if len(extension.encode()) > _MAX_EXTENSION_BYTES:
        return name, ""
    return stem, extension


def _shorten(name: str) -> str:
    """Cut the stem so that the name fits, without splitting a character."""
    if len(name.encode()) <= MAX_NAME_BYTES:
        return name
    stem, extension = split_extension(name)
    room = MAX_NAME_BYTES - len(extension.encode())
    stem = stem.encode()[:room].decode(errors="ignore").rstrip(". ")
    return stem + extension
