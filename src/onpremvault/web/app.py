"""The pages and the rules that protect them."""

import re
import secrets
import sqlite3
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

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
from onpremvault.history import Attempt, History
from onpremvault.web import launcher as launch
from onpremvault.web.charts import bar_chart, line_chart, number_text, size_text, slots
from onpremvault.web.launcher import Launcher

PAGE = 50
RANGES = (7, 30, 365)
MAX_FORM = 10_000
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

NOTICES = {
    launch.STARTED: "The backup was started.",
    launch.ACTIVE: "Nothing was started: a backup or another opv command is running already.",
    launch.NOT_STARTED: "The backup could not be started. The reason is in the newest file in the "
    "log folder, which the System page shows.",
    launch.STOPPING: "The backup was asked to stop. This can take a minute. Its run stays "
    "unfinished, and the next backup continues from there.",
    launch.NOT_RUNNING: "No backup is running.",
    launch.NOT_ALLOWED: "The backup belongs to another user and cannot be stopped from here.",
}


class Protection:
    """Refuse foreign host names (DNS rebinding), and add the security headers."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(HEADERS)
            await send(message)

        app = self._app
        if not _LOCAL.fullmatch(Headers(scope=scope).get("host", "")):
            app = PlainTextResponse("This page is only available as localhost.\n", 400)
        await app(scope, receive, send_with_headers)


# Only names of this computer, with any port because of port forwarding.
_LOCAL = re.compile(r"(localhost|127\.0\.0\.1|\[::1\])(:[0-9]{1,5})?")


def create_app(
    env: Mapping[str, str],
    state: Path,
    max_age: timedelta,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    launcher: Launcher | None = None,
) -> ASGIApp:
    """Build the application. ``env`` is what a started backup gets."""
    history = History(state)
    launcher = launcher or Launcher(env, state, history)
    pages = _Pages(history, launcher, state, max_age, clock)
    app = Starlette(
        routes=[
            Route("/", pages.overview),
            Route("/history", pages.history),
            Route("/runs/{id:int}", pages.run),
            Route("/system", pages.system),
            Route("/progress", pages.progress),
            Route("/start", pages.start, methods=["POST"]),
            Route("/stop", pages.stop, methods=["POST"]),
            Mount("/static", StaticFiles(packages=[("onpremvault.web", "static")])),
        ],
        exception_handlers={sqlite3.Error: pages.unreadable},
    )
    return Protection(app)


class _Pages:
    def __init__(
        self,
        history: History,
        launcher: Launcher,
        state: Path,
        max_age: timedelta,
        clock: Callable[[], datetime],
    ) -> None:
        self._history = history
        self._launcher = launcher
        self._state = state
        self._max_age = max_age
        self._clock = clock
        self._token = secrets.token_urlsafe(32)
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
        }

    # --- pages

    def overview(self, request: Request) -> Response:
        now = self._clock()
        attempts = self._history.attempts(limit=1)
        success = self._history.last_success()
        failed = []
        for attempt in self._history.attempts(limit=20, since=now - timedelta(days=7)):
            if attempt.outcome in ("ok", "problem"):
                break
            if attempt.outcome not in ("running", "busy"):
                failed.append(attempt)
        first = self._history.attempts(limit=1, offset=max(0, self._history.count() - 1))
        reference = success or (first[0].started if first else None)
        return self._page(
            "overview.html",
            statuses=self._history.statuses(now, self._max_age),
            last=attempts[0] if attempts else None,
            failed=failed,
            last_success=success,
            overdue=reference is not None and now - reference > self._max_age,
            max_age_hours=self._max_age // timedelta(hours=1),
            notice=NOTICES.get(request.query_params.get("notice", "")),
            **self._activity(),
        )

    def history(self, request: Request) -> Response:
        days = _number(request, "days", 30)
        days = days if days in RANGES else 30
        now = self._clock().astimezone()
        count = self._history.count()
        last_page = max(1, -(-count // PAGE))
        page = min(_number(request, "page", 1), last_page)
        runs = [
            attempt
            for attempt in reversed(self._history.attempts(since=now - timedelta(days=days)))
            if attempt.outcome in ("ok", "problem")
        ]

        def over_time(name: str, *, add: bool) -> list[Any]:
            values = [(run.started, getattr(run, name)) for run in runs]
            return slots(values, days, now, add=add)

        charts = [
            ("Items", line_chart("Items", over_time("items", add=False))),
            ("Bytes", line_chart("Bytes", over_time("size", add=False), in_bytes=True)),
        ]
        for name in ("added", "changed", "deleted", "errors"):
            title = name.capitalize()
            charts.append((title, bar_chart(title, over_time(name, add=True))))
        return self._page(
            "history.html",
            charts=charts,
            days=days,
            ranges=RANGES,
            period="hour" if days <= 7 else "day",
            attempts=self._history.attempts(limit=PAGE, offset=(page - 1) * PAGE),
            page=page,
            last_page=last_page,
        )

    def run(self, request: Request) -> Response:
        attempt = self._history.attempt(request.path_params["id"])
        if attempt is None:
            return self._page("message.html", 404, title="Not found", text="There is no such run.")
        return self._page(
            "run.html",
            attempt=attempt,
            groups=self._groups(attempt),
            messages=self._history.messages(attempt.id),
        )

    def system(self, request: Request) -> Response:
        now = self._clock().astimezone()
        days = _number(request, "days", 30)
        days = days if days in RANGES else 30
        since = now - timedelta(days=days)
        charts = [
            (title, line_chart(title, slots(values, days, now, add=False), in_bytes=True))
            for title, values in (
                ("Free space", self._history.series("free", since)),
                ("Archive size", self._history.series("archive_size", since)),
            )
        ]
        sample = self._history.system()
        expires = sample.values.get("certificate_expires")
        return self._page(
            "system.html",
            values=sample.values,
            times=sample.times,
            certificate_days=(expires - now).days if expires else None,
            certificate_ok=expires is None or expires - now > CERTIFICATE_WARNING,
            charts=charts,
            days=days,
            ranges=RANGES,
            state=self._state,
        )

    def progress(self, request: Request) -> Response:
        """Return only the part of the overview that changes during a backup."""
        activity = self._activity()
        response = self._page("progress.html", **activity)
        response.headers["X-Active"] = "1" if activity["active"] else "0"
        return response

    async def unreadable(self, request: Request, error: Exception) -> Response:
        return self._page(
            "message.html",
            500,
            title="The history cannot be read",
            text=f"{self._state}: {error}. Backups do not need it and continue to work.",
        )

    # --- buttons

    async def start(self, request: Request) -> Response:
        return await self._press(request, self._launcher.start)

    async def stop(self, request: Request) -> Response:
        return await self._press(request, self._launcher.stop)

    async def _press(self, request: Request, action: Callable[[], str]) -> Response:
        if not await self._is_ours(request):
            return self._page(
                "message.html",
                403,
                title="Not accepted",
                text="This request did not come from this page, or the page was restarted since "
                "you opened it. Go back to the overview and try again.",
            )
        notice = await run_in_threadpool(action)
        return RedirectResponse(f"/?notice={notice}", 303)

    async def _is_ours(self, request: Request) -> bool:
        """Check that a form of ours was sent, not one of another website."""
        if request.headers.get("origin") != f"http://{request.headers['host']}":
            return False
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_FORM:
                return False
        try:
            token = parse_qs(body.decode("ascii")).get("token", [""])[0]
        except ValueError:
            return False
        return secrets.compare_digest(token.encode(), self._token.encode())

    # --- helpers

    def _activity(self) -> dict[str, Any]:
        running = self._history.running()
        return {
            "running": running,
            "active": running is not None or self._launcher.is_active(),
            "parts": self._history.parts(running.id) if running else [],
        }

    def _groups(self, attempt: Attempt) -> list[tuple[str, list[Any]]]:
        parts = self._history.parts(attempt.id)
        groups = [
            ("Mailboxes", [part for part in parts if part.kind == "mailbox"]),
            ("Sites", [part for part in parts if part.kind == "site"]),
        ]
        return [group for group in groups if group[1]]

    def _page(self, template: str, status: int = 200, **values: Any) -> Response:  # noqa: ANN401
        text = self._templates.get_template(template).render(
            token=self._token,
            version=__version__,
            zone=f"{self._clock().astimezone():%Z}",
            **values,
        )
        return HTMLResponse(text, status)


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
