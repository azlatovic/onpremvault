"""Which mailboxes to back up."""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from onpremvault.config import MailboxConfig
from onpremvault.graph.client import GraphClient, GraphError

log = logging.getLogger(__name__)

FIELDS = "id,mail,userPrincipalName,userType,proxyAddresses"


@dataclass(frozen=True)
class Mailbox:
    """A user or shared mailbox. The ID never changes, the address can."""

    user_id: str
    address: str
    names: frozenset[str] = frozenset()  # everything it may be called, in lower case

    @property
    def url(self) -> str:
        return f"/users/{self.user_id}"


@dataclass
class Selection:
    """The mailboxes to back up, and wanted ones that could not be found.

    ``listed`` are the IDs of all that Microsoft listed, also of excluded ones.
    """

    mailboxes: list[Mailbox] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    listed: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Wording:
    """How messages call what is selected."""

    what: str
    missing: str
    exclude: str  # the setting


_MAILBOXES = Wording("mailbox", "there is no such mailbox", "OPV_MAILBOX_EXCLUDE")


def select_mailboxes(client: GraphClient, config: MailboxConfig) -> Selection:
    """Look up the configured mailboxes; needs ``User.Read.All``."""
    return select_users(client, config, _MAILBOXES)


def select_users(
    client: GraphClient, config: MailboxConfig, wording: Wording, *, everybody: bool = False
) -> Selection:
    """Look up users. ``everybody`` includes those without a mail address."""
    selection = Selection()
    found: Iterable[Mailbox]
    if config.wanted is None:
        # Shared mailboxes are ordinary, usually disabled, users. Guests have no mailbox here.
        users = client.iter_items("/users", params={"$select": FIELDS, "$top": "999"})
        found = [
            _mailbox(user)
            for user in users
            if (everybody or user.get("mail")) and user.get("userType") != "Guest"
        ]
    else:
        found = []
        for name in config.wanted:
            try:
                user = _find(client, name)
            except GraphError as error:
                selection.problems.append(f"{name}: cannot look up this {wording.what}: {error}")
                continue
            if user is None:
                selection.problems.append(f"{name}: {wording.missing}")
            else:
                found.append(_mailbox(user))

    by_id = {mailbox.user_id: mailbox for mailbox in found}
    selection.listed = frozenset(by_id)
    excluded = set(config.excluded)
    for name in sorted(excluded - {name for mailbox in by_id.values() for name in mailbox.names}):
        log.warning("%s: %s matches no selected %s", wording.exclude, name, wording.what)
    selection.mailboxes = sorted(
        (mailbox for mailbox in by_id.values() if not mailbox.names & excluded),
        key=lambda mailbox: mailbox.address,
    )
    return selection


def _find(client: GraphClient, name: str) -> dict[str, Any] | None:
    """Find a user by ID, sign-in name or any of the mailbox's addresses."""
    try:
        return client.get_json(f"/users/{quote(name, safe='@')}", params={"$select": FIELDS})
    except GraphError as error:
        if error.status != 404:
            raise
    if "@" not in name:
        return None
    text = name.replace("'", "''")
    condition = f"mail eq '{text}' or proxyAddresses/any(p:p eq 'smtp:{text}')"
    users = client.iter_items("/users", params={"$filter": condition, "$select": FIELDS})
    return next(iter(users), None)


def _mailbox(user: dict[str, Any]) -> Mailbox:
    address = str(user.get("mail") or user["userPrincipalName"]).lower()
    aliases = [str(alias).lower().removeprefix("smtp:") for alias in user.get("proxyAddresses", [])]
    names = {user["id"].lower(), address, str(user.get("userPrincipalName", "")).lower(), *aliases}
    return Mailbox(user["id"], address, frozenset(names))
