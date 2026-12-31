"""What happened in the past: every backup attempt with its numbers, in a local SQLite file.

The archive never depends on it. If it is lost, only statistics are lost.
"""

from onpremvault.history.reader import (
    Attempt,
    Cursor,
    History,
    Message,
    Part,
    PartStatus,
    Permission,
    Sample,
    SignIn,
)
from onpremvault.history.recorder import PartKey, Recorder
from onpremvault.history.texts import public_text, reason

__all__ = [
    "Attempt",
    "Cursor",
    "History",
    "Message",
    "Part",
    "PartKey",
    "PartStatus",
    "Permission",
    "Recorder",
    "Sample",
    "SignIn",
    "public_text",
    "reason",
]
