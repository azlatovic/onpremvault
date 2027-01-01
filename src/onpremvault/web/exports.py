"""The pages about exports: choosing, checking, starting, downloading and confirming."""

import json
import logging
import re
import threading
from collections.abc import AsyncIterator, Mapping
from typing import TYPE_CHECKING, Any

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from onpremvault.admin.client import Declined, Download, Unusable
from onpremvault.admin.pairing import Worker
from onpremvault.export.commands import find_hash
from onpremvault.export.selection import (
    EVERYTHING,
    SOURCES,
    Selection,
    WrongSelection,
    read_selection,
)
from onpremvault.storage.format import RUN_ID
from onpremvault.web.login import Login

if TYPE_CHECKING:
    from onpremvault.web.app import Pages, View

log = logging.getLogger(__name__)

MAX_FORM = 4_000_000  # characters; a mailbox can have thousands of folders
MAX_FIELDS = 20_000
MAX_GRANTS = 1000

OWNERS = {"mail": "Mailboxes", "sharepoint": "SharePoint sites", "onedrive": "OneDrive users"}
ALL = "all"

NOTICES = {
    "started": "The export was started. It continues if you close this page.",
    "cancelled": "The export was cancelled, and its file is removed.",
    "confirmed": "Confirmed: the saved file is intact. Its copy on the server is removed.",
    "unlocked": "You can download the file now.",
}

# Why a worker declines, by the code in its answer.
DECLINED = {
    "exports-off": "Exports are off in this worker.",
    "export-active": "Another export is running, or content is being deleted. Try again later.",
    "no-export": "There is no such export, or its file is not there any more.",
    "space": "There is not enough free space on the disk of the archive for this export.",
    "archive": "The archive or its index cannot be used now. The reason is in the log of the "
    "worker. If the index is missing, run 'opv reindex' there.",
    "unknown-call": "This worker is too old for exports. Upgrade it first.",
}

REASONS = {
    "space": "not enough free space",
    "interrupted": "it was interrupted",
    "turned-off": "exports were turned off",
    "error": "see the log of the worker",
}


