"""What kind of problem stopped a backup: a fixed code for the history and for mails.

It comes from the type of an error, never from its text, which can contain paths and IDs.
"""

import errno
import re
import sqlite3

from onpremvault.config import ConfigError, MissingPermission
from onpremvault.graph.auth import AuthError, CertificateProblem, SignInUnavailable
from onpremvault.graph.client import LOCKED_STATUS, RETRY_STATUSES, GraphError
from onpremvault.storage.errors import (
    ArchiveError,
    DiskFailed,
    DiskFull,
    DiskMissing,
    NotEnoughSpace,
    WrongArchive,
    is_disk_failure,
)

SIGN_IN = "sign-in"
CERTIFICATE = "certificate"
PERMISSION = "permission"
NETWORK = "network"
DISK_MISSING = "disk-missing"
DISK_FULL = "disk-full"
DISK_FAILED = "disk-failed"
WRONG_ARCHIVE = "wrong-archive"
ARCHIVE = "archive"
INDEX = "index"
SETTINGS = "settings"
BUSY = "busy"
LOCKED = "locked"
DEPARTED = "departed"
OTHER = "other"

# The problems of the connection to Microsoft 365 that 'opv check --connection' can find, too.
CONNECTION = frozenset({SIGN_IN, CERTIFICATE, NETWORK})

_TEXTS = {
    SIGN_IN: "the sign-in to Microsoft 365 failed",
    CERTIFICATE: "the certificate or its key cannot be used, or the certificate has expired",
    PERMISSION: "a permission in Microsoft 365 is missing",
    NETWORK: "Microsoft 365 could not be reached or did not answer properly",
    DISK_MISSING: "the disk of the archive is missing",
    DISK_FULL: "the disk of the archive is full",
    DISK_FAILED: "a disk failed or cannot be written",
    WRONG_ARCHIVE: "the disk does not contain the expected archive",
    ARCHIVE: "the archive could not be used",
    INDEX: "the local index could not be used",
    SETTINGS: "the settings are not complete or not valid",
    BUSY: "another backup is still running",
    LOCKED: "locked in Microsoft 365",
    DEPARTED: "no longer in Microsoft 365",
    OTHER: "the reason is in the log on the server",
}


def cause_text(cause: str | None) -> str:
    """Describe a kind of problem. A newer version may have recorded one that is unknown here."""
    return _TEXTS.get(cause or OTHER, _TEXTS[OTHER])


# The number that Microsoft documents for a refused sign-in. The rest of its text has IDs.
_ENTRA_CODE = re.compile(r"\bAADSTS\d{1,9}\b")


def failure_text(cause: str | None, text: str) -> str:
    """Describe a failed backup for the history: the fixed text, and the code of Entra ID if any.

    ``text`` is the full error, or the result of this function.
    """
    code = _ENTRA_CODE.search(text)
    return cause_text(cause) + (f" ({code[0]})" if code else "")


def cause_of(error: BaseException) -> str:
    """Return the kind of problem that an error stands for."""
    if isinstance(error, GraphError):
        return _cause_of_answer(error.status)
    for types, cause in _TYPES:
        if isinstance(error, types):
            return cause
    if isinstance(error, OSError):
        if error.errno in (errno.ENOSPC, errno.EDQUOT):
            return DISK_FULL
        return DISK_FAILED if is_disk_failure(error) else OTHER
    return OTHER


def _cause_of_answer(status: int) -> str:
    if status == 401:
        return SIGN_IN
    if status == 403:
        return PERMISSION
    if status == LOCKED_STATUS:
        return LOCKED
    return NETWORK if status == 0 or status in RETRY_STATUSES else OTHER


# The first match counts, so special types come before general ones.
_TYPES: tuple[tuple[type[Exception], str], ...] = (
    (CertificateProblem, CERTIFICATE),
    (SignInUnavailable, NETWORK),
    (AuthError, SIGN_IN),
    (MissingPermission, PERMISSION),
    (ConfigError, SETTINGS),
    (DiskMissing, DISK_MISSING),
    (DiskFull, DISK_FULL),
    (NotEnoughSpace, DISK_FULL),
    (DiskFailed, DISK_FAILED),
    (WrongArchive, WRONG_ARCHIVE),
    (ArchiveError, ARCHIVE),
    (sqlite3.Error, INDEX),
)
