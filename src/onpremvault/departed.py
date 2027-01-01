"""What is in the archive but no longer in Microsoft 365, as opposed to only not selected.

An answer is needed for that, never silence: a user or site counts as departed only if Microsoft
says for exactly this ID that it does not exist.
"""

import logging
from collections.abc import Iterable, Set
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from onpremvault.graph.client import GraphClient, GraphError
from onpremvault.history import PartKey

log = logging.getLogger(__name__)

AT_ONCE = 4


def find_departed(
    client: GraphClient, parts: Iterable[PartKey], before: Set[PartKey], site_host: str | None
) -> set[PartKey]:
    """Ask for each mailbox, site and OneDrive whether it still exists.

    ``before`` are those that had departed at the last run; they still have if it cannot be told
    now. ``site_host`` is the host name in the IDs of sites, if it is known.
    """
    parts = sorted(parts)
    if site_host is None and any(part.kind == "site" for part in parts):
        try:
            site_host = str(client.get_json("/sites/root")["id"]).split(",")[0]
        except (GraphError, KeyError) as error:
            log.warning("cannot tell which sites still exist: %s", error)

    def ask(part: PartKey) -> bool:
        if part.kind == "site" and site_host is None:
            return part in before
        try:
            return not _exists(client, part, site_host)
        except GraphError as error:
            log.warning("%s: cannot tell whether it still exists: %s", ":".join(part), error)
            return part in before

    with ThreadPoolExecutor(AT_ONCE, "departed") as pool:
        return {part for part, gone in zip(parts, pool.map(ask, parts), strict=True) if gone}


def _exists(client: GraphClient, part: PartKey, site_host: str | None) -> bool:
    key = quote(part.key, safe=",")
    try:
        if part.kind == "site":
            client.get_json(f"/sites/{site_host},{key}", params={"$select": "id"})
        elif part.kind == "onedrive":
            client.get_json(f"/users/{key}/drive", params={"$select": "id"})
        else:
            user = client.get_json(f"/users/{key}", params={"$select": "id,mail"})
            return bool(user.get("mail"))  # without an address there is no mailbox
    except GraphError as error:
        if error.status == 404:
            return False
        raise
    return True
