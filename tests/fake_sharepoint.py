"""Fake SharePoint sites and libraries behind the fake Graph server, for whole backups."""

import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Self
from urllib.parse import unquote

from fake_graph import FakeGraph, Received, Reply, graph_error

from onpremvault.sharepoint.quickxor import QuickXorHash

HOST = "example.sharepoint.com"
Json = dict[str, Any]


def quickxor(content: bytes) -> str:
    digest = QuickXorHash()
    digest.update(content)
    return digest.digest()


@dataclass
class FakeItem:
    id: str
    name: str
    parent: str | None
    content: bytes | None = None  # None for folders and things without content
    facets: Json = field(default_factory=dict)
    version: int = 1
    modified: str = "2026-01-02T03:04:05Z"
    sent: bytes | None = None  # what a download returns, if not the content
    hash: str | None = ""  # "": the right one; None: Graph reports no hash

    def to_json(self) -> Json:
        data: Json = {
            "id": self.id,
            "name": self.name,
            "eTag": f'"{self.id},{self.version}"',
            "lastModifiedDateTime": self.modified,
            "webUrl": f"https://{HOST}/{self.id}",
            "size": len(self.content or b""),
            **self.facets,
        }
        if self.parent:
            data["parentReference"] = {"id": self.parent, "driveId": "d"}
        if self.content is not None:
            hash = quickxor(self.content) if self.hash == "" else self.hash
            data["file"] = {"hashes": {"quickXorHash": hash}} if hash else {}
        return data


@dataclass
class FakeDrive:
    """A library. Microsoft does not document two things, so tests can choose:

    ``report_children``: whether the items inside a deleted or restored folder are reported too.
    """

    id: str
    name: str
    report_children: bool = True
    items: dict[str, FakeItem] = field(default_factory=dict)
    bin: dict[str, FakeItem] = field(default_factory=dict)
    changes: list[str] = field(default_factory=list)
    oldest_token: int = 0
    page: int = 100
    repeat: bool = False  # report an old state of every item first
    outdated: set[str] = field(default_factory=set)  # reported as deleted although they exist
    old_states: list[Json] = field(default_factory=list)  # reported although no longer true

    def __post_init__(self) -> None:
        self.root = f"{self.id}-root"
        self.items[self.root] = FakeItem(self.root, "root", None, facets={"root": {}, "folder": {}})
        self.changes.append(self.root)

    def folder(self, id: str, name: str, parent: str | None = None) -> str:
        return self.put(FakeItem(id, name, parent or self.root, facets={"folder": {}}))

    def file(
        self,
        id: str,
        name: str,
        content: bytes = b"x",
        parent: str | None = None,
        **options: Any,  # noqa: ANN401
    ) -> str:
        return self.put(FakeItem(id, name, parent or self.root, content, **options))

    def put(self, item: FakeItem) -> str:
        self.items[item.id] = item
        self.changes.append(item.id)
        return item.id

    def edit(self, id: str, **values: Any) -> None:  # noqa: ANN401
        """Change any attribute: a rename, a move, new content or only a column."""
        item = self.items[id]
        for name, value in values.items():
            setattr(item, name, value)
        item.version += 1
        self.changes.append(id)

    def delete(self, id: str) -> None:
        below = [item.id for item in list(self.items.values()) if item.parent == id]
        for child in below:
            before = len(self.changes)
            self.delete(child)
            if not self.report_children:
                del self.changes[before:]
        self.bin[id] = self.items.pop(id)
        self.changes.append(id)

    def restore(self, id: str) -> None:
        self.items[id] = self.bin.pop(id)
        self.changes.append(id)
        for child in [item.id for item in self.bin.values() if item.parent == id]:
            before = len(self.changes)
            self.restore(child)
            if not self.report_children:
                del self.changes[before:]

    def state(self, id: str) -> Json:
        if id in self.items:
            return self.items[id].to_json()
        return {"id": id, "deleted": {"state": "deleted"}, "parentReference": {"driveId": "d"}}


