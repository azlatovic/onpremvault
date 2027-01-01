"""The pages about Microsoft 365: settings of a tenant, the script for Entra ID, a new tenant."""

import logging
import re
import sys
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from onpremvault.admin.answers import Settings
from onpremvault.admin.client import Declined, Unusable, WorkerClient
from onpremvault.admin.pairing import Worker
from onpremvault.causes import cause_text
from onpremvault.check import describe_missing
from onpremvault.entra import FILE_NAME, Script, make_script
from onpremvault.entra.links import Links
from onpremvault.features import FEATURES

if TYPE_CHECKING:
    from onpremvault.web.app import Pages, View

log = logging.getLogger(__name__)

MAX_LISTS = 1_000_000  # characters in a form with long lists of mailboxes
MAIL = ("mail", "calendar", "contacts")
CHOICES = (*MAIL, "sharepoint", "onedrive")
INSTALLER = "https://raw.githubusercontent.com/azlatovic/onpremvault/{}/deploy/proxmox/install.sh"

_DOMAIN = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")
_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?")
_FOLDER = re.compile(r"/[A-Za-z0-9._/-]+")

NOTICES = {
    "saved": "Saved. The next backup uses it.",
    "connected": "Saved, and signing in works. The next backup starts tonight, or now with "
    '"Run now" on the overview.',
}

# What to say next to a list that is used but empty.
UNCHOSEN = {
    "mailboxes": "Choose mailboxes: all or a list of addresses.",
    "sites": "Choose sites: all or a list of site addresses.",
    "onedrives": "Choose users: all or a list of addresses.",
}


