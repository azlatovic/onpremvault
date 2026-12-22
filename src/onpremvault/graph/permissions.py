"""Compare the permissions in the token with what the enabled features need."""

from collections.abc import Iterable, Set
from dataclasses import dataclass

from onpremvault.features import Feature


@dataclass(frozen=True)
class PermissionReport:
    """Which features can run, and which granted permissions nothing needs."""

    granted: tuple[Feature, ...]
    missing: tuple[Feature, ...]
    unneeded: tuple[str, ...]


def check_permissions(features: Iterable[Feature], roles: Set[str]) -> PermissionReport:
    """Match ``features`` with ``roles``, the permissions the token has.

    Only the exact read permission counts: a broader one such as ``Mail.ReadWrite`` is
    reported as unneeded instead of being accepted.
    """
    features = tuple(features)
    return PermissionReport(
        granted=tuple(f for f in features if f.permission in roles),
        missing=tuple(f for f in features if f.permission not in roles),
        unneeded=tuple(sorted(roles - {f.permission for f in features})),
    )


def is_read_only(permission: str) -> bool:
    """Tell whether a permission such as ``Mail.Read`` or ``Sites.Read.All`` only reads."""
    action = permission.split(".")[1:2]
    return bool(action) and action[0] in ("Read", "ReadBasic")
