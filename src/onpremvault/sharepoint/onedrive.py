"""Whose OneDrive to back up, how large they are, and whether Graph lets us read them."""

import logging
from collections.abc import Callable, Iterable, Set
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import islice
from urllib.parse import quote

from onpremvault.config import MailboxConfig
from onpremvault.features import FEATURES, Feature
from onpremvault.graph.client import LOCKED_STATUS, GraphClient, GraphError
from onpremvault.mail.mailboxes import Mailbox, Selection, Wording, select_users

log = logging.getLogger(__name__)

NAME = "onedrive"
AT_ONCE = 4
TRIES = 50  # users to ask at most, to see whether the permission is enough

_WORDING = Wording("OneDrive user", "there is no such user", "OPV_ONEDRIVE_EXCLUDE")


class NoDrive(Exception):
    """This user has no OneDrive."""


@dataclass
class Sizes:
    """What Microsoft counts as used, by address. It can include old versions of files."""

    used: dict[str, int] = field(default_factory=dict)
    failed: int = 0  # users whose OneDrive could not be read


def select_onedrives(client: GraphClient, config: MailboxConfig) -> Selection:
    """Look up the configured users; needs ``User.Read.All``. Not everybody has a OneDrive."""
    return select_users(client, config, _WORDING, everybody=True)


def find_drive(client: GraphClient, user: Mailbox) -> str:
    """Return the ID of the user's OneDrive; raises ``NoDrive``.

    An app never creates one with this question; that only happens for a user who is signed in.
    """
    return str(_drive(client, user.user_id)["id"])


def _drive(client: GraphClient, user: str) -> dict[str, object]:
    try:
        return client.get_json(f"/users/{user}/drive")
    except GraphError as error:
        if error.status == 404:
            raise NoDrive from error
        raise


def measure(client: GraphClient) -> Sizes:
    """Ask for the used space of every OneDrive in the tenant."""
    sizes = Sizes()
    client = client.with_shared_pause()
    users = select_onedrives(client, MailboxConfig(None)).mailboxes

    def ask(user: Mailbox) -> int | GraphError | None:
        try:
            quota = _drive(client, user.user_id).get("quota")
        except NoDrive:
            return None
        except GraphError as error:
            return error
        used = quota.get("used") if isinstance(quota, dict) else None
        return used if isinstance(used, int) else 0

    refused: GraphError | None = None
    with ThreadPoolExecutor(AT_ONCE, "onedrive") as pool:
        for user, found in zip(users, pool.map(ask, users), strict=True):
            if isinstance(found, GraphError):
                log.warning("%s: the size of the OneDrive is not known: %s", user.address, found)
                sizes.failed += 1
                if found.status != LOCKED_STATUS:  # that says nothing about the others
                    refused = found
            elif found is not None:
                sizes.used[user.address] = found
    if refused and not sizes.used:
        raise refused  # it is the same problem for everybody
    return sizes


def find_refused(
    connect: Callable[[], GraphClient],
    features: Iterable[Feature],
    roles: Set[str],
    config: Callable[[], MailboxConfig],
) -> frozenset[str]:
    """Return the features that Graph refuses although their permission is granted.

    By its documentation, an app cannot read ``/users/{id}/drive`` at all; in practice
    ``Sites.Read.All`` is enough. If that ever changes, ``Files.Read.All`` is needed. One OneDrive
    can also be locked by an administrator, so all that are asked for must be refused.
    """
    feature = FEATURES[NAME]
    enabled = {each.name for each in features}
    if (
        NAME not in enabled
        or feature.permission not in roles
        or feature.fallback in roles
        or FEATURES["users"].permission not in roles
    ):
        return frozenset()
    refused = False
    try:
        client = connect()
        wanted = config().wanted
        if wanted is None:
            users = client.iter_items("/users", params={"$select": "id", "$top": "999"})
            names = [str(user["id"]) for user in islice(users, TRIES)]
        else:
            names = list(wanted[:TRIES])
        for name in names:
            try:
                _drive(client, quote(name, safe="@"))
                return frozenset()
            except NoDrive:
                continue
            except GraphError as error:
                if error.status == LOCKED_STATUS:
                    continue
                if error.status != 403:
                    raise
                refused = True
    except GraphError as error:
        log.warning("cannot tell whether OneDrive can be read: %s", error)
        return frozenset()
    return frozenset({NAME}) if refused else frozenset()
