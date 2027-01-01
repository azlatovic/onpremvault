"""One document library in one run: what changed, and storing it.

Graph reports changes by item ID and without paths, and a renamed folder does not make it report
the files inside. So the folder tree is remembered from run to run, next to the delta link.
"""

import json
import logging
import threading
from collections import Counter
from collections.abc import Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from io import BytesIO
from itertools import batched
from typing import Any

from onpremvault.graph.client import LOCKED_STATUS, GraphClient, GraphError, ResyncRequired
from onpremvault.history.texts import reason
from onpremvault.mail.mailboxes import Mailbox
from onpremvault.sharepoint.items import DriveItem, read_item
from onpremvault.sharepoint.onedrive import find_drive
from onpremvault.sharepoint.quickxor import QuickXorHash
from onpremvault.sharepoint.sites import Site
from onpremvault.storage import PLACEHOLDER, Incoming, Item, NotEnoughSpace
from onpremvault.storage.names import safe_name
from onpremvault.text import folder_path, parse_time, to_json, url_id
from onpremvault.writer import FATAL, Writer, describe_unexpected

log = logging.getLogger(__name__)

PAGE = 200
WAITING = 50  # downloads that one library may have in the queue


class LibraryJob:
    """Backs up the libraries of one owner. ``kind`` and ``owner`` begin the names of scopes."""

    def __init__(
        self,
        client: GraphClient,
        writer: Writer,
        kind: str,
        owner: str,
        downloads: ThreadPoolExecutor,
    ) -> None:
        self.client = client
        self.writer = writer
        self.kind = kind
        self.prefix = f"{kind}:{owner}:"
        self.downloads = downloads
        self.errors = 0
        self.locked = False  # by an administrator, or because its owner was blocked or has left
        self.reasons: Counter[str] = Counter()
        self._lock = threading.Lock()

    def back_up_library(self, drive_id: str, base: str) -> str:
        """Back up one library with ``base`` as its path; return its scope."""
        library = _Library(self, drive_id, base)
        try:
            library.back_up()
        except GraphError as error:
            self.failed(library.scope, error)
        except FATAL:
            raise
        except Exception as error:
            self.error(library.scope, describe_unexpected(error))
        return library.scope

    def exists(self, url: str) -> bool:
        """Ask for one object; only a 404 answer means that it does not exist."""
        try:
            self.client.get_json(url)
        except GraphError as error:
            if error.status == 404:
                return False
            raise
        return True

    def failed(self, key: str, error: GraphError) -> None:
        """Record that a library or its owner cannot be read: as locked, or else as an error."""
        if error.status == LOCKED_STATUS:
            log.warning("%s: locked in Microsoft 365; its last state is kept", key)
            self.locked = True
        else:
            self.error(key, error)

    def error(self, key: str, message: object) -> None:
        """Record that something could not be read; what is stored of it stays valid."""
        with self._lock:
            self.errors += 1
            self.reasons[reason(message)] += 1
        self.writer.call(self.writer.run.record_error, key, str(message))


class SiteJob(LibraryJob):
    """Backs up the libraries of one site, one after the other."""

    def __init__(
        self, client: GraphClient, writer: Writer, site: Site, downloads: ThreadPoolExecutor
    ) -> None:
        super().__init__(client, writer, "sp", site.key, downloads)
        self.site = site

    def back_up(self) -> None:
        """Back up all libraries that Graph lists; hidden system libraries are not among them."""
        listed = set()
        for drive in list(self.client.iter_items(f"/sites/{self.site.id}/drives")):
            name = drive.get("name") or "Documents"
            base = folder_path("sharepoint", self.site.folder, name)
            listed.add(self.back_up_library(drive["id"], base))
        self._find_deleted_libraries(listed)

    def _find_deleted_libraries(self, listed: set[str]) -> None:
        run = self.writer.run
        for scope in set(self.writer.call(run.scopes, self.prefix)) - listed:
            try:
                exists = self.exists(f"/drives/{url_id(scope.removeprefix(self.prefix))}")
            except GraphError as error:
                self.failed(scope, error)
                continue
            if exists:
                log.info("%s is no longer listed but still exists; keeping its items", scope)
            else:
                self.writer.call(run.scope_complete, scope)


class OneDriveJob(LibraryJob):
    """Backs up the OneDrive of one user: one library, without Microsoft's hidden ones."""

    def __init__(
        self, client: GraphClient, writer: Writer, user: Mailbox, downloads: ThreadPoolExecutor
    ) -> None:
        super().__init__(client, writer, "od", user.user_id, downloads)
        self.user = user

    def back_up(self) -> None:
        """Raises ``NoDrive``. What is in the archive of an earlier OneDrive is kept as it is."""
        drive_id = find_drive(self.client, self.user)
        self.back_up_library(drive_id, folder_path("onedrive", self.user.address))


