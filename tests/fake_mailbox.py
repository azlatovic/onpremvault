"""A small Exchange behind the fake Graph server: it keeps state and answers delta queries."""

import re
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

from fake_graph import FakeGraph, Received, Reply, graph_error

PAGE = 3
Json = dict[str, Any]


@dataclass
class FakeMessage:
    id: str
    folder: str
    subject: Any
    received: str | None
    mime: bytes
    version: int = 1

    def to_json(self) -> Json:
        return {
            "id": self.id,
            "changeKey": f"{self.id}-v{self.version}",
            "subject": self.subject,
            "receivedDateTime": self.received,
            "createdDateTime": "2026-01-01T00:00:00Z",
            "from": {"emailAddress": {"name": "Sender", "address": "sender@example.com"}},
            "internetMessageId": f"<{self.id}@example.com>",
        }


@dataclass
class FakeMailbox:
    """One user. Every change to messages is logged, so that delta tokens work."""

    id: str
    address: str
    user_type: str = "Member"
    aliases: tuple[str, ...] = ()
    upn: str = ""
    has_mailbox: bool = True
    archive_id: str | None = None
    folders: dict[str, Json] = field(default_factory=dict)
    messages: dict[str, FakeMessage] = field(default_factory=dict)
    calendars: dict[str, Json] = field(default_factory=dict)
    events: dict[str, dict[str, Json]] = field(default_factory=dict)
    series: dict[str, Json] = field(default_factory=dict)  # exceptions and cancellations
    attachments: dict[str, list[Json]] = field(default_factory=dict)
    contact_folders: dict[str, Json] = field(default_factory=dict)
    contacts: dict[str, dict[str, Json]] = field(default_factory=dict)  # "" is the default folder
    changes: list[tuple[str, str, bool]] = field(default_factory=list)  # folder, message, present
    oldest_token: int = 0

    def add_folder(self, id: str, name: str, parent: str | None = None, **extra: Any) -> str:  # noqa: ANN401
        self.folders[id] = {"id": id, "displayName": name, "parentFolderId": parent, **extra}
        return id

    def add(
        self,
        id: str,
        folder: str,
        subject: Any = "Hello",  # noqa: ANN401
        mime: bytes | None = None,
        received: str | None = "2026-01-02T03:04:05Z",
    ) -> None:
        content = b"Subject: x\r\n\r\n" + id.encode() if mime is None else mime
        self.messages[id] = FakeMessage(id, folder, subject, received, content)
        self.changes.append((folder, id, True))

    def edit(self, id: str, **values: Any) -> None:  # noqa: ANN401
        message = self.messages[id]
        for name, value in values.items():
            setattr(message, name, value)
        message.version += 1
        self.changes.append((message.folder, id, True))

    def move(self, id: str, folder: str) -> None:
        message = self.messages[id]
        self.changes += [(message.folder, id, False), (folder, id, True)]
        message.folder = folder

    def delete(self, id: str) -> None:
        self.changes.append((self.messages.pop(id).folder, id, False))

    def delete_folder(self, id: str) -> None:
        del self.folders[id]
        for message in [m for m in self.messages.values() if m.folder == id]:
            del self.messages[message.id]


