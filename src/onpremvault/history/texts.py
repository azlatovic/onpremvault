"""Texts for the history. They never contain subjects, senders, or names of folders and files."""

import re

from onpremvault.graph.client import GraphError
from onpremvault.storage import NotEnoughSpace

MAX_LENGTH = 300

_ARCHIVED = re.compile(r"(/(?:store|added)/).*")
_CODE = re.compile(r"[A-Za-z0-9_.-]{1,60}")


def reason(error: object) -> str:
    """Describe an error in a way that is the same for the same kind of problem."""
    if isinstance(error, GraphError):
        code = error.code if _CODE.fullmatch(error.code) else "error"
        return f"HTTP {error.status} {code}" if error.status else code
    if isinstance(error, NotEnoughSpace):
        return "not enough space for a file"
    return public_text(str(error))


def public_text(text: str) -> str:
    """Return the first line, shortened and without paths inside the archive."""
    line = next(iter(text.splitlines()), "")
    line = _ARCHIVED.sub(r"\1...", line)
    return line if len(line) <= MAX_LENGTH else line[: MAX_LENGTH - 3] + "..."
