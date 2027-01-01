"""The pages and the rules that protect them."""

import logging
import secrets
import sqlite3
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode

from jinja2 import Environment, PackageLoader, StrictUndefined
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from onpremvault import __version__
from onpremvault.admin.answers import Status
from onpremvault.admin.client import Declined, Unusable, WorkerClient
from onpremvault.admin.copy import Contact
from onpremvault.admin.fleet import Fleet
from onpremvault.admin.pairing import Worker
from onpremvault.causes import CONNECTION, cause_text
from onpremvault.entra.links import Links
from onpremvault.history import Attempt, History
from onpremvault.notify.command import sender_name
from onpremvault.notify.settings import MailStore, SmtpSettings, parse_settings
from onpremvault.notify.smtp import MailError, send
from onpremvault.notify.state import load_state
from onpremvault.web.access import LOCAL, Access, host_name
from onpremvault.web.charts import bar_chart, level_chart, number_text, size_text, slots
from onpremvault.web.exports import ExportPages
from onpremvault.web.login import Login, Password, Session
from onpremvault.web.microsoft import MicrosoftPages
from onpremvault.worker import launcher as launch

log = logging.getLogger(__name__)

PAGE = 50
RANGES = (7, 30, 365)
MAX_FORM = 10_000
MAX_PASSWORD = 500
NOTIFY_LATE = timedelta(hours=1)
CERTIFICATE_WARNING = timedelta(days=30)

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; "
    "img-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; "
    "frame-ancestors 'none'",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    # Not no-referrer: browsers would then send "Origin: null" with our own forms.
    "Referrer-Policy": "same-origin",
}

UNUSABLE = "unusable"
# How long a page waits for workers that do not answer; meanwhile it shows what is known.
WAIT_SECONDS = 4.0
OTHERS_AGE = 30.0  # seconds; for the workers that a page is not about

NOTICES = {
    launch.STARTED: "The backup was started.",
    launch.ACTIVE: "Nothing was started: a backup or another opv command is running already.",
    launch.NOT_STARTED: "The backup could not be started. The reason is on the worker, in the "
    "newest file in the folder 'logs' beside its history.",
    launch.STOPPING: "The backup was asked to stop. This can take a minute. Its run stays "
    "unfinished, and the next backup continues from there.",
    launch.NOT_RUNNING: "No backup is running.",
    launch.WAITING: "Nothing was started: first enter the client ID under Settings > "
    "Microsoft 365.",
    "saved": "Saved. Send a test mail to see whether it works.",
    "off": "Mails are turned off, and the password is deleted.",
    launch.PROTECTED: "Nothing was stopped: this backup was not started here, or a scheduled one "
    "relies on it. It can be stopped only inside the worker.",
    UNUSABLE: "Nothing was done: the worker cannot be used now.",
    launch.NOT_ALLOWED: "The backup belongs to another user and cannot be stopped from here.",
}


# Browsers then use only HTTPS for this name. Not for localhost: it would also apply to every other
# program there, such as a status page behind a forwarded port.
HSTS = {"Strict-Transport-Security": "max-age=31536000"}
MAX_REPORTED = 100


class Protection:
    """Refuse foreign addresses and host names, and add the security headers."""

    def __init__(self, app: ASGIApp, access: Access) -> None:
        self._app = app
        self._access = access
        self._reported: set[str] = set()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return

        host = Headers(scope=scope).get("host", "")
        client, server = (scope.get("client") or ("",))[0], (scope.get("server") or ("",))[0]
        headers = HEADERS
        if scope["scheme"] == "https" and host_name(host) not in LOCAL:
            headers = HEADERS | HSTS

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(headers)
            await send(message)

        app = self._app
        if not self._access.is_allowed(client):
            self._report(client)
            app = PlainTextResponse("This page is not available from your address.\n", 403)
        elif not self._access.is_known_host(host, server or ""):
            text = "This name is not known here. If it is right, add it to OPV_WEB_HOSTS.\n"
            app = PlainTextResponse(text, 400)
        await app(scope, receive, send_with_headers)

    def _report(self, client: str) -> None:
        """Log every refused address once, so that nobody can fill the log."""
        if client not in self._reported and len(self._reported) < MAX_REPORTED:
            self._reported.add(client)
            log.warning("status page: refused %s, which is not in OPV_WEB_ALLOW", client)


