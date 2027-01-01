"""Which SharePoint sites to back up."""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from onpremvault.config import SiteConfig, site_url
from onpremvault.graph.client import LOCKED_STATUS, GraphClient, GraphError
from onpremvault.storage.names import safe_name

log = logging.getLogger(__name__)

# Created by Microsoft in every tenant; they hold no documents of the customer.
SYSTEM = ("/sites/contenttypehub", "/search")
_COLLECTIONS = ("sites", "teams")  # below these, addresses do not belong to the root site


@dataclass(frozen=True)
class Site:
    """A site or subsite. ``url`` is in lower case, ``name`` is the path as people know it."""

    id: str
    url: str
    name: str

    @property
    def key(self) -> str:
        """The ID without the host name, which changes if the tenant is renamed."""
        return ",".join(self.id.split(",")[-2:])

    @property
    def folder(self) -> str:
        """The name of its folder in the archive."""
        return folder_name(self.name)


def folder_name(path: str) -> str:
    """Return the name of a site's folder in the archive."""
    return safe_name(path.strip("/").replace("/", "_") or "root")


@dataclass
class SiteSelection:
    """The sites to back up, and wanted ones that could not be found.

    ``locked`` has the paths of wanted sites of which Graph only says that they are locked.
    """

    sites: list[Site] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    locked: list[str] = field(default_factory=list)


def select_sites(client: GraphClient, config: SiteConfig) -> SiteSelection:
    """Look up the configured sites and their subsites; needs ``Sites.Read.All``."""
    problems: list[str] = []
    locked: list[str] = []
    found: dict[str, Site] = {}
    unused = set(config.excluded)

    def add(data: dict[str, Any], *, listed: bool = False) -> None:
        """Add a site and everything below it, unless it is excluded."""
        if not data.get("webUrl"):
            problems.append(f"site {data.get('id')}: Graph reports no address")
            return
        site = _site(data)
        if site.id in found:
            return
        matching = {excluded for excluded in config.excluded if covers(excluded, site.url)}
        unused.difference_update(matching)
        if matching:
            return
        if reason := _unsupported(site, data):
            if listed:
                problems.append(f"{site.name}: {reason} is not backed up")
            else:
                log.info("%s: skipped, %s", site.name, reason)
            return
        found[site.id] = site
        # The documentation does not say whether getAllSites returns subsites.
        try:
            below = list(client.iter_items(f"/sites/{site.id}/sites"))
        except GraphError as error:
            if error.status == LOCKED_STATUS:  # the backup of the site reports it
                log.info("%s: locked, so its subsites cannot be listed", site.name)
            else:
                problems.append(f"{site.name}: cannot list its subsites: {error}")
            return
        for subsite in below:
            add(subsite)

    if config.wanted is None:
        try:
            everything: Iterable[dict[str, Any]] = list(client.iter_items("/sites/getAllSites"))
        except GraphError as error:
            problems.append(f"cannot list the sites: {error}")
            return SiteSelection([], problems)
        for data in everything:
            add(data)
    else:
        for url in config.wanted:
            path = urlsplit(url).path or "/"
            try:
                add(client.get_json(_lookup(url)), listed=True)
            except GraphError as error:
                if error.status == LOCKED_STATUS:
                    locked.append(path)
                    continue
                missing = error.status == 404
                reason = "there is no such site" if missing else f"cannot look up the site: {error}"
                problems.append(f"{path}: {reason}")
    for url in sorted(unused):
        log.warning("OPV_SITE_EXCLUDE: %s matches no selected site", urlsplit(url).path or "/")
    return SiteSelection(sorted(found.values(), key=lambda site: site.url), problems, locked)


def _site(data: dict[str, Any]) -> Site:
    url = str(data["webUrl"])
    return Site(data["id"], site_url(url), _path(url) or "/")


def _path(url: str) -> str:
    """Return the path of a URL with its original capital letters."""
    return unquote(urlsplit(url).path).rstrip("/")


def _lookup(url: str) -> str:
    parts = urlsplit(url)
    return f"/sites/{parts.netloc}" + (f":{quote(parts.path)}" if parts.path else "")


def covers(excluded: str, url: str) -> bool:
    """Tell whether an address is an excluded one or below it."""
    rest = url.removeprefix(excluded)
    if url == excluded:
        return True
    if rest == url or not rest.startswith("/"):
        return False
    is_root = not urlsplit(excluded).path
    return not is_root or rest.split("/")[1] not in _COLLECTIONS


def _unsupported(site: Site, data: dict[str, Any]) -> str | None:
    host = urlsplit(site.url).netloc.partition(".")[0]
    if data.get("isPersonalSite") or host.endswith("-my"):
        return "a personal OneDrive site"
    path = urlsplit(site.url).path
    if any(path == system or path.startswith(system + "/") for system in SYSTEM):
        return "a system site"
    return None
