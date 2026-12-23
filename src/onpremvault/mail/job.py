"""What mail, calendars and contacts have in common: one mailbox in one run."""

import json
import logging
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field, replace
from io import BytesIO
from typing import Any, BinaryIO

from onpremvault.graph.client import ClientStopped, GraphClient, GraphError
from onpremvault.mail.mailboxes import Mailbox
from onpremvault.mail.text import clean, url_id
from onpremvault.storage import Archive, ArchiveError, Item

log = logging.getLogger(__name__)

IMMUTABLE = 'IdType="ImmutableId"'
HEADERS = {"Prefer": IMMUTABLE}
DOWNLOADS = 4  # Exchange allows an app four requests at a time per mailbox

_NO_MAILBOX = {"mailboxnotenabledforrestapi", "mailboxnotsupportedforrestapi"}


class Stopped(Exception):
    """The backup is being abandoned because of a problem elsewhere."""


class Writer:
    """Makes all storage calls of all mailboxes in one thread.

    The first call that fails because of the archive or its disk ends the whole backup.
    """

    def __init__(self, archive: Archive, on_stop: Callable[[], None] = lambda: None) -> None:
        self.archive = archive
        self.failure: BaseException | None = None  # the first one; later ones only follow it
        self._thread = ThreadPoolExecutor(1, "storage")
        self._stopped = False
        self._on_stop = on_stop
        self.run = self.call(archive.begin_run)

    def call[**P, T](self, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """Run a function in the storage thread and wait for its result."""
        if self._stopped:
            raise Stopped

        def run() -> T:
            try:
                return function(*args, **kwargs)
            except (ArchiveError, OSError, sqlite3.Error) as error:
                self.stop(error)
                raise

        return self._thread.submit(run).result()

    def stop(self, reason: BaseException) -> None:
        """Make every further call and request fail, so that all mailboxes end soon."""
        if self.failure is None and not isinstance(reason, (Stopped, ClientStopped)):
            self.failure = reason
        self._stopped = True
        self._on_stop()

    def close(self) -> None:
        self._thread.shutdown()


@dataclass
class Listing:
    """What reading one scope (a folder or calendar) told about its items."""

    scope: str
    complete: bool = False  # every item of the scope was listed, not only changes
    removed: set[str] = field(default_factory=set)
    delta_name: str = ""
    delta_link: str | None = None


class NoMailbox(Exception):
    """This user has no Exchange Online mailbox."""


class MailboxJob:
    """Shared tools for backing up one mailbox. Used by one thread, plus its downloads."""

    def __init__(
        self, client: GraphClient, writer: Writer, mailbox: Mailbox, downloads: ThreadPoolExecutor
    ) -> None:
        self.client = client
        self.writer = writer
        self.mailbox = mailbox
        self.downloads = downloads
        self.errors = 0

    # --- reading

    def collection(
        self, path: str, params: Mapping[str, str] | None = None
    ) -> Iterator[dict[str, Any]]:
        """Yield the objects of a collection below the mailbox."""
        try:
            yield from self.client.iter_items(
                self.mailbox.url + path, params=params, headers=HEADERS
            )
        except GraphError as error:
            if error.code.lower() in _NO_MAILBOX:
                raise NoMailbox(self.mailbox.address) from error
            raise

    def get(self, path: str, params: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Return one object below the mailbox."""
        return self.client.get_json(self.mailbox.url + path, params=params, headers=HEADERS)

    def exists(self, path: str) -> bool:
        """Ask for one object; only a 404 answer means that it does not exist."""
        try:
            self.get(path, {"$select": "id"})
        except GraphError as error:
            if error.status == 404:
                return False
            raise
        return True

    # --- storing

    def reuse(self, items: list[Item]) -> list[Item]:
        """Keep items whose content is stored already; return the others."""

        def reuse() -> list[Item]:
            return [item for item in items if not self.writer.run.reuse(item)]

        return self.writer.call(reuse) if items else []

    def put(self, item: Item, content: BinaryIO) -> None:
        self.writer.call(self.writer.run.put_item, item, content)

    def put_json(self, item: Item, value: Any) -> None:  # noqa: ANN401
        self.put(item, BytesIO(to_json(value)))

    def error(self, key: str, message: object) -> None:
        """Record that something could not be read; what is stored of it stays valid."""
        self.errors += 1
        self.writer.call(self.writer.run.record_error, key, str(message))

    def keep(self, key: str) -> None:
        """Protect an item from deletion in this run, if it exists."""
        with suppress(KeyError):
            self.writer.call(self.writer.run.mark_present, key)

    # --- deletions

    def finish(
        self,
        kind: str,
        listings: list[Listing],
        listed: set[str],
        *,
        succeeded: bool,
        path_of: Callable[[str], str],
        derived: str | None = None,
    ) -> None:
        """Apply the deletions of one kind of data, and remember where the next run continues.

        ``listed`` are the IDs of all folders that exist. If anything failed, nothing is
        deleted: an item may have moved to the folder that could not be read.
        """
        run = self.writer.run
        prefix = f"{kind}:{self.mailbox.user_id}:"
        known = set(self.writer.call(run.scopes, prefix))
        gone = []
        for scope in sorted(known - {prefix + id for id in listed}):
            id = scope.removeprefix(prefix)
            try:
                if self.exists(path_of(id)):
                    log.info("%s is no longer listed but still exists; keeping its items", scope)
                else:
                    gone.append(scope)
            except GraphError as error:
                self.error(scope, error)
                succeeded = False

        def apply() -> None:
            for listing in listings:
                harmless = not listing.removed and (
                    not listing.complete or listing.scope not in known
                )
                if succeeded:
                    for key in listing.removed:
                        run.mark_deleted(key)
                    if listing.complete:
                        complete(listing.scope)
                elif not harmless:
                    continue  # read the same changes again in the next run
                if listing.delta_link:
                    run.set_delta_link(listing.delta_name, listing.delta_link)
            if succeeded:
                for scope in gone:
                    complete(scope)

        def complete(scope: str) -> None:
            run.scope_complete(scope)
            if derived:
                run.scope_complete(derived + scope.removeprefix(kind))

        self.writer.call(apply)

    def update_folder(self, scope: str, folder: str, except_keys: set[str]) -> None:
        """Give the items of a scope the current folder; Graph does not report renames."""
        run = self.writer.run

        def update() -> None:
            for item in run.items(scope):
                name = item.path.rpartition("/")[2]
                if item.path != f"{folder}/{name}" and item.key not in except_keys:
                    run.reuse(replace(item, path=f"{folder}/{name}"))

        self.writer.call(update)


def folder_tree(
    job: MailboxJob, root: str, child: str, params: Mapping[str, str]
) -> Iterator[tuple[dict[str, Any], tuple[str, ...]]]:
    """Yield all folders with the names on the way to them."""

    def walk(path: str, names: tuple[str, ...]) -> Iterator[tuple[dict[str, Any], tuple[str, ...]]]:
        for folder in job.collection(path, params):
            if folder.get("@odata.type", "").lower().endswith("mailsearchfolder"):
                continue  # shows messages of other folders again
            here = (*names, clean(folder.get("displayName")))
            yield folder, here
            if folder.get("childFolderCount", 1):
                yield from walk(child.format(url_id(folder["id"])), here)

    return walk(root, ())


def to_json(value: Any) -> bytes:  # noqa: ANN401
    """Write JSON that is the same for the same data."""
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    # Halves of characters are written as \udXXX, which is how JSON spells them.
    return text.encode(errors="backslashreplace") + b"\n"


def without_annotations(value: Any) -> Any:  # noqa: ANN401
    """Drop what describes the answer and not the object, such as ``@odata.etag``."""
    if isinstance(value, dict):
        return {
            name: without_annotations(item)
            for name, item in value.items()
            if "@odata." not in name or name == "@odata.type"
        }
    if isinstance(value, list):
        return [without_annotations(item) for item in value]
    return value