class Gate:
    """Let nobody in without a session, except to the login page and its style sheet.

    A link for the script has its own secret and is checked by its page.
    """

    OPEN = ("/login", "/static/style.css")
    LINKS = "/script/"

    def __init__(self, app: ASGIApp, login: Login) -> None:
        self._app = app
        self._login = login

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope)
        secret = request.cookies.get(_cookie_name(request), "")
        session = self._login.session(secret) if secret else None
        scope["opv_session"] = session
        app = self._app
        path = scope["path"]
        if session is None and path not in self.OPEN and not path.startswith(self.LINKS):
            if path == "/progress":
                app = PlainTextResponse("Log in first.\n", 401)  # for our script
            else:
                app = RedirectResponse("/login", 303)
        await app(scope, receive, send)


def _cookie_name(request: Request) -> str:
    """Cookies do not know ports, so two forwarded servers would overwrite each other's."""
    return f"opv-session-{request.headers['host'].rpartition(':')[2].strip(']') or 'x'}"


def _cookie_options(request: Request) -> dict[str, Any]:
    # A browser would not keep a "secure" cookie of a page without HTTPS.
    return {"httponly": True, "samesite": "strict", "secure": request.url.scheme == "https"}


def _origin(request: Request) -> str:
    return f"{request.url.scheme}://{request.headers['host']}"


def client_of(request: Request) -> str:
    return request.client.host if request.client else ""