class MicrosoftPages:
    """Uses the forms, the login and the workers of the other pages."""

    def __init__(self, pages: "Pages", links: Links) -> None:
        self._pages = pages
        self._links = links

    # --- settings of one tenant

    def show(self, request: Request) -> Response:
        view = self._pages.view(request)
        notice = NOTICES.get(request.query_params.get("notice", ""), "")
        if notice:
            notice = f"{view.worker.name}: {notice}"
        return self._page(request, view, notice=notice)

    def _page(
        self,
        request: Request,
        view: "View",
        status: int = 200,
        *,
        form: Mapping[str, str] | None = None,
        notice: str = "",
        problems: list[str] | None = None,
        unchosen: Mapping[str, str] | None = None,
    ) -> Response:
        client = self._pages.client(view.worker)
        settings, certificate, script, sizes = None, None, None, None
        problems = problems or []
        try:
            settings = client.settings()
            if settings.knows_onedrive:
                sizes = client.onedrive_sizes()
            certificate = _describe(client.certificate())
            script = self._script(view.worker, client, settings)
        except Unusable as error:
            problems.append(f"The worker cannot be used now: {error}.")
        except (Declined, ValueError) as error:
            log.warning("status page: the settings of a worker are not complete: %s", error)
            problems.append("The worker cannot say everything about its settings; see its log.")
        return self._pages.page(
            request,
            "microsoft.html",
            status,
            view=view,
            settings=settings,
            form=(dict(form) if form else _form_of(settings)) if settings else {},
            features=[
                FEATURES[name]
                for name in CHOICES
                if name != "onedrive" or (settings and settings.knows_onedrive)
            ],
            missing=self._missing(view, settings),
            sizes=sizes,
            certificate=certificate,
            script=script,
            file_name=FILE_NAME,
            sign_in=view.history.sign_in(),
            notice=notice,
            problems=problems,
            unchosen=unchosen or {},
        )

    async def save(self, request: Request) -> Response:
        form = await self._pages.form(request, longest=MAX_LISTS)
        if form is None:
            return self._pages.refused(request)
        return await run_in_threadpool(self._save, request, form)

    def _save(self, request: Request, form: Mapping[str, str]) -> Response:
        view = self._pages.view(request, form.get("worker", ""))
        if form.get("worker") != view.worker.archive_id:
            # Without this, the change would go to the first tenant in the list.
            text = (
                "Nothing was saved: the tenant of the page you used is not connected any more. "
                f"This page is about {view.worker.name}."
            )
            return self._page(request, view, 409, problems=[text])
        client = self._pages.client(view.worker)
        notice = "saved"
        try:
            before = client.settings()
            changes = _changes(form, before)
            unchosen = {name: text for name, text in UNCHOSEN.items() if changes.get(name) == []}
            if unchosen and not before.locked:
                text = "Nothing was saved. Something is not chosen yet; see the marked field below."
                return self._page(request, view, 400, form=form, problems=[text], unchosen=unchosen)
            after = client.change_settings(form.get("revision", ""), changes)
            new_client = after.client_id != before.client_id
            if new_client:
                notice = "connected"
            if after.client_id and (
                new_client or after.lists["features"] != before.lists["features"]
            ):
                self._check_quietly(client)  # so that the permissions are known, too
        except Declined as error:
            reasons = error.reasons or ["The worker declined it."]
            return self._page(request, view, 400, form=form, problems=reasons)
        except Unusable as error:
            text = f"The worker cannot be used now: {error}."
            return self._page(request, view, 503, form=form, problems=[text])
        log.info("status page: settings of worker %s saved", view.worker.name)
        self._pages.forget_age(view.worker)
        return RedirectResponse(self._pages.link(view, "/microsoft", notice=notice), 303)

    async def check(self, request: Request) -> Response:
        form = await self._pages.form(request)
        if form is None:
            return self._pages.refused(request)

        def call() -> Response:
            chosen = form.get("worker", "")
            view = self._pages.view(request, chosen)
            text = _check(self._pages.client(view.worker))
            self._pages.forget_age(view.worker)
            return self._page(request, self._pages.view(request, chosen), notice=text)

        return await run_in_threadpool(call)

    async def measure(self, request: Request) -> Response:
        """Show how large the OneDrives are. Only the worker's own question to Microsoft 365."""
        form = await self._pages.form(request)
        if form is None:
            return self._pages.refused(request)

        def call() -> Response:
            view = self._pages.view(request, form.get("worker", ""))
            try:
                self._pages.client(view.worker).onedrive_sizes(start=True)
            except Declined as error:
                reasons = error.reasons or ["The worker cannot measure it; it may need an upgrade."]
                return self._page(request, view, 400, problems=reasons)
            except Unusable as error:
                text = f"The worker cannot be used now: {error}."
                return self._page(request, view, 503, problems=[text])
            return RedirectResponse(self._pages.link(view, "/microsoft") + "#sizes", 303)

        return await run_in_threadpool(call)

    @staticmethod
    def _check_quietly(client: WorkerClient) -> None:
        try:
            client.check()
        except (Declined, Unusable) as error:  # the settings are saved anyway
            log.info("status page: the connection was not checked after the change: %s", error)

    def _missing(self, view: "View", settings: Settings | None) -> list[str]:
        """Say which permissions the last check missed, for what is still chosen."""
        chosen = settings.lists["features"] if settings else []
        found = view.history.system().values.get("permissions") or []
        return describe_missing(
            (each.permission, FEATURES[each.feature].description)
            for each in found
            if each.state == "missing" and each.feature in chosen and each.feature in FEATURES
        )

    # --- the script

    def _script(self, worker: Worker, client: WorkerClient, settings: Settings) -> Script:
        """Fill in the script. The last check says whether a fallback permission is needed."""
        found = self._pages.history_of(worker).system().values.get("permissions") or []
        refused = [
            each.feature
            for each in found
            if each.feature in FEATURES and each.permission == FEATURES[each.feature].fallback
        ]
        features = settings.lists["features"]
        return make_script(worker.tenant_id, client.certificate(), features, refused)

    async def download(self, request: Request) -> Response:
        form = await self._pages.form(request)
        if form is None:
            return self._pages.refused(request)

        def call() -> Response:
            view = self._pages.view(request, form.get("worker", ""))
            script = self._script_for(view.worker.archive_id)
            return _attachment(script) if script else self._no_script(request)

        return await run_in_threadpool(call)

    def linked(self, request: Request) -> Response:
        """Show what the link gives. Only the button uses it up, not a preview of the link."""
        archive_id = self._links.find(request.path_params["token"])
        if archive_id is None:
            return self._no_link(request)
        script = self._script_for(archive_id)
        if script is None:
            return self._no_script(request)
        return self._pages.page(request, "script.html", script=script, file_name=FILE_NAME)

    async def use_link(self, request: Request) -> Response:
        if await self._pages.form(request, with_token=False) is None:
            return self._pages.refused(request)

        def call() -> Response:
            token = request.path_params["token"]
            archive_id = self._links.find(token)
            script = self._script_for(archive_id) if archive_id else None
            if archive_id and script is None:
                return self._no_script(request)  # the link stays valid
            if script is None or not self._links.use(token):
                return self._no_link(request)
            log.info("status page: a link for the script was used")
            return _attachment(script)

        return await run_in_threadpool(call)

    def _script_for(self, archive_id: str) -> Script | None:
        for worker in self._pages.workers():
            if worker.archive_id == archive_id:
                client = self._pages.client(worker)
                try:
                    return self._script(worker, client, client.settings())
                except (Declined, Unusable, ValueError) as error:
                    log.warning("status page: no script for worker %s: %s", worker.name, error)
        return None

    def _no_link(self, request: Request) -> Response:
        return self._pages.page(
            request,
            "message.html",
            404,
            title="This link is not valid",
            text="It works once and for one hour. Log in and download the script under "
            "Settings > Microsoft 365, or create a new link on the server with: opv script-link",
        )

    def _no_script(self, request: Request) -> Response:
        return self._pages.page(
            request,
            "message.html",
            503,
            title="The script cannot be created now",
            text="The worker does not answer or its settings are not complete. Try again later.",
        )

    # --- a new tenant

    def new_tenant(self, request: Request) -> Response:
        return self._pages.page(request, "tenant.html", form={}, problems=[], command="")

    def remove_tenant(self, request: Request) -> Response:
        """Only show commands: this page cannot remove anything, and no worker is asked."""
        commands = [(worker, remove_command(worker)) for worker in self._pages.workers()]
        return self._pages.page(request, "remove.html", commands=commands)

    async def make_command(self, request: Request) -> Response:
        form = await self._pages.form(request)
        if form is None:
            return self._pages.refused(request)
        command, problems = install_command(form)
        return self._pages.page(
            request,
            "tenant.html",
            400 if problems else 200,
            form=form,
            problems=problems,
            command=command,
        )