@dataclass
class FakeSite:
    id: str
    path: str
    drives: dict[str, FakeDrive] = field(default_factory=dict)
    subsites: list["FakeSite"] = field(default_factory=list)
    personal: bool = False
    unlisted: set[str] = field(default_factory=set)  # libraries that exist but are not listed
    host: str = HOST

    def drive(self, id: str, name: str = "Documents", **options: Any) -> FakeDrive:  # noqa: ANN401
        self.drives[id] = FakeDrive(id, name, **options)
        return self.drives[id]

    def to_json(self) -> Json:
        extra = {"isPersonalSite": True} if self.personal else {}
        return {"id": self.id, "webUrl": f"https://{self.host}{self.path}", **extra}


class FakeSharePoint:
    """Answers Graph requests for sites; files come from a second server, as in real life."""

    def __init__(self) -> None:
        self.sites: list[FakeSite] = []
        self.failures: dict[str, Reply] = {}
        self.once: list[tuple[str, Reply]] = []  # pattern and a reply that is used once
        self.cuts: list[int] = []  # the next downloads break after so many bytes
        self.ranges = True
        self.delay = 0.0
        self.on_download: Callable[[str], None] = lambda id: None
        self.most_at_once = 0
        self._active: Counter[str] = Counter()
        self._lock = threading.Lock()
        self.server = FakeGraph(self.answer)
        self.host = FakeGraph(self._download)
        self.url = self.server.url  # where links to further pages lead

    def __enter__(self) -> Self:
        self.server.__enter__()
        self.host.__enter__()
        return self

    def __exit__(self, *problem: Any) -> None:  # noqa: ANN401
        self.server.__exit__(*problem)
        self.host.__exit__(*problem)

    def site(self, path: str, **options: Any) -> FakeSite:  # noqa: ANN401
        number = len(self.sites) + 1
        site = FakeSite(f"{HOST},{number}a,{number}b", path, **options)
        self.sites.append(site)
        return site

    def drives(self) -> dict[str, FakeDrive]:
        return {id: drive for site in self._all_sites() for id, drive in site.drives.items()}

    def _all_sites(self) -> Iterator[FakeSite]:
        queue = list(self.sites)
        while queue:
            site = queue.pop()
            yield site
            queue += site.subsites

    def requests(self, pattern: str = "") -> list[str]:
        paths = [unquote(request.path) for request in self.server.received]
        return [path for path in paths if re.search(pattern, path)]

    def downloads(self) -> list[str]:
        """Return the IDs of the files that were sent, in order."""
        return [unquote(request.path).split("/")[-1] for request in self.host.received]

    def forget_requests(self) -> None:
        self.server.received.clear()
        self.host.received.clear()

    # --- answers

    def answer(self, request: Received) -> Reply:
        path = unquote(request.path)
        for pattern, reply in self.failures.items():
            if re.search(pattern, path):
                return reply
        for number, (pattern, reply) in enumerate(self.once):
            if re.search(pattern, path):
                del self.once[number]
                return reply
        match path.strip("/").split("/"):
            case ["sites", "getAllSites"]:
                return self._page([site.to_json() for site in self.sites], request)
            case ["sites", id, "sites"]:
                return self._page([sub.to_json() for sub in self._find(id).subsites], request)
            case ["sites", id, "drives"]:
                site = self._find(id)
                drives = [d for d in site.drives.values() if d.id not in site.unlisted]
                return self._page([{"id": d.id, "name": d.name} for d in drives], request)
            case ["sites", id] if "," in id:
                for site in self._all_sites():
                    if site.id == id:
                        return Reply(json=site.to_json())
                return graph_error(404, "itemNotFound")
            case ["sites", *rest]:
                host, _, where = "/".join(rest).partition(":")
                for site in self._all_sites():
                    if site.host == host and site.path.lower() == where.lower():
                        return Reply(json=site.to_json())
            case ["drives", id, *rest] if id in self.drives():
                return self._drive(self.drives()[id], rest, request)
        return graph_error(404, "itemNotFound")

    def _find(self, id: str) -> FakeSite:
        return next(site for site in self._all_sites() if site.id == id)

    def _drive(self, drive: FakeDrive, parts: list[str], request: Received) -> Reply:
        match parts:
            case []:
                return Reply(json={"id": drive.id})
            case ["root", "delta"]:
                return self._delta(drive, request)
            case ["items", id] if id in drive.items:
                return Reply(json={**drive.state(id), **self._address(drive, id)})
            case ["items", id, "children"] if id in drive.items:
                children = [i.to_json() for i in drive.items.values() if i.parent == id]
                return self._page(children, request)
            case ["items", id, "content"] if id in drive.items:
                return Reply(302, headers={"Location": self._address(drive, id).popitem()[1]})
        return graph_error(404, "itemNotFound")

    def _address(self, drive: FakeDrive, id: str) -> dict[str, str]:
        address = f"{self.host.url}/{drive.id}/{id}?tempauth=secret-address"
        return {"@microsoft.graph.downloadUrl": address}

    def _delta(self, drive: FakeDrive, request: Received) -> Reply:
        now = int(request.query.get("until", [str(len(drive.changes))])[0])
        token = request.query.get("token")
        if token:
            if int(token[0]) < drive.oldest_token:
                return graph_error(410, "resyncChangesApplyDifferences")
            latest = list(dict.fromkeys(reversed(drive.changes[int(token[0]) : now])))[::-1]
            items = [
                {"id": id, "deleted": {}} if id in drive.outdated else drive.state(id)
                for id in latest
            ]
        else:
            items = [item.to_json() for item in list(drive.items.values())]
        items = [*drive.old_states, *items]
        if drive.repeat:
            old = [{**item, "name": "old name"} for item in items if "root" not in item]
            items = [*old, *items]
        url = f"{self.url}{request.path}"
        since = f"&token={token[0]}" if token else ""
        link = {"@odata.deltaLink": f"{url}?token={now}"}
        return self._page(items, request, f"until={now}{since}", link, drive.page)

    def _page(
        self,
        items: list[Json],
        request: Received,
        query: str = "",
        last: Json | None = None,
        size: int = 3,
    ) -> Reply:
        start = int(request.query.get("skip", ["0"])[0])
        answer: Json = {"value": items[start : start + size]}
        if start + size < len(items):
            url = f"{self.url}{request.path}"
            answer["@odata.nextLink"] = f"{url}?skip={start + size}&{query}"
        else:
            answer |= last or {}
        return Reply(json=answer)

    # --- files

    def _download(self, request: Received) -> Reply:
        assert "authorization" not in request.headers
        drive_id, id = unquote(request.path).strip("/").split("/")
        with self._counted():
            self.on_download(id)
            item = self.drives()[drive_id].items.get(id)
        if item is None:
            return Reply(404)
        content = item.content if item.sent is None else item.sent
        assert content is not None
        with self._lock:
            cut = self.cuts.pop(0) if self.cuts else None
        wanted = request.headers.get("range")
        if not wanted or not self.ranges:
            return Reply(body=content, cut_after=cut)
        start = int(wanted.removeprefix("bytes=").removesuffix("-"))
        headers = {"Content-Range": f"bytes {start}-{len(content) - 1}/{len(content)}"}
        return Reply(206, body=content[start:], headers=headers, cut_after=cut)

    @contextmanager
    def _counted(self) -> Iterator[None]:
        with self._lock:
            self._active["all"] += 1
            self.most_at_once = max(self.most_at_once, self._active["all"])
        try:
            time.sleep(self.delay)
            yield
        finally:
            with self._lock:
                self._active["all"] -= 1