def create_app(
    fleet: Fleet,
    state: Path,
    max_age: timedelta,
    *,
    config_dir: Path,
    secrets_dir: Path,
    access: Access | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ASGIApp:
    """Build the application. Everything about backups comes from the workers in ``fleet``.

    Without ``access``, only this computer can open the page.
    """
    login = Login(Password(secrets_dir), clock)
    pages = Pages(fleet, state, max_age, clock, login, MailStore(config_dir, secrets_dir))
    microsoft = MicrosoftPages(pages, Links(state, clock))
    exports = ExportPages(pages, login)
    app = Starlette(
        routes=[
            Route("/", pages.overview),
            Route("/history", pages.history),
            Route("/runs/{id:int}", pages.run),
            Route("/system", pages.system),
            Route("/progress", pages.progress),
            Route("/settings", pages.settings),
            Route("/settings", pages.save_settings, methods=["POST"]),
            Route("/settings/test", pages.send_test, methods=["POST"]),
            Route("/settings/off", pages.turn_mails_off, methods=["POST"]),
            Route("/microsoft", microsoft.show),
            Route("/microsoft", microsoft.save, methods=["POST"]),
            Route("/microsoft/check", microsoft.check, methods=["POST"]),
            Route("/microsoft/sizes", microsoft.measure, methods=["POST"]),
            Route("/microsoft/script", microsoft.download, methods=["POST"]),
            Route("/script/{token}", microsoft.linked),
            Route("/script/{token}", microsoft.use_link, methods=["POST"]),
            Route("/tenants/new", microsoft.new_tenant),
            Route("/tenants/new", microsoft.make_command, methods=["POST"]),
            Route("/tenants/remove", microsoft.remove_tenant),
            Route("/export", exports.show),
            Route("/export/check", exports.check, methods=["POST"]),
            Route("/export/start", exports.start, methods=["POST"]),
            Route("/export/{id}/file", exports.file),
            Route("/export/{id}/unlock", exports.unlock, methods=["POST"]),
            Route("/export/{id}/confirm", exports.confirm, methods=["POST"]),
            Route("/export/{id}/cancel", exports.cancel, methods=["POST"]),
            Route("/login", pages.login),
            Route("/login", pages.log_in, methods=["POST"]),
            Route("/logout", pages.log_out, methods=["POST"]),
            Route("/start", pages.start, methods=["POST"]),
            Route("/stop", pages.stop, methods=["POST"]),
            Mount("/static", StaticFiles(packages=[("onpremvault.web", "static")])),
        ],
        exception_handlers={
            sqlite3.Error: pages.unreadable,
            NoWorker: pages.no_worker,
        },
    )
    return Protection(Gate(app, login), access or Access())


class NoWorker(Exception):
    """There is no worker to show, or their files are damaged. The text says what to do."""


@dataclass(frozen=True)
class View:
    """The worker that a page is about, and what is known about it."""

    worker: Worker
    workers: list[Worker]
    history: History
    contact: Contact
    status: Status | None  # None if it cannot be used now


class Pages:
    def __init__(
        self,
        fleet: Fleet,
        state: Path,
        max_age: timedelta,
        clock: Callable[[], datetime],
        login: Login,
        mail: MailStore,
    ) -> None:
        self._fleet = fleet
        self._state = state
        self._max_age = max_age
        self._clock = clock
        self._login = login
        self._mail = mail
        self._sending = threading.Lock()
        self._templates = Environment(
            loader=PackageLoader("onpremvault.web"),
            autoescape=True,
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self._templates.filters |= {
            "time": _time_text,
            "duration": _duration_text,
            "size": size_text,
            "number": number_text,
            "cause": cause_text,
        }

    # --- the worker of a page

    def view(self, request: Request, archive_id: str = "") -> View:
        """Bring the copies up to date, as far as the workers answer, and choose one worker."""
        workers = self.workers()
        worker = _choose(workers, archive_id or request.query_params.get("worker", ""))
        self._fleet.refresh([w for w in workers if w != worker], wait=0.0, older_than=OTHERS_AGE)
        self._fleet.refresh([worker], wait=WAIT_SECONDS)
        fleet = self._fleet
        return View(
            *(worker, workers, fleet.history(worker), fleet.contact(worker), fleet.status(worker))
        )

    def client(self, worker: Worker) -> WorkerClient:
        return self._fleet.client(worker)

    def forget_age(self, worker: Worker) -> None:
        self._fleet.forget_age(worker)

    @staticmethod
    def link(view: View, path: str, **parameters: str) -> str:
        """Name the worker in the address, if there are several."""
        if len(view.workers) > 1:
            parameters["worker"] = view.worker.archive_id
        return f"{path}?{urlencode(parameters)}" if parameters else path

    def today(self) -> str:
        return self._clock().astimezone().date().isoformat()

    def history_of(self, worker: Worker) -> History:
        return self._fleet.history(worker)

    def workers(self) -> list[Worker]:
        try:
            workers = self._fleet.workers()
        except (OSError, ValueError) as error:
            raise NoWorker(f"The list of workers cannot be read: {error}") from error
        if not workers:
            raise NoWorker(
                "No worker is connected yet. On the server, run: opv worker-token | opv pair"
            )
        return workers

    async def no_worker(self, request: Request, error: Exception) -> Response:
        return self.page(request, "message.html", 503, title="No worker", text=str(error))

    def _others(self, view: View) -> list[dict[str, Any]]:
        """Describe all workers in one line each, if there are several."""
        found = []
        for worker in view.workers if len(view.workers) > 1 else []:
            contact, status = self._fleet.contact(worker), self._fleet.status(worker)
            history = self._fleet.history(worker)
            success, first = history.last_success(), history.is_first_backup()
            if status and status.waiting and success is None:
                level, text = "warning", "Waiting for its client ID"
            elif first:
                level, text = "warning", "First backup, running"
            elif self._is_overdue(worker, history, success):
                level, text = "critical", "Overdue"
            else:
                level, text = ("good", "OK") if success else ("warning", "No complete backup yet")
            if contact.problem:
                level, text = "critical", f"Not usable: {contact.problem}"
            elif status and status.running and not first:
                text += ", running"
            found.append({"worker": worker, "level": level, "text": text, "success": success})
        return found

    def _is_overdue(self, worker: Worker, history: History, success: datetime | None) -> bool:
        if success is None:
            if history.is_first_backup():
                return False
            status = self._fleet.contact(worker).status
            assert worker.added
            success = history.expected_since(
                worker.added, status.settings_changed if status else None
            )
        return self._clock() - success > self._max_age

    # --- pages

    def overview(self, request: Request) -> Response:
        view = self.view(request)
        history = view.history
        now = self._clock()
        attempts = history.attempts(limit=1)
        success = history.last_success()
        failed = []
        for attempt in history.attempts(limit=20, since=now - timedelta(days=7)):
            if attempt.outcome in ("ok", "problem"):
                break
            if attempt.outcome not in ("running", "busy"):
                failed.append(attempt)
        waiting = view.status is not None and view.status.waiting
        overdue = self._is_overdue(view.worker, history, success)
        return self.page(
            request,
            "overview.html",
            view=view,
            others=self._others(view),
            statuses=history.statuses(now, self._max_age),
            last=attempts[0] if attempts else None,
            failed=failed,
            last_success=success,
            sign_in=history.sign_in(),
            connection_causes=CONNECTION,
            waiting=waiting,
            overdue=overdue and not (waiting and success is None),
            first_backup=history.is_first_backup(),
            max_age_hours=self._max_age // timedelta(hours=1),
            notice=NOTICES.get(request.query_params.get("notice", "")),
            **_activity(view.status),
        )

    def history(self, request: Request) -> Response:
        view = self.view(request)
        history = view.history
        days = _number(request, "days", 30)
        days = days if days in RANGES else 30
        now = self._clock().astimezone()
        count = history.count()
        last_page = max(1, -(-count // PAGE))
        page = min(_number(request, "page", 1), last_page)
        runs = [
            attempt
            for attempt in reversed(history.attempts(since=now - timedelta(days=days)))
            if attempt.outcome in ("ok", "problem")
        ]

        since = now - timedelta(days=days)
        charts = [
            (title, level_chart(title, history.series(name, since), days, now, in_bytes=b))
            for title, name, b in (("Items", "items", False), ("Bytes", "size", True))
        ]
        for name in ("added", "changed", "deleted", "errors"):
            title = name.capitalize()
            values = [(run.started, getattr(run, name)) for run in runs]
            charts.append((title, bar_chart(title, slots(values, days, now, add=True))))
        return self.page(
            request,
            "history.html",
            view=view,
            charts=charts,
            days=days,
            ranges=RANGES,
            period="hour" if days <= 7 else "day",
            attempts=history.attempts(limit=PAGE, offset=(page - 1) * PAGE),
            page=page,
            last_page=last_page,
        )

    def run(self, request: Request) -> Response:
        view = self.view(request)
        attempt = view.history.attempt(request.path_params["id"])
        if attempt is None:
            return self.page(
                request, "message.html", 404, title="Not found", text="There is no such run."
            )
        return self.page(
            request,
            "run.html",
            view=view,
            attempt=attempt,
            groups=_groups(view.history, attempt),
            messages=view.history.messages(attempt.id),
        )

    def system(self, request: Request) -> Response:
        view = self.view(request)
        history = view.history
        now = self._clock().astimezone()
        days = _number(request, "days", 30)
        days = days if days in RANGES else 30
        since = now - timedelta(days=days)
        charts = [
            (title, level_chart(title, values, days, now, in_bytes=True))
            for title, values in (
                ("Free space", history.series("free", since)),
                ("Archive size", history.series("archive_size", since)),
            )
        ]
        sample = history.system()
        expires = sample.values.get("certificate_expires")
        return self.page(
            request,
            "system.html",
            view=view,
            sign_in=history.sign_in(),
            values=sample.values,
            times=sample.times,
            certificate_days=(expires - now).days if expires else None,
            certificate_ok=expires is None or expires - now > CERTIFICATE_WARNING,
            charts=charts,
            days=days,
            ranges=RANGES,
            mails=self._mails(now),
        )

    def _mails(self, now: datetime) -> tuple[str, str]:
        """Describe whether mails about problems work: a level and a text."""
        try:
            if self._mail.load() is None:
                return "warning", "Off"
        except (OSError, ValueError) as error:
            return "critical", str(error)
        state = load_state(self._state)
        checked = state.time("checked")
        if checked is None or now - checked > NOTIFY_LATE:
            return "critical", "Nothing looks for problems: 'opv notify' has not run for an hour"
        if state.error:
            return "critical", f"Not sent: {state.error}"
        return "good", f"On, {len(state.sent)} open problem{'' if len(state.sent) == 1 else 's'}"

    def progress(self, request: Request) -> Response:
        """Return only the part of the overview that changes during a backup."""
        view = self.view(request)
        activity = _activity(view.status)
        response = self.page(request, "progress.html", view=view, **activity)
        response.headers["X-Active"] = "1" if activity["active"] else "0"
        return response

    async def unreadable(self, request: Request, error: Exception) -> Response:
        return self.page(
            request,
            "message.html",
            500,
            title="The history cannot be read",
            text=f"{error}. Backups do not need it and continue to work. It is copied from the "
            "worker again with the next visit.",
        )

    # --- buttons

    async def start(self, request: Request) -> Response:
        return await self._press(request, WorkerClient.start, launch.STARTED)

    async def stop(self, request: Request) -> Response:
        return await self._press(request, WorkerClient.stop, launch.STOPPING)

    async def _press(
        self, request: Request, action: Callable[[WorkerClient], None], good: str
    ) -> Response:
        form = await self.form(request)
        if form is None:
            return self.refused(request)

        def call() -> tuple[str, str]:
            workers = self.workers()
            worker = _choose(workers, form.get("worker", ""))
            try:
                action(self._fleet.client(worker))
                notice = good
            except Declined as error:
                notice = error.error if error.error in NOTICES else UNUSABLE
            except Unusable as error:
                log.warning("status page: worker %s: %s", worker.name, error)
                notice = UNUSABLE
            self._fleet.forget_age(worker)
            return notice, f"&worker={worker.archive_id}" if len(workers) > 1 else ""

        notice, which = await run_in_threadpool(call)
        return RedirectResponse(f"/?notice={notice}{which}", 303)

    def refused(self, request: Request) -> Response:
        return self.page(
            request,
            "message.html",
            403,
            title="Not accepted",
            text="This request did not come from this page, or you have logged in again since you "
            "opened it. Go back to the overview and try again.",
        )

    async def form(
        self, request: Request, *, with_token: bool = True, longest: int = MAX_FORM
    ) -> dict[str, str] | None:
        """Return what a form of ours sent, or None if it was not one of ours."""
        found = await self.fields(request, with_token=with_token, longest=longest)
        return None if found is None else {name: values[0] for name, values in found.items()}

    async def fields(
        self,
        request: Request,
        *,
        with_token: bool = True,
        longest: int = MAX_FORM,
        most: int = 50,
    ) -> dict[str, list[str]] | None:
        """Like ``form``, for fields that can be there several times."""
        if request.headers.get("origin") != _origin(request):
            return None
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > longest:
                return None
        try:
            found = parse_qs(body.decode("ascii"), keep_blank_values=True, max_num_fields=most)
        except ValueError:
            return None
        if with_token:
            session: Session | None = request.scope["opv_session"]
            token = found.get("token", [""])[0].encode()
            if session is None or not secrets.compare_digest(token, session.token.encode()):
                return None
        return found

    # --- settings

    def settings(self, request: Request) -> Response:
        try:
            saved = self._mail.load()
        except (OSError, ValueError) as error:
            return self._settings_page(request, {"names": "yes"}, problems=[str(error)])
        form = _form_of(saved) if saved else {"names": "yes"}
        return self._settings_page(
            request, form, notice=NOTICES.get(request.query_params.get("notice", ""), "")
        )

    def _settings_page(
        self,
        request: Request,
        form: Mapping[str, str],
        status: int = 200,
        *,
        problems: list[str] | None = None,
        notice: str = "",
    ) -> Response:
        """Show the form. Of the password it only says whether there is one."""
        try:
            saved = self._mail.load()
            has_password = saved is not None and self._mail.password(saved) is not None
        except (OSError, ValueError):
            saved, has_password = None, False
        names = ("host", "port", "tls", "user", "sender", "recipients", "label", "names")
        return self.page(
            request,
            "settings.html",
            status,
            form={name: form.get(name, "587" if name == "port" else "") for name in names},
            saved=saved is not None,
            has_password=has_password,
            problems=problems or [],
            notice=notice,
            max_age_hours=self._max_age // timedelta(hours=1),
        )

    async def save_settings(self, request: Request) -> Response:
        form = await self.form(request)
        if form is None:
            return self.refused(request)
        problems = await run_in_threadpool(self._save, form)
        if problems:
            return self._settings_page(request, form, 400, problems=problems)
        return RedirectResponse("/settings?notice=saved", 303)

    def _save(self, form: Mapping[str, str]) -> list[str]:
        settings, problems = parse_settings(form)
        password = form.get("password", "")
        if len(password) > MAX_PASSWORD or not password.isprintable():
            problems.append("Password: too long, or with a character that cannot be typed.")
        if settings is None or problems:
            return problems
        try:
            if settings.user and not password and self._mail.password(settings) is None:
                return [
                    "Password: enter it. A stored password is only used for the same server, "
                    "port, encryption and user."
                ]
            self._mail.save(settings, password if settings.user else "")
        except (OSError, ValueError) as error:
            return [f"The files cannot be written: {error}"]
        log.info("status page: mail settings saved")
        return []

    async def send_test(self, request: Request) -> Response:
        if await self.form(request) is None:
            return self.refused(request)
        saved, problem, warning = await run_in_threadpool(self._send_test)
        form = _form_of(saved) if saved else {"names": "yes"}
        if problem:
            text = f"The test mail was not sent: {problem}."
        else:
            text = "The mail server accepted the test mail. Check that it arrives."
            text += f" But {warning}." if warning else ""
        return self._settings_page(request, form, notice=text)

    def _send_test(self) -> tuple[SmtpSettings | None, str, str]:
        """Return the settings, the problem and a warning."""
        saved, warning = None, ""
        try:
            saved = self._mail.load()
            if saved is None:
                return None, "there are no settings", ""
            if not self._sending.acquire(blocking=False):
                return saved, "another one is being sent", ""
            try:
                name = sender_name(saved)
                text = "This is a test. Mails about problems with backups will arrive here.\n"
                password = self._mail.password(saved)
                warning = send(saved, password, f"[OnPremVault] {name}: test mail", text)
            finally:
                self._sending.release()
        except (OSError, ValueError, MailError) as error:
            log.warning("status page: the test mail was not sent: %s", error)
            return saved, str(error), ""
        return saved, "", warning

    async def turn_mails_off(self, request: Request) -> Response:
        if await self.form(request) is None:
            return self.refused(request)
        await run_in_threadpool(self._mail.remove)
        return RedirectResponse("/settings?notice=off", 303)

    # --- login

    def login(self, request: Request) -> Response:
        if request.scope["opv_session"]:
            return RedirectResponse("/", 303)
        return self._login_page(request)

    def _login_page(self, request: Request, status: int = 200, problem: str = "") -> Response:
        ready = self._login.password.version() is not None
        return self.page(request, "login.html", status, ready=ready, problem=problem)

    async def log_in(self, request: Request) -> Response:
        # There is no session yet, so no token; the Origin header shows that the form is ours.
        form = await self.form(request, with_token=False)
        if form is None:
            return self.refused(request)
        secret, problem = await run_in_threadpool(
            self._login.try_password, form.get("password", ""), client_of(request)
        )
        if secret is None:
            log.warning("status page: login from %s refused: %s", client_of(request), problem)
            return self._login_page(request, 403, problem)
        log.info("status page: login from %s", client_of(request))
        response = RedirectResponse("/", 303)
        response.set_cookie(_cookie_name(request), secret, **_cookie_options(request))
        return response

    async def log_out(self, request: Request) -> Response:
        if await self.form(request) is None:
            return self.refused(request)
        name = _cookie_name(request)
        self._login.end(request.cookies.get(name, ""))
        response = RedirectResponse("/login", 303)
        response.delete_cookie(name, **_cookie_options(request))
        return response

    # --- helpers

    def page(
        self,
        request: Request,
        template: str,
        status: int = 200,
        view: View | None = None,
        **values: Any,  # noqa: ANN401
    ) -> Response:
        # Attempts have numbers of their own in every worker, so links must say which one.
        which = {"worker": view.worker.archive_id} if view and len(view.workers) > 1 else {}
        if view is None and (chosen := request.query_params.get("worker", "")):
            which = {"worker": chosen}  # pages about no worker keep the choice in their links

        def link(path: str, **parameters: object) -> str:
            query = urlencode(parameters | which)
            return f"{path}?{query}" if query else path

        session: Session | None = request.scope["opv_session"]
        text = self._templates.get_template(template).render(
            token=session.token if session else "",
            logged_in=session is not None,
            version=__version__,
            zone=f"{self._clock().astimezone():%Z}",
            link=link,
            view=view,
            worker_id=which.get("worker", ""),
            **values,
        )
        return HTMLResponse(text, status)


def _choose(workers: list[Worker], archive_id: str) -> Worker:
    return next((worker for worker in workers if worker.archive_id == archive_id), workers[0])


def _activity(status: Status | None) -> dict[str, Any]:
    running = status.running if status else None
    return {
        "running": running,
        "active": status is not None and status.active,
        "parts": running.parts if running else [],
    }


def _groups(history: History, attempt: Attempt) -> list[tuple[str, list[Any]]]:
    parts = history.parts(attempt.id)
    groups = [
        ("Mailboxes", [part for part in parts if part.kind == "mailbox"]),
        ("Sites", [part for part in parts if part.kind == "site"]),
        ("OneDrive", [part for part in parts if part.kind == "onedrive"]),
    ]
    return [group for group in groups if group[1]]


def _form_of(settings: SmtpSettings) -> dict[str, str]:
    return {
        "host": settings.host,
        "port": str(settings.port),
        "tls": settings.tls,
        "user": settings.user,
        "sender": settings.sender,
        "recipients": "\n".join(settings.recipients),
        "label": settings.label,
        "names": "yes" if settings.names else "",
    }


def _number(request: Request, name: str, default: int) -> int:
    value = request.query_params.get(name, "")
    return max(1, int(value)) if value.isascii() and value.isdigit() and len(value) < 9 else default


def _time_text(when: datetime | None) -> str:
    return f"{when.astimezone():%Y-%m-%d %H:%M}" if when else "–"


def _duration_text(length: timedelta | None) -> str:
    if length is None:
        return "–"
    minutes, seconds = divmod(int(length.total_seconds()), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min" if hours else f"{minutes} min {seconds:02d} s"
