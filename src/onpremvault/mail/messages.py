"""Mail: one ``.eml`` per message, found with one delta query per folder."""

import logging
from collections.abc import Iterator
from itertools import batched
from tempfile import SpooledTemporaryFile
from typing import Any

from onpremvault.graph.client import DeltaRound, GraphError, ResyncRequired
from onpremvault.mail.job import HEADERS, IMMUTABLE, Listing, MailboxJob, folder_tree
from onpremvault.mail.text import clean, file_name, folder_path, parse_time, url_id
from onpremvault.storage import Item

log = logging.getLogger(__name__)

FIELDS = "changeKey,subject,receivedDateTime,sentDateTime,createdDateTime,from,internetMessageId"
FOLDER_FIELDS = "id,displayName,parentFolderId,childFolderCount"
PAGE = 100
IN_MEMORY = 8 << 20  # larger messages wait in an unnamed temporary file


def back_up_mail(job: MailboxJob) -> None:
    """Back up all visible folders, including Deleted Items and Junk."""
    folders = [
        (folder["id"], folder_path("mail", job.mailbox.address, *names))
        for folder, names in folder_tree(
            job,
            "/mailFolders",
            "/mailFolders/{}/childFolders",
            {"$select": FOLDER_FIELDS, "$top": str(PAGE)},
        )
    ]
    listings = []
    succeeded = True
    for folder_id, path in folders:
        scope = f"mail:{job.mailbox.user_id}:{folder_id}"
        try:
            listings.append(_Folder(job, folder_id, scope, path).back_up())
        except GraphError as error:
            job.error(scope, error)
            succeeded = False
    job.finish(
        "mail",
        listings,
        {folder_id for folder_id, _ in folders},
        succeeded=succeeded,
        path_of=lambda folder_id: f"/mailFolders/{url_id(folder_id)}",
    )


class _Folder:
    def __init__(self, job: MailboxJob, folder_id: str, scope: str, path: str) -> None:
        self._job = job
        self._scope = scope
        self._path = path
        self._url = f"{job.mailbox.url}/mailFolders/{url_id(folder_id)}/messages/delta"
        self._hold = False  # do not advance the delta link

    def back_up(self) -> Listing:
        """Store what is new in the folder. Deletions are applied later, by the job."""
        job = self._job
        link = job.writer.call(job.writer.archive.get_delta_link, self._scope)
        if link:
            try:
                return self._read(link)
            except ResyncRequired:
                log.info("%s: the delta link has expired; listing the whole folder", self._scope)
        return self._read(None)

    def _read(self, link: str | None) -> Listing:
        headers = {"Prefer": f"{IMMUTABLE}, odata.maxpagesize={PAGE}"}
        params = None if link else {"$select": FIELDS}
        round = self._job.client.delta(link or self._url, params=params, headers=headers)
        listing = Listing(self._scope, complete=link is None, delta_name=self._scope)
        present: set[str] = set()
        self._hold = False
        for entries in batched(self._entries(round, listing, present), PAGE, strict=False):
            self._store(list(entries))
        if not listing.complete:
            self._job.update_folder(self._scope, self._path, except_keys=listing.removed)
        if not self._hold:
            listing.delta_link = round.delta_link
        return listing

    def _entries(
        self, round: DeltaRound, listing: Listing, present: set[str]
    ) -> Iterator[dict[str, Any]]:
        """Yield existing messages and collect the removed ones."""
        for entry in round:
            key = self._key(entry)
            if "@removed" not in entry:
                present.add(key)
                listing.removed.discard(key)
                yield entry
            else:
                listing.removed.add(key)
                # Stored a moment ago, so this run cannot delete it any more: ask again next time.
                self._hold = self._hold or key in present

    def _key(self, entry: dict[str, Any]) -> str:
        return f"mail:{self._job.mailbox.user_id}:{entry['id']}"

    def _store(self, entries: list[dict[str, Any]]) -> None:
        items = {}
        for entry in entries:
            if not entry.get("changeKey"):  # only the read state changed
                if self._mark_present(self._key(entry)):
                    continue
                message = self._look_up(entry["id"])
                if message is None:
                    continue
                entry = message
            item = self._item(entry)
            items[item.key] = (item, entry["id"])
        missing = self._job.reuse([item for item, _ in items.values()])
        # Waiting for the whole page keeps the number of requests and open files small.
        list(
            self._job.downloads.map(lambda item: self._download(item, items[item.key][1]), missing)
        )

    def _mark_present(self, key: str) -> bool:
        try:
            self._job.writer.call(self._job.writer.run.mark_present, key)
        except KeyError:
            return False
        return True

    def _look_up(self, message_id: str) -> dict[str, Any] | None:
        """Return a message, or None if it no longer exists."""
        try:
            return self._job.get(f"/messages/{url_id(message_id)}", {"$select": FIELDS})
        except GraphError as error:
            if error.status != 404:
                self._fail(f"mail:{self._job.mailbox.user_id}:{message_id}", error)
            return None

    def _item(self, entry: dict[str, Any]) -> Item:
        key = self._key(entry)
        when = parse_time(
            entry.get("receivedDateTime")
            or entry.get("sentDateTime")
            or entry.get("createdDateTime")
        )
        sender = (entry.get("from") or {}).get("emailAddress") or {}
        return Item(
            key=key,
            scope=self._scope,
            kind="mail",
            path=f"{self._path}/{file_name(when, entry.get('subject'), key, '.eml')}",
            modified=when,
            source_version=entry["changeKey"],
            meta={
                "subject": clean(entry.get("subject")),
                "from": clean(sender.get("address")),
                "message_id": clean(entry.get("internetMessageId")),
            },
        )

    def _download(self, item: Item, message_id: str) -> None:
        url = f"{self._job.mailbox.url}/messages/{url_id(message_id)}/$value"
        with SpooledTemporaryFile(IN_MEMORY) as content:
            try:
                self._job.client.download(url, content, headers=HEADERS)
            except GraphError as error:
                if error.status != 404 or self._look_up(message_id) is not None:
                    self._fail(item.key, error)
                return
            content.seek(0)
            self._job.put(item, content)

    def _fail(self, key: str, error: GraphError) -> None:
        self._hold = True
        self._job.error(key, error)