class ExportPages:
    """Uses the forms and the workers of the other pages."""

    def __init__(self, pages: "Pages", login: Login) -> None:
        self._pages = pages
        self._login = login
        # Who may download what: session, worker, export. A restart forgets it, like the sessions.
        self._grants: dict[tuple[str, str, str], None] = {}
        self._lock = threading.Lock()

    # --- the list and the form

    def show(self, request: Request) -> Response:
        source = request.query_params.get("source", "mail")
        notice = NOTICES.get(request.query_params.get("notice", ""), "")
        view = self._pages.view(request)
        return self._page(request, view, source=source, notice=notice)

    def _page(
        self,
        request: Request,
        view: "View",
        status: int = 200,
        *,
        source: str = "mail",
        form: Mapping[str, list[str]] | None = None,
        notice: str = "",
        problem: str = "",
    ) -> Response:
        source = source if source in SOURCES else "mail"
        client = self._pages.client(view.worker)
        allowed, exports, owners = None, [], []
        try:
            allowed, exports = client.exports()
            owners = client.owners(source) if allowed else []
        except (Declined, Unusable) as error:
            problem = problem or _explain(error)
        session = request.scope["opv_session"]
        return self._pages.page(
            request,
            "export.html",
            status,
            view=view,
            allowed=allowed,
            exports=[
                {
                    "it": export,
                    "what": describe(export.selection),
                    "reason": REASONS.get(export.reason or "", export.reason),
                    "granted": self._is_granted(session.token, view.worker, export.id),
                    "file_name": file_name(view.worker, export.id),
                }
                for export in exports
            ],
            running=any(export.state == "running" for export in exports),
            # Loading the page again would throw away what somebody is pasting.
            reload=any(export.state == "running" for export in exports)
            and not any(export.state == "ready" for export in exports),
            source=source,
            today=self._pages.today(),
            sources=OWNERS,
            owners=owners,
            form={name: values[0] for name, values in (form or {}).items()},
            chosen=set((form or {}).get("owner", [])),
            notice=notice,
            problem=problem,
        )

    # --- a new export

    async def check(self, request: Request) -> Response:
        form = await self._pages.fields(request, longest=MAX_FORM, most=MAX_FIELDS)
        if form is None:
            return self._pages.refused(request)
        return await run_in_threadpool(self._check, request, form)

    def _check(self, request: Request, form: Mapping[str, list[str]]) -> Response:
        view = self._pages.view(request, form.get("worker", [""])[0])
        try:
            chosen = _selection(form)
            return self._check_page(request, view, chosen)
        except (WrongSelection, Declined, Unusable) as error:
            source = form.get("source", [""])[0]
            return self._page(request, view, 400, source=source, form=form, problem=_explain(error))

    def _check_page(
        self,
        request: Request,
        view: "View",
        chosen: Selection,
        status: int = 200,
        *,
        problem: str = "",
    ) -> Response:
        """Show what would be exported, and ask for the password."""
        client = self._pages.client(view.worker)
        preview = client.preview(chosen)
        single = chosen.owners is not None and len(chosen.owners) == 1
        return self._pages.page(
            request,
            "export_check.html",
            status,
            view=view,
            chosen=chosen,
            what=describe(chosen),
            preview=preview,
            folders=client.folders(chosen) if single else [],
            selection=json.dumps(chosen.to_json()),
            problem=problem,
        )

    async def start(self, request: Request) -> Response:
        form = await self._pages.fields(request, longest=MAX_FORM, most=MAX_FIELDS)
        if form is None:
            return self._pages.refused(request)
        return await run_in_threadpool(self._start, request, form)

    def _start(self, request: Request, form: Mapping[str, list[str]]) -> Response:
        """Start exactly what was counted. After a change of folders, count again first."""
        view = self._pages.view(request, form.get("worker", [""])[0])
        try:
            counted, chosen = _counted(form)
            if "count" in form:
                return self._check_page(request, view, chosen)
            if chosen != counted:
                text = "The folders have changed. Look at the numbers again, and then start."
                return self._check_page(request, view, chosen, 400, problem=text)
            if problem := self._check_password(request, form.get("password", [""])[0]):
                return self._check_page(request, view, chosen, 403, problem=problem)
            address = request.client.host if request.client else ""
            export = self._pages.client(view.worker).start_export(chosen, address)
        except (WrongSelection, Declined, Unusable) as error:
            return self._page(request, view, 409, problem=_explain(error))
        self._grant(request, view.worker, export)
        log.info("status page: export %s started from %s", export, address)
        return self._back(view, "started")

    def _check_password(self, request: Request, password: str) -> str:
        """Return why the password is not accepted, or nothing. Limits are those of the login."""
        address = request.client.host if request.client else ""
        version, problem = self._login.check_password(password, address)
        if version is None:
            log.warning("status page: password for an export from %s refused", address)
        return problem

    # --- one export

    def file(self, request: Request) -> Response:
        """Pass the file through in small pieces. It is never stored here."""
        id = request.path_params["id"]
        view = self._pages.view(request)
        session = request.scope["opv_session"]
        if request.method == "HEAD":
            return Response(status_code=405, headers={"Allow": "GET"})
        if not RUN_ID.fullmatch(id) or not self._is_granted(session.token, view.worker, id):
            text = "Enter the password at this export first; then it can be downloaded."
            return self._page(request, view, 403, problem=text)
        names = ("Range", "If-Range")
        conditions = {name: request.headers[name] for name in names if name in request.headers}
        try:
            download = self._pages.client(view.worker).download(id, conditions)
        except (Declined, Unusable) as error:
            return self._page(request, view, 404, problem=_explain(error))
        return _Passing(download, file_name(view.worker, id))

    async def unlock(self, request: Request) -> Response:
        """Let this session download an export that another one has started."""

        def call(view: "View", id: str, form: Mapping[str, str]) -> str:
            if problem := self._check_password(request, form.get("password", "")):
                raise WrongSelection(problem)
            self._grant(request, view.worker, id)
            return "unlocked"

        return await self._act(request, call)

    async def confirm(self, request: Request) -> Response:
        def call(view: "View", id: str, form: Mapping[str, str]) -> str:
            sha256 = find_hash(form.get("output", ""))
            if sha256 is None:
                raise WrongSelection(
                    "There is not exactly one SHA-256 in the text. Paste the whole output of the "
                    "command."
                )
            if not self._pages.client(view.worker).confirm_export(id, sha256):
                raise WrongSelection(
                    "This is not the SHA-256 of the exported file. The saved file is damaged, not "
                    "complete, or another one. Download it again, and check that the name in the "
                    "command is that of the new file."
                )
            return "confirmed"

        return await self._act(request, call)

    async def cancel(self, request: Request) -> Response:
        def call(view: "View", id: str, form: Mapping[str, str]) -> str:
            self._pages.client(view.worker).cancel_export(id)
            return "cancelled"

        return await self._act(request, call)

    async def _act(self, request: Request, call: Any) -> Response:  # noqa: ANN401
        form = await self._pages.form(request)
        id = request.path_params["id"]
        if form is None or not RUN_ID.fullmatch(id):
            return self._pages.refused(request)

        def act() -> Response:
            view = self._pages.view(request, form.get("worker", ""))
            try:
                notice = call(view, id, form)
            except (WrongSelection, Declined, Unusable) as error:
                return self._page(request, view, 400, problem=_explain(error))
            return self._back(view, notice)

        return await run_in_threadpool(act)

    def _back(self, view: "View", notice: str) -> Response:
        self._pages.forget_age(view.worker)
        return RedirectResponse(self._pages.link(view, "/export", notice=notice), 303)

    # --- who may download

    def _grant(self, request: Request, worker: Worker, export: str) -> None:
        with self._lock:
            self._grants[request.scope["opv_session"].token, worker.archive_id, export] = None
            while len(self._grants) > MAX_GRANTS:
                del self._grants[next(iter(self._grants))]

    def _is_granted(self, token: str, worker: Worker, export: str) -> bool:
        with self._lock:
            return (token, worker.archive_id, export) in self._grants


