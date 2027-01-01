"""Compare the permissions in the token with what the enabled features need."""

from collections.abc import Iterable, Set
from dataclasses import dataclass, replace

from onpremvault.features import Feature


@dataclass(frozen=True)
class PermissionReport:
    """Which features can run, and which granted permissions nothing needs.

    Each feature has the permission that it needs now, which can be its fallback.
    """

    granted: tuple[Feature, ...]
    missing: tuple[Feature, ...]
    unneeded: tuple[str, ...]
    refused: frozenset[str] = frozenset()  # missing although the usual permission is granted


def check_permissions(
    features: Iterable[Feature], roles: Set[str], refused: Set[str] = frozenset()
) -> PermissionReport:
    """Match ``features`` with ``roles``, the permissions the token has.

    Only the exact read permission counts: a broader one such as ``Mail.ReadWrite`` is
    reported as unneeded instead of being accepted. ``refused`` are features that need their
    fallback, because Microsoft refuses the usual permission.
    """
    wanted = tuple(features)
    used = {name for f in wanted for name in (f.permission, f.fallback) if name}
    features = tuple(
        replace(f, permission=f.fallback)
        if f.fallback and (f.name in refused or f.fallback in roles)
        else f
        for f in wanted
    )
    return PermissionReport(
        granted=tuple(f for f in features if f.permission in roles),
        missing=tuple(f for f in features if f.permission not in roles),
        unneeded=tuple(sorted(roles - used)),
        refused=frozenset(
            f.name for f in features if f.name in refused and f.permission not in roles
        ),
    )


def is_read_only(permission: str) -> bool:
    """Tell whether a permission such as ``Mail.Read`` or ``Sites.Read.All`` only reads."""
    action = permission.split(".")[1:2]
    return bool(action) and action[0] in ("Read", "ReadBasic")
