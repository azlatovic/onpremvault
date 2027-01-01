"""The API of a worker: everything that the admin can see and do; see docs/adr/0002.

There is no call for keys, paths, or deleting anything. Names of folders and the content of archived
items are only in the calls for exports, which a worker refuses unless it allows them; see
docs/adr/0003.
"""

import json
import logging
import shutil
import socket
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from onpremvault import __version__
from onpremvault.causes import SETTINGS
from onpremvault.check import EXIT_CANNOT_CHECK, check_connection
from onpremvault.config import ConfigError, WorkerConfig, load_storage_config, state_folder
from onpremvault.export.selection import SOURCES, Selection, WrongSelection, read_selection
from onpremvault.graph.auth import AuthError, load_certificate
from onpremvault.graph.client import GraphClient
from onpremvault.graph.connection import connect
from onpremvault.history import Cursor, History, Recorder
from onpremvault.managed import (
    Conflict,
    Locked,
    Refused,
    Unavailable,
    change_settings,
    changed_at,
    current_settings,
    effective_env,
    is_locked,
    is_waiting,
    revision_of,
    try_sign_in,
)
from onpremvault.sharepoint.onedrive import measure
from onpremvault.storage import ArchiveError, NotEnoughSpace
from onpremvault.storage.errors import describe_error
from onpremvault.storage.guard import check_identity, check_mount
from onpremvault.web.access import to_address
from onpremvault.worker import launcher as launch
from onpremvault.worker.exports import Busy, Exports, Gone, NotAllowed
from onpremvault.worker.handover import send_file
from onpremvault.worker.identity import is_token
from onpremvault.worker.launcher import Launcher
from onpremvault.worker.sizes import Measurement

log = logging.getLogger(__name__)

API_VERSION = 1
MAX_BODY = 2_000_000  # a long list of mailboxes
WRONG_TOKENS, IN_SECONDS, BLOCKED_SECONDS = 10, 900.0, 60.0
CHECK_SECONDS = 60.0
MAX_REPORTED = 100

LOCKED_REASON = (
    "The settings are locked in this worker (OPV_WORKER_SETTINGS_LOCKED). They can be changed only "
    "there, with 'opv settings'."
)


def _answer(status: int, content: Mapping[str, Any]) -> JSONResponse:
    return JSONResponse(content, status, {"Cache-Control": "no-store"})