class _Passing(StreamingResponse):
    """Passes a file on, and closes the connection to the worker in any case."""

    def __init__(self, download: Download, name: str) -> None:
        headers = download.headers | {
            "Accept-Ranges": "bytes",
            "Content-Disposition": f'attachment; filename="{name}"',
        }
        super().__init__(self._pieces(), download.status, headers, "application/zip")
        self._download = download

    async def _pieces(self) -> AsyncIterator[bytes]:
        chunks = self._download.chunks()
        while chunk := await run_in_threadpool(next, chunks, b""):
            yield chunk

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except Unusable as error:
            # The browser sees that the file is not complete, and can go on later.
            log.warning("status page: a download has ended early: %s", error)
            raise
        finally:
            self._download.close()


def file_name(worker: Worker, export: str) -> str:
    """Return a name that is safe in a header and in the PowerShell command on the page."""
    label = re.sub(r"[^A-Za-z0-9.-]+", "-", worker.name).strip("-.")[:60]
    return f"{label or 'export'}_{export}.zip"


def _explain(error: Exception) -> str:
    if isinstance(error, Unusable):
        return f"The worker cannot be used now: {error}."
    if isinstance(error, Declined):
        return DECLINED.get(error.error) or " ".join(error.reasons) or "The worker has declined it."
    return str(error)


def _selection(form: Mapping[str, list[str]]) -> Selection:
    """Turn the form into a selection. Raises ``WrongSelection``."""

    def one(name: str) -> str:
        return form.get(name, [""])[0].strip()

    source, mail = one("source"), one("source") == "mail"
    everything = mail and one("state") == EVERYTHING
    return read_selection(
        {
            "source": source,
            "owners": None if one("owners") == ALL else form.get("owner", []),
            "folders": None,
            "state": EVERYTHING if everything else one("date"),
            "received": [one("first") or None, one("last") or None] if mail else [None, None],
            "pim": mail and bool(one("pim")),
            "format": one("format") if mail else "zip",
        }
    )


def _counted(form: Mapping[str, list[str]]) -> tuple[Selection, Selection]:
    """Return the selection that was counted, and the same with the folders chosen now."""
    try:
        data = json.loads(form.get("selection", [""])[0])
    except (ValueError, RecursionError) as error:
        raise WrongSelection("The form is not complete. Choose again.") from error
    counted = read_selection(data)
    if counted.owners is None or len(counted.owners) != 1:
        return counted, counted
    which = form.get("folders", [ALL])[0]
    folders = None if which == ALL else form.get("folder", [])
    return counted, read_selection(counted.to_json() | {"folders": folders})


def describe(chosen: Selection | None) -> list[str]:
    """Describe a selection in short lines."""
    if chosen is None:
        return []
    kind = OWNERS[chosen.source]
    if chosen.owners is None:
        lines = [f"{kind}: all"]
    else:
        more = f" and {len(chosen.owners) - 5} more" if len(chosen.owners) > 5 else ""
        lines = [f"{kind}: {', '.join(chosen.owners[:5])}{more}"]
    if chosen.folders is not None:
        lines.append(f"Folders: {', '.join(chosen.folders[:5])}")
        if len(chosen.folders) > 5:
            lines[-1] += f" and {len(chosen.folders) - 5} more"
    day = chosen.state
    lines.append(f"As of the end of {day}" if day else "Everything ever archived")
    first, last = chosen.received
    if first or last:
        lines.append(f"Received {f'from {first} ' if first else ''}{f'to {last}' if last else ''}")
    if chosen.pim:
        lines.append("With calendars and contacts")
    if chosen.format == "mbox":
        lines.append("MBOX")
    return [line.strip() for line in lines]