def _check(client: WorkerClient) -> str:
    try:
        cause = client.check()
    except Declined as error:
        return " ".join(error.reasons) or "The worker declined the check."
    except Unusable as error:
        return f"The worker cannot be used now: {error}."
    if cause is None:
        return "Signing in to Microsoft 365 works, and no permission is missing."
    return f"There is a problem: {cause_text(cause)}."


def _describe(certificate: str) -> tuple[datetime, str]:
    """Return expiry and thumbprint, in the way that Entra ID shows it."""
    found = x509.load_pem_x509_certificate(certificate.encode())
    return found.not_valid_after_utc, found.fingerprint(hashes.SHA1()).hex().upper()  # noqa: S303


def _attachment(script: Script) -> Response:
    return Response(
        script.content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{FILE_NAME}"'},
    )


def _form_of(settings: Settings) -> dict[str, str]:
    form = {name: "yes" for name in CHOICES if name in settings.lists["features"]}
    form |= {"client_id": settings.client_id, "revision": settings.revision}
    for name in ("mailboxes", "sites", "onedrives"):
        chosen = settings.lists[name]
        # OneDrive is off at first, and nobody should get all of them by accident.
        everything = chosen == ["all"] or (not chosen and name != "onedrives")
        form[f"{name}_all"] = "yes" if everything else ""
        form[name] = "" if everything else "\n".join(chosen)
        form[f"{name}_excluded"] = "\n".join(settings.lists[f"{name}_excluded"])
    return form


def _changes(form: Mapping[str, str], before: Settings) -> dict[str, Any]:
    """Turn the form into settings. The worker checks them."""
    features = {name for name in before.lists["features"] if name not in CHOICES}
    features |= {name for name in CHOICES if form.get(name) == "yes"}
    if features & {*MAIL, "onedrive"}:
        features.add("users")  # nobody is found without it
    changes: dict[str, Any] = {"features": [name for name in FEATURES if name in features]}
    if client_id := form.get("client_id", "").strip():
        changes["client_id"] = client_id
    is_used = {
        "mailboxes": bool(features & set(MAIL)),
        "sites": "sharepoint" in features,
        "onedrives": "onedrive" in features,
    }
    for name, used in is_used.items():
        chosen = _entries(form.get(name, ""))
        changes[name] = ["all"] if form.get(f"{name}_all") == "yes" else chosen
        changes[f"{name}_excluded"] = _entries(form.get(f"{name}_excluded", ""))
        # An unused list may stay as it is, also if it is empty.
        if not used:
            del changes[name], changes[f"{name}_excluded"]
    return changes


def _entries(text: str) -> list[str]:
    return [part for part in re.split(r"[\s,;]+", text) if part]


def installed_version() -> str:
    """Return the commit that is installed here, so that a new worker gets the same one."""
    try:
        commit = (Path(sys.prefix).parent / "commit").read_text("ascii").strip()
    except (OSError, ValueError):
        return "main"
    return commit if re.fullmatch(r"[0-9a-f]{40}", commit) else "main"


def install_command(form: Mapping[str, str]) -> tuple[str, list[str]]:
    """Return the command for the Proxmox host. Every value is checked, so none needs quotes."""
    problems = []
    domain = form.get("domain", "").strip().rstrip(".").lower()
    try:
        domain = domain.encode("idna").decode()
    except UnicodeError:
        domain = ""
    if not _DOMAIN.fullmatch(domain):
        problems.append("Domain: enter one of the tenant's domains, such as example.com.")
    name = form.get("name", "").strip().lower()
    if name and not _NAME.fullmatch(name):
        problems.append("Short name: only letters from a to z, digits and hyphens.")
    folder = form.get("folder", "").strip()
    if folder and not _FOLDER.fullmatch(folder):
        problems.append("Folder: a full path without spaces and special characters.")
    if problems:
        return "", problems
    version = installed_version()
    parts = [f"--new --ref {version} --domain {domain}"]
    if name:
        parts.append(f"--hostname opv-{name}")
    if folder:
        parts.append(f"--data {folder}")
    return _installer(version, *parts), []


def remove_command(worker: Worker) -> str:
    """Return the command that removes a worker. The ID was checked when it was loaded."""
    return _installer(installed_version(), f"--remove-worker {worker.archive_id}")


def _installer(version: str, *options: str) -> str:
    file = "/root/onpremvault-install.sh"
    return f"wget -qO {file} {INSTALLER.format(version)} && bash {file} {' '.join(options)}"
