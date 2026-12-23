"""File names and text that is safe to store."""

import json
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from onpremvault.storage.names import MAX_NAME_BYTES, key_suffix, safe_name

MAX_TITLE = 60  # characters
_ROOM = MAX_NAME_BYTES - len("YYYYMMDD-HHMMSS__12345678.json")


def clean(value: Any) -> str:  # noqa: ANN401
    """Return text without halves of characters, which Graph sends for some cut subjects."""
    text = "" if value is None else str(value)
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def parse_time(value: Any) -> datetime:  # noqa: ANN401
    """Read a Graph time; without an offset it is UTC. Missing or wrong times become 1970."""
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return datetime(1970, 1, 1, tzinfo=UTC)
    return when.astimezone(UTC) if when.tzinfo else when.replace(tzinfo=UTC)


def file_name(when: datetime | None, title: Any, key: str, extension: str) -> str:  # noqa: ANN401
    """Build ``<time>_<title>_<hash of the key><extension>``."""
    title = re.sub(r"\s+", " ", clean(title)).strip()[:MAX_TITLE]
    # Shortened here and not by the store, which would cut off the hash.
    title = safe_name(title.encode()[:_ROOM].decode(errors="ignore") or "untitled")
    stamp = f"{when.astimezone(UTC):%Y%m%d-%H%M%S}_" if when else ""
    return f"{stamp}{title}_{key_suffix(key)}{extension}"


def folder_path(*names: str) -> str:
    """Join folder names, each of which may contain ``/`` or other special characters."""
    return "/".join(safe_name(clean(name)) for name in names)


def url_id(value: str) -> str:
    """Escape a Graph ID for use in a path."""
    return quote(value, safe="=!")


def to_json(value: Any) -> bytes:  # noqa: ANN401
    """Write JSON that is the same for the same data."""
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    # Halves of characters are written as \udXXX, which is how JSON spells them.
    return text.encode(errors="backslashreplace") + b"\n"