@dataclass
class _Tree:
    """The folders of a library by ID: parent and name. ``base`` is the path of the library."""

    base: str
    folders: dict[str, tuple[str | None, str]]

    def is_below(self, folder: str | None, others: set[str]) -> bool:
        """Tell whether a folder is one of the others or inside one."""
        return any(id in others for id in self._way_up(folder))

    def depth(self, folder: str) -> int:
        return sum(1 for _ in self._way_up(folder))

    def path(self, folder: str | None) -> str | None:
        """Return the path of a folder, or None if one of its parents is not known."""
        names = []
        for id in self._way_up(folder):
            if id not in self.folders:
                return None
            parent, name = self.folders[id]
            if parent is not None:
                names.append(safe_name(name))
        return "/".join([self.base, *reversed(names)])

    def missing(self, folder: str | None) -> str | None:
        """Return the first unknown folder on the way to the root."""
        return next((id for id in self._way_up(folder) if id not in self.folders), None)

    def _way_up(self, folder: str | None) -> Iterator[str]:
        seen = set()
        while folder is not None and folder not in seen:
            seen.add(folder)
            yield folder
            folder = self.folders.get(folder, (None, ""))[0]


class _Library:
    def __init__(self, job: LibraryJob, drive_id: str, base: str) -> None:
        self._job = job
        self._run = job.writer.run
        self._drive_id = drive_id
        self._url = f"/drives/{url_id(drive_id)}"
        self.scope = f"{job.prefix}{drive_id}"
        self._tree = _Tree(base, {})
        self._hold = False  # do not advance the delta link
        self._locked = False  # since the round was read

    def back_up(self) -> None:
        """Store what is new and record what is gone.

        The whole round is read first. If that fails, the library stays as it is.
        """
        link, old = self._load()
        entries: dict[str, DriveItem] = {}
        if link and old:
            try:
                entries, new_link = self._read(link)
            except ResyncRequired:
                log.info("%s: the delta link has expired; listing the whole library", self.scope)
                old = None
        if not link or not old:
            old = None
            entries, new_link = self._read(None)

        gone: set[str] = set()
        if old:
            self._tree.folders = dict(old.folders)
        self._tree.folders |= {
            entry.id: (entry.parent, entry.name) for entry in entries.values() if entry.is_container
        }
        if old:
            self._list_new_folders(entries, old)
            gone = self._find_deleted_folders(entries, old)
        removed = self._store(entries, gone)
        self._job.writer.call(self._settle, entries, removed, gone, old)
        if not self._hold:
            self._save(new_link, gone)
        log.info("%s: %d changes read%s", self.scope, len(entries), _held(self._hold))

    # --- reading

    def _read(self, link: str | None) -> tuple[dict[str, DriveItem], str]:
        """Read a delta round. Of an item that appears more than once, the last state counts."""
        round = self._job.client.delta(link or f"{self._url}/root/delta")
        entries: dict[str, DriveItem] = {}
        for data in round:
            entries[data["id"]] = read_item(data)
        return entries, round.delta_link

    def _list_new_folders(self, entries: dict[str, DriveItem], old: _Tree) -> None:
        """List folders that are new here: it is not documented whether the delta query reports
        the files of a folder that was restored from the recycle bin.
        """
        folders = self._tree.folders
        queue = [id for id in entries if entries[id].is_container and id not in old.folders]
        while queue:
            folder = queue.pop()
            try:
                children = [
                    read_item(data)
                    for data in self._job.client.iter_items(
                        f"{self._url}/items/{url_id(folder)}/children"
                    )
                ]
            except GraphError as error:
                is_package = entries[folder].kind != "folder" and error.status != LOCKED_STATUS
                if error.status == 404 or (is_package and 400 <= error.status < 500):
                    log.info("%s: a new folder cannot be listed: %s", self.scope, error)
                    continue
                raise
            for child in children:
                if child.id in entries and entries[child.id].kind != "deleted":
                    continue
                entries[child.id] = child
                if child.is_container:
                    if child.id not in old.folders:
                        queue.append(child.id)
                    folders[child.id] = (child.parent or folder, child.name)

    def _find_deleted_folders(self, entries: dict[str, DriveItem], old: _Tree) -> set[str]:
        """Return the folders that are really gone; everything still below them is gone too."""
        gone: set[str] = set()
        reported = [id for id, entry in entries.items() if entry.kind == "deleted"]
        for folder in sorted(set(reported) & old.folders.keys(), key=self._tree.depth):
            if self._tree.is_below(folder, gone):
                gone.add(folder)
            elif self._job.exists(f"{self._url}/items/{url_id(folder)}"):
                log.info("%s: a folder was deleted and is back; asking again next time", self.scope)
                self._hold = True
            else:
                gone.add(folder)
        return gone

    def _path(self, folder: str | None) -> str | None:
        """Return the path of a folder, asking Graph for parents that are not known."""
        while missing := self._tree.missing(folder):
            try:
                found = read_item(self._job.client.get_json(f"{self._url}/items/{url_id(missing)}"))
            except GraphError as error:
                if error.status == 404:
                    return None
                raise
            self._tree.folders[missing] = (found.parent, found.name)
        return self._tree.path(folder)

    # --- storing

    def _key(self, id: str) -> str:
        return f"{self._job.kind}:{self._drive_id}:{id}"

    def _store(self, entries: dict[str, DriveItem], gone: set[str]) -> set[str]:
        """Store everything that exists; return the keys of what does not."""
        removed: set[str] = set()
        pending: set[Future[None]] = set()
        try:
            for batch in batched(self._existing(entries, gone, removed), PAGE, strict=False):
                for entry, item in self._job.writer.call(self._keep, batch):
                    if item.kind == PLACEHOLDER:
                        self._describe(entry, item)
                        continue
                    pending.add(self._job.downloads.submit(self._download, entry, item))
                    while len(pending) >= WAITING:
                        done, pending = wait(pending, return_when=FIRST_COMPLETED)
                        for future in done:
                            future.result()
        finally:
            wait(pending)
        for future in pending:
            future.result()
        return removed

    def _existing(
        self, entries: dict[str, DriveItem], gone: set[str], removed: set[str]
    ) -> Iterator[tuple[DriveItem, Item]]:
        for entry in entries.values():
            key = self._key(entry.id)
            if entry.kind == "deleted":
                if entry.id in gone or entry.id not in self._tree.folders:
                    removed.add(key)
            elif entry.kind == "folder":
                continue
            elif self._tree.is_below(entry.parent, gone):
                removed.add(key)
            elif (path := self._path(entry.parent)) is None:
                self._hold = True
                self._job.writer.call(self._protect, key)
                log.info("%s: its folder is gone; asking again next time", key)
            else:
                yield entry, self._item(entry, path)

    def _item(self, entry: DriveItem, folder: str) -> Item:
        is_file = entry.kind == "file"
        name = safe_name(entry.name if is_file else f"{entry.name}.{entry.kind}.json")
        meta = {"parent": entry.parent}
        if name != entry.name:
            meta["name"] = entry.name
        return Item(
            key=self._key(entry.id),
            scope=self.scope,
            kind="file" if is_file else PLACEHOLDER,
            path=f"{folder}/{name}",
            modified=entry.modified or parse_time(None),
            source_version=entry.version,
            meta=meta,
        )

    def _keep(self, batch: Iterable[tuple[DriveItem, Item]]) -> list[tuple[DriveItem, Item]]:
        """Keep items whose content is stored already; return the others."""
        missing = []
        for entry, item in batch:
            known = self._run.find(item.key)
            if known and known.source_version == item.source_version:
                # Editing a column changes the time, too, but that is not worth a record.
                item = replace(item, modified=known.modified)
            if not self._run.reuse(item):
                missing.append((entry, item))
        return missing

    def _protect(self, key: str) -> None:
        if self._run.find(key):
            self._run.mark_present(key)

    def _describe(self, entry: DriveItem, item: Item) -> None:
        """Store a note instead of something that has no content to download."""
        if entry.kind == "malware":
            log.warning("%s: Microsoft marks this file as malware; not downloaded", item.key)
        note: dict[str, Any] = {
            "id": entry.id,
            "type": entry.kind,
            "link": entry.link,
            "note": "The content of this item is not part of the backup.",
        }
        if entry.target:
            note["target"] = entry.target
        self._job.writer.call(self._run.put_item, item, BytesIO(to_json(note)))

    def _download(self, entry: DriveItem, item: Item) -> None:
        """Download one file. Its problems are recorded; only fatal ones are raised."""
        if self._locked:
            self._keep_for_later(item.key)
            return
        try:
            try:
                self._fetch(entry, item)
            except GraphError as error:
                if error.status != 404 or self._job.exists(self._item_url(entry)):
                    raise
                log.info("%s: deleted before it could be downloaded", item.key)
        except (GraphError, NotEnoughSpace) as error:
            if isinstance(error, GraphError) and self._is_locked(error):
                self._keep_for_later(item.key)
            else:
                self._fail(item.key, error)
        except FATAL as error:
            self._job.writer.stop(error)  # the other downloads must not go on waiting
            raise
        except Exception as error:
            self._fail(item.key, describe_unexpected(error))

    def _fetch(self, entry: DriveItem, item: Item) -> None:
        """Receive a file next to its place in the archive, check it and add it."""
        client, url = self._job.client, self._item_url(entry)
        incoming = self._run.receive(item, entry.size)
        try:
            target = _Hashed(incoming)
            client.download_file(url, target, resume=entry.hash is not None)
            if not target.is_plausible(entry):
                log.info("%s: not what was announced; downloading again", item.key)
                fresh = read_item(client.get_json(url))  # perhaps edited in the meantime
                if fresh.kind == "file":
                    entry = fresh
                target.restart()
                client.download_file(url, target, resume=entry.hash is not None)
            computed = target.digest()
            meta = item.meta
            if entry.hash != computed:
                meta = {
                    **meta,
                    "hash_verified": False,
                    "hash_graph": entry.hash,
                    "hash_computed": computed,
                }
                if entry.hash:
                    log.warning(
                        "%s: the content does not match the hash that SharePoint reports; stored "
                        "and marked as not verified",
                        item.key,
                    )
                else:
                    log.info("%s: SharePoint reports no hash to compare it with", item.key)
            item = replace(
                item,
                source_version=entry.version,
                modified=entry.modified or item.modified,
                meta=meta,
            )
            self._job.writer.call(self._run.add, item, incoming)
        except BaseException:
            self._run.discard(incoming)
            raise

    def _item_url(self, entry: DriveItem) -> str:
        return f"{self._url}/items/{url_id(entry.id)}"

    def _is_locked(self, error: GraphError) -> bool:
        """Tell whether the library was locked in the meantime, and not only this file."""
        if error.status != LOCKED_STATUS:
            return False
        try:
            self._job.client.get_json(f"{self._url}/root/children", params={"$top": "1"})
        except GraphError as again:
            if again.status == LOCKED_STATUS:
                self._locked = True
                self._job.failed(self.scope, again)
                return True
        return False

    def _keep_for_later(self, key: str) -> None:
        """Leave an item as it is, and read its change again next time."""
        self._hold = True
        self._job.writer.call(self._protect, key)

    def _fail(self, key: str, message: object) -> None:
        self._hold = True
        self._job.error(key, message)

    # --- the end of the round; ``_settle`` runs in the storage thread

    def _settle(
        self, entries: dict[str, DriveItem], removed: set[str], gone: set[str], old: _Tree | None
    ) -> None:
        """Record deletions, and give the items of moved or renamed folders their new path."""
        if old is None:
            self._run.scope_complete(self.scope)
            return
        for key in removed:
            self._run.mark_deleted(key)
        moved = old.base != self._tree.base or any(
            self._tree.folders.get(id) != folder for id, folder in old.folders.items()
        )
        if not gone and not moved:
            return
        handled = {self._key(id) for id in entries}
        for item in self._run.items(self.scope):
            parent = item.meta.get("parent")
            if item.key in handled:
                continue
            if self._tree.is_below(parent, gone):
                self._run.mark_deleted(item.key)
                continue
            folder = self._tree.path(parent)
            path = f"{folder}/{item.path.rpartition('/')[2]}"
            if folder and path != item.path:
                self._run.reuse(replace(item, path=path))

    def _load(self) -> tuple[str | None, _Tree | None]:
        """Return the delta link and the folder tree of the last finished run."""
        archive = self._job.writer.archive

        def load() -> tuple[str | None, str | None]:
            return archive.get_delta_link(self.scope), archive.get_delta_link(self._tree_name)

        link, text = self._job.writer.call(load)
        if not link or not text:
            return None, None
        data = json.loads(text)
        folders = {id: (parent, name) for id, (parent, name) in data["folders"].items()}
        return link, _Tree(data["base"], folders)

    def _save(self, link: str, gone: set[str]) -> None:
        folders = {
            id: folder
            for id, folder in self._tree.folders.items()
            if not self._tree.is_below(id, gone)
        }
        text = json.dumps({"base": self._tree.base, "folders": folders}, ensure_ascii=False)

        def save() -> None:
            self._run.set_delta_link(self.scope, link)
            self._run.set_delta_link(self._tree_name, text)

        self._job.writer.call(save)

    @property
    def _tree_name(self) -> str:
        return f"{self.scope}:folders"


class _Hashed:
    """Passes content on to the archive and computes the hash that SharePoint uses."""

    def __init__(self, incoming: Incoming) -> None:
        self._incoming = incoming
        self._hash = QuickXorHash()

    @property
    def size(self) -> int:
        return self._incoming.size

    def write(self, chunk: bytes) -> None:
        self._incoming.write(chunk)
        self._hash.update(chunk)

    def restart(self) -> None:
        self._incoming.restart()
        self._hash = QuickXorHash()

    def digest(self) -> str:
        return self._hash.digest()

    def is_plausible(self, entry: DriveItem) -> bool:
        """Compare with what was announced: the hash, or at least the size."""
        if entry.hash is None:
            return entry.size == self.size
        return entry.hash == self.digest()


def _held(hold: bool) -> str:
    return "; reading them again next time" if hold else ""