class Protection:
    """Answer only the admin's address, and only with the right token."""

    def __init__(
        self,
        app: ASGIApp,
        secrets_dir: Path,
        admin: str | None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._app = app
        self._secrets = secrets_dir
        self._admin = to_address(admin) if admin else None
        self._clock = clock
        self._wrong: deque[float] = deque(maxlen=WRONG_TOKENS)
        self._blocked_until = 0.0
        self._reported: set[str] = set()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        await (self._refuse(scope) or self._app)(scope, receive, send)

    def _refuse(self, scope: Scope) -> ASGIApp | None:
        client = (scope.get("client") or ("",))[0]
        if not self._is_admin(client):
            if client not in self._reported and len(self._reported) < MAX_REPORTED:
                self._reported.add(client)
                log.warning("refused %s, which is not the admin", client)
            return _answer(403, {"error": "address"})
        now = self._clock()
        if now < self._blocked_until:
            return _answer(429, {"error": "too-many-wrong-tokens"})
        kind, _, token = Headers(scope=scope).get("authorization", "").partition(" ")
        if kind.lower() == "bearer" and is_token(self._secrets, token):
            return None
        self._wrong.append(now)
        log.warning("refused a request from %s with a wrong token", client)
        if len(self._wrong) == WRONG_TOKENS and now - self._wrong[0] <= IN_SECONDS:
            self._blocked_until = now + BLOCKED_SECONDS
            self._wrong.clear()
        return _answer(401, {"error": "token"})

    def _is_admin(self, client: str) -> bool:
        address = to_address(client)
        if address is None:
            return False
        return address == self._admin if self._admin else address.is_loopback


def create_api(
    env: Mapping[str, str],
    config: WorkerConfig,
    secrets_dir: Path,
    *,
    launcher: Launcher | None = None,
    sign_in: Callable[[Mapping[str, str]], None] = try_sign_in,
    connect: Callable[[Mapping[str, str]], GraphClient] = connect,
    clock: Callable[[], float] = time.monotonic,
    exports: Exports | None = None,
) -> ASGIApp:
    """Build the application. ``env`` is what a started backup gets."""
    state = state_folder(env)
    history = History(state)
    calls = _Calls(
        *(env, history, launcher or Launcher(env, state, history), sign_in, connect, clock),
        exports or Exports(env, state),
    )
    app = Starlette(
        routes=[
            Route("/v1/info", calls.info),
            Route("/v1/status", calls.status),
            Route("/v1/history", calls.history),
            Route("/v1/settings", calls.settings, methods=["GET"]),
            Route("/v1/settings", calls.change_settings, methods=["PUT"]),
            Route("/v1/check", calls.check, methods=["POST"]),
            Route("/v1/backup/start", calls.start, methods=["POST"]),
            Route("/v1/backup/stop", calls.stop, methods=["POST"]),
            Route("/v1/certificate", calls.certificate),
            Route("/v1/onedrive/sizes", calls.sizes, methods=["GET", "POST"]),
            Route("/v1/folders", calls.folders),
            Route("/v1/exports", calls.exports, methods=["GET"]),
            Route("/v1/exports", calls.start_export, methods=["POST"]),
            Route("/v1/exports/preview", calls.preview_export, methods=["POST"]),
            Route("/v1/exports/{id}/cancel", calls.cancel_export, methods=["POST"]),
            Route("/v1/exports/{id}/confirm", calls.confirm_export, methods=["POST"]),
            Route("/v1/exports/{id}/file", calls.export_file),
        ],
        exception_handlers={
            HTTPException: calls.http_error,
            sqlite3.Error: calls.unreadable_history,
            ConfigError: calls.wrong_settings,
            **dict.fromkeys(_EXPORT_ERRORS, calls.export_error),
        },
    )
    return Protection(app, secrets_dir, config.admin, clock)


# What the calls for exports raise, besides errors of the settings.
_EXPORT_ERRORS = (NotAllowed, Busy, Gone, WrongSelection, NotEnoughSpace, ArchiveError, OSError)


class _Calls:
    def __init__(
        self,
        env: Mapping[str, str],
        history: History,
        launcher: Launcher,
        sign_in: Callable[[Mapping[str, str]], None],
        connect: Callable[[Mapping[str, str]], GraphClient],
        clock: Callable[[], float],
        exports: Exports,
    ) -> None:
        self._env = env
        self._exports = exports
        self._history = history
        self._launcher = launcher
        self._sign_in = sign_in
        self._clock = clock
        self._checking = threading.Lock()
        self._checked: float | None = None
        self._sizes = Measurement(lambda: measure(connect(effective_env(env))))

    def _reply(self, status: int = 200, **content: Any) -> JSONResponse:  # noqa: ANN401
        """Answer; every answer says whose it is."""
        who = {
            "archive_id": self._env["OPV_ARCHIVE_ID"].strip(),
            "tenant_id": self._env["OPV_TENANT_ID"].strip(),
        }
        return _answer(status, who | content)

    def _error(self, status: int, error: str, *reasons: str) -> JSONResponse:
        return self._reply(status, error=error, reasons=list(reasons))

    # --- what the admin sees

    def info(self, request: Request) -> JSONResponse:
        return self._reply(api=API_VERSION, version=__version__, host=socket.gethostname())

    def status(self, request: Request) -> JSONResponse:
        try:
            backup = self._backup()
        except sqlite3.Error:  # the call for the history reports it
            backup = {"active": self._launcher.other_writer(), "running": None}
        changed = changed_at(self._env)
        return self._reply(
            backup=backup,
            disk=self._disk(),
            certificate_expires=self._certificate_expires(),
            settings_locked=is_locked(self._env),
            waiting=is_waiting(self._env),
            exports=self._exports.allowed(),
            settings_changed=changed.isoformat() if changed else None,
        )

    def _backup(self) -> dict[str, Any]:
        running = self._history.running()
        backup: dict[str, Any] = {
            "active": running is not None or self._launcher.is_active(),
            "running": None,
        }
        if running:
            backup["running"] = {
                "id": running.id,
                "started": running.started.isoformat(),
                "trigger": running.trigger,
                "stoppable": self._launcher.may_stop(running),
                "parts": [
                    {
                        "name": part.name,
                        "state": part.state,
                        "stored": part.stored,
                        "stored_size": part.stored_size,
                        "errors": part.errors,
                    }
                    for part in self._history.parts(running.id)
                ],
            }
        return backup

    def _disk(self) -> dict[str, int] | None:
        """Return the free space and its limits, or None if the right disk is not there."""
        try:
            config = load_storage_config(self._env)
            # Without its disk, the folder would show the free space of another one.
            check_identity(config.data_dir, config.guard)
            check_mount(config.data_dir, config.guard)
            free = shutil.disk_usage(config.data_dir).free
        except (ConfigError, ArchiveError, OSError):
            return None
        return {"free": free, "warn": config.guard.free_warn, "min": config.guard.free_min}

    def _certificate_expires(self) -> str | None:
        path = self._env.get("OPV_CERT_FILE", "").strip()
        try:
            return load_certificate(Path(path)).expires.isoformat() if path else None
        except AuthError:
            return None

    def history(self, request: Request) -> JSONResponse:
        numbers = [_number(request, name) for name in ("change", "sample", "sign_in")]
        if None in numbers:
            return self._error(400, "request", "change, sample and sign_in must be numbers.")
        return self._reply(**self._history.portion(Cursor(*(n or 0 for n in numbers))))

    def settings(self, request: Request) -> JSONResponse:
        found = current_settings(self._env)
        return self._reply(settings=found, revision=revision_of(found), locked=is_locked(self._env))

    def certificate(self, request: Request) -> JSONResponse:
        """Return the public certificate, read and written again: never what else is in the file."""
        path = self._env.get("OPV_CERT_FILE", "").strip()
        try:
            found = load_certificate(Path(path))
        except AuthError:
            return self._error(503, "certificate", "The certificate cannot be read.")
        return self._reply(
            certificate=public_pem(found.pem),
            thumbprint=found.thumbprint,
            expires=found.expires.isoformat(),
        )

    def sizes(self, request: Request) -> JSONResponse:
        """Return how large the OneDrives are; POST measures them. Nothing else is changed."""
        if request.method == "POST":
            if is_waiting(self._env):
                return self._error(409, "waiting", "There is no client ID yet.")
            self._sizes.start()
        return self._reply(**self._sizes.state())

    # --- what the admin does

    async def change_settings(self, request: Request) -> JSONResponse:
        if is_locked(self._env):
            return self._error(409, "locked", LOCKED_REASON)
        data = await _body(request)
        revision = data.get("revision") if data else None
        changes = data.get("settings") if data else None
        if not isinstance(revision, str) or not isinstance(changes, dict) or len(data or {}) != 2:
            return self._error(400, "request", "Send 'revision' and 'settings' and nothing else.")
        client = request.client.host if request.client else ""
        return await run_in_threadpool(self._change_settings, changes, revision, client)

    def _change_settings(
        self, changes: Mapping[str, object], revision: str, client: str
    ) -> JSONResponse:
        try:
            after = change_settings(
                self._env,
                changes,
                by=client,
                revision=revision,
                respect_lock=True,
                sign_in=self._sign_in,
            )
        except Locked:
            return self._error(409, "locked", LOCKED_REASON)
        except Refused as error:
            return self._error(422, "refused", *error.reasons)
        except Conflict as error:
            return self._error(409, "conflict", str(error))
        except Unavailable as error:
            log.warning("a change of the settings was not possible: %s", error.__cause__)
            return self._error(503, "unavailable", str(error))
        log.info("settings changed by %s", client)
        return self._reply(settings=after, revision=revision_of(after), locked=is_locked(self._env))

    def check(self, request: Request) -> JSONResponse:
        if not self._checking.acquire(blocking=False):
            return self._error(429, "too-often", "A check is running already.")
        try:
            now = self._clock()
            if self._checked is not None and now - self._checked < CHECK_SECONDS:
                return self._error(429, "too-often", "Only one check a minute.")
            self._checked = now
            before = self._history.sign_in()
            recorder = Recorder.from_env(self._env)
            try:
                code = check_connection(self._env, recorder)
            finally:
                recorder.close()
            after = self._history.sign_in()
        finally:
            self._checking.release()
        cause = after.cause if after else None
        if code == EXIT_CANNOT_CHECK and after == before:
            cause = SETTINGS  # it did not even get to the sign-in
        return self._reply(ok=cause is None, cause=cause)

    def start(self, request: Request) -> JSONResponse:
        result = self._launcher.start()
        if result == launch.STARTED:
            log.info("backup started by the admin")
            return self._reply(result=result)
        return self._error(503 if result == launch.NOT_STARTED else 409, result)

    def stop(self, request: Request) -> JSONResponse:
        result = self._launcher.stop()
        if result == launch.STOPPING:
            log.info("backup stopped by the admin")
            return self._reply(result=result)
        return self._error(409, result)

    # --- exports

    def folders(self, request: Request) -> JSONResponse:
        """Return the mailboxes, sites or users in the archive, or the folders of one."""
        query = request.query_params
        source, owner = query.get("source", ""), query.get("owner")
        if source not in SOURCES:
            raise WrongSelection("The source is not known.")
        if owner is None:
            return self._reply(owners=self._exports.owners(source))
        text = {"owners": [owner], "folders": None, "received": [None, None], "format": "zip"}
        chosen = read_selection(
            text | {"source": source, "state": query.get("state"), "pim": False}
        )
        return self._reply(folders=self._exports.folders(chosen))

    def exports(self, request: Request) -> JSONResponse:
        return self._reply(allowed=self._exports.allowed(), exports=self._exports.recent())

    async def preview_export(self, request: Request) -> JSONResponse:
        data = await _body(request) or {}
        chosen = read_selection(data.get("selection"))
        return self._reply(**await run_in_threadpool(self._exports.preview, chosen))

    async def start_export(self, request: Request) -> JSONResponse:
        data = await _body(request) or {}
        chosen: Selection = read_selection(data.get("selection"))
        client = to_address(str(data.get("client", "")))
        if client is None:
            return self._error(400, "request", "'client' must be the address of the browser.")
        admin = request.client.host if request.client else ""
        id = await run_in_threadpool(self._exports.start, chosen, admin, str(client))
        return self._reply(id=id)

    def cancel_export(self, request: Request) -> JSONResponse:
        self._exports.cancel(request.path_params["id"])
        return self._reply(result="cancelled")

    async def confirm_export(self, request: Request) -> JSONResponse:
        sha256 = (await _body(request) or {}).get("sha256")
        if not isinstance(sha256, str) or len(sha256) != 64:
            return self._error(400, "request", "Send 'sha256' with 64 characters.")
        id = request.path_params["id"]
        return self._reply(confirmed=await run_in_threadpool(self._exports.confirm, id, sha256))

    def export_file(self, request: Request) -> Response:
        id = request.path_params["id"]
        file = self._exports.open_file(id)
        who = {
            "X-Opv-Archive": self._env["OPV_ARCHIVE_ID"].strip(),
            "X-Opv-Tenant": self._env["OPV_TENANT_ID"].strip(),
        }
        return send_file(
            request, file, id, who, lambda start, end: self._exports.handed_over(id, start, end)
        )

    # --- problems

    async def export_error(self, request: Request, error: Exception) -> Response:
        if isinstance(error, NotAllowed):
            return self._error(409, "exports-off")
        if isinstance(error, Busy):
            return self._error(409, "export-active")
        if isinstance(error, Gone):
            return self._error(404, "no-export")
        if isinstance(error, WrongSelection):
            return self._error(422, "refused", str(error))
        if isinstance(error, NotEnoughSpace):
            return self._error(409, "space")
        log.error("an export is not possible: %s", describe_error(error))
        return self._error(503, "archive", "The archive or its index cannot be used now.")

    async def http_error(self, request: Request, error: Exception) -> JSONResponse:
        assert isinstance(error, HTTPException)
        return self._error(error.status_code, "unknown-call")

    async def unreadable_history(self, request: Request, error: Exception) -> JSONResponse:
        log.error("the history cannot be read: %s", error)
        return self._error(503, "history", "The history of backups cannot be read.")

    async def wrong_settings(self, request: Request, error: Exception) -> JSONResponse:
        log.error("%s", error)
        return self._error(503, "settings", "The settings of the worker cannot be read.")


def public_pem(text: str) -> str:
    """Return only the first certificate of a PEM text."""
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding

    certificate = x509.load_pem_x509_certificate(text.encode())
    return certificate.public_bytes(Encoding.PEM).decode()


async def _body(request: Request) -> dict[str, Any] | None:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return None
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _number(request: Request, name: str) -> int | None:
    value = request.query_params.get(name, "0")
    return int(value) if value.isascii() and value.isdigit() and len(value) < 19 else None