class FakeTenant:
    """Users and mailboxes. ``failures`` maps a pattern for paths to a permanent error."""

    def __init__(self) -> None:
        self.mailboxes: dict[str, FakeMailbox] = {}
        self.failures: dict[str, Reply] = {}
        self.delay = 0.0
        self.most_at_once: Counter[str] = Counter()
        self._active: Counter[str] = Counter()
        self._lock = threading.Lock()
        self.server = FakeGraph(self._answer)

    def add_mailbox(self, id: str, address: str, **options: Any) -> FakeMailbox:  # noqa: ANN401
        mailbox = FakeMailbox(id, address, **options)
        self.mailboxes[id] = mailbox
        return mailbox

    def requests(self, pattern: str = "") -> list[str]:
        """Return the paths requested so far that match a pattern."""
        paths = [unquote(request.path) for request in self.server.received]
        return [path for path in paths if re.search(pattern, path)]

    def forget_requests(self) -> None:
        self.server.received.clear()

    # --- answers

    def _answer(self, request: Received) -> Reply:
        path = unquote(request.path)
        for pattern, reply in self.failures.items():
            if re.search(pattern, path):
                return reply
        parts = path.strip("/").split("/")
        if parts[0] == "beta":
            return self._exchange_settings(parts[2])
        if parts == ["users"]:
            return self._users(request)
        mailbox = next(
            (
                box
                for box in self.mailboxes.values()
                if parts[1] in (box.id, box.upn or box.address)
            ),
            None,
        )
        if mailbox is None:
            return graph_error(404, "Request_ResourceNotFound")
        if len(parts) == 2:
            return Reply(json=self._user(mailbox))
        if not mailbox.has_mailbox:
            return graph_error(404, "MailboxNotEnabledForRESTAPI")
        with self._counted(mailbox.id):
            return self._mailbox(mailbox, parts[2:], request)

    @contextmanager
    def _counted(self, mailbox: str) -> Iterator[None]:
        with self._lock:
            self._active[mailbox] += 1
            self.most_at_once[mailbox] = max(self.most_at_once[mailbox], self._active[mailbox])
        try:
            time.sleep(self.delay)
            yield
        finally:
            with self._lock:
                self._active[mailbox] -= 1

    def _user(self, mailbox: FakeMailbox) -> Json:
        return {
            "id": mailbox.id,
            "mail": mailbox.address,
            "userPrincipalName": mailbox.upn or mailbox.address,
            "userType": mailbox.user_type,
            "proxyAddresses": [f"SMTP:{mailbox.address}", *(f"smtp:{a}" for a in mailbox.aliases)],
        }

    def _users(self, request: Received) -> Reply:
        users = list(self.mailboxes.values())
        if condition := request.query.get("$filter"):
            match = re.search("mail eq '(.*?)'", condition[0])
            assert match
            users = [box for box in users if match[1] in (box.address, *box.aliases)]
        return self._page([self._user(mailbox) for mailbox in users], request)

    def _exchange_settings(self, user: str) -> Reply:
        archive = self.mailboxes[user].archive_id
        extra = {"inPlaceArchiveMailboxId": archive} if archive else {}
        return Reply(json={"primaryMailboxId": f"MBX:{user}", **extra})

    def _mailbox(self, box: FakeMailbox, parts: list[str], request: Received) -> Reply:
        if request.headers.get("prefer", "").find('IdType="ImmutableId"') < 0:
            return graph_error(400, "testNeedsImmutableIds")
        match parts:
            case ["mailFolders"]:
                return self._page(self._children(box, None), request)
            case ["mailFolders", folder, "childFolders"]:
                return self._page(self._children(box, folder), request)
            case ["mailFolders", folder] if folder in box.folders:
                return Reply(json=box.folders[folder])
            case ["mailFolders", folder, "messages", "delta"] if folder in box.folders:
                return self._delta(box, folder, request)
            case ["messages", id] if id in box.messages:
                return Reply(json=box.messages[id].to_json())
            case ["messages", id, "$value"] if id in box.messages:
                return Reply(body=box.messages[id].mime)
            case ["calendars"]:
                return self._page(list(box.calendars.values()), request)
            case ["calendars", calendar] if calendar in box.calendars:
                return Reply(json=box.calendars[calendar])
            case ["calendars", calendar, "events"] if calendar in box.calendars:
                return self._page(list(box.events.get(calendar, {}).values()), request)
            case ["events", id, "attachments"]:
                return self._page(box.attachments.get(id, []), request)
            case ["events", id]:
                return Reply(json={"id": id, **box.series.get(id, {})})
            case ["contacts"]:
                return self._page(list(box.contacts.get("", {}).values()), request)
            case ["contactFolders"]:
                top = [f for f in box.contact_folders.values() if not f.get("parent")]
                return self._page(top, request)
            case ["contactFolders", folder, "childFolders"]:
                below = [f for f in box.contact_folders.values() if f.get("parent") == folder]
                return self._page(below, request)
            case ["contactFolders", folder, "contacts"] if folder in box.contact_folders:
                return self._page(list(box.contacts.get(folder, {}).values()), request)
            case ["contactFolders", folder] if folder in box.contact_folders:
                return Reply(json=box.contact_folders[folder])
        return graph_error(404, "ErrorItemNotFound")

    def _children(self, box: FakeMailbox, parent: str | None) -> list[Json]:
        def count(id: str) -> int:
            return sum(folder["parentFolderId"] == id for folder in box.folders.values())

        return [
            {**folder, "childFolderCount": count(folder["id"])}
            for folder in box.folders.values()
            if folder["parentFolderId"] == parent
        ]

    def _delta(self, box: FakeMailbox, folder: str, request: Received) -> Reply:
        """Changes since a token: only the last state of each message, like Graph."""
        now = int(request.query.get("until", [str(len(box.changes))])[0])
        items: list[Json]
        if token := request.query.get("$deltatoken"):
            if int(token[0]) < box.oldest_token:
                return graph_error(410, "syncStateNotFound")
            latest: dict[str, bool] = {}
            for where, id, present in box.changes[int(token[0]) : now]:
                if where == folder:
                    latest.pop(id, None)
                    latest[id] = present
            items = [
                box.messages[id].to_json()
                if present and id in box.messages
                else {"id": id, "@removed": {"reason": "deleted"}}
                for id, present in latest.items()
            ]
        else:
            items = [m.to_json() for m in list(box.messages.values()) if m.folder == folder]
        url = f"{self.server.url}{request.path}"
        since = f"&$deltatoken={token[0]}" if token else ""
        return self._page(
            items, request, f"until={now}{since}", {"@odata.deltaLink": f"{url}?$deltatoken={now}"}
        )

    def _page(
        self, items: list[Json], request: Received, query: str = "", end: Json | None = None
    ) -> Reply:
        start = int(request.query.get("$skiptoken", ["0"])[0])
        page: Json = {"value": items[start : start + PAGE]}
        if start + PAGE < len(items):
            link = f"{self.server.url}{request.path}?$skiptoken={start + PAGE}&{query}"
            page["@odata.nextLink"] = link.rstrip("&")
        else:
            page.update(end or {})
        return Reply(json=page)
