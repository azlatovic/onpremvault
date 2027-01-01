"""One backup run over all selected mailboxes, SharePoint sites and OneDrives."""

import logging
from collections import Counter
from collections.abc import Callable, Container, Iterable, Mapping, Set
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, fields

from onpremvault.causes import DEPARTED, LOCKED, cause_text
from onpremvault.config import MailboxConfig, SiteConfig
from onpremvault.departed import find_departed
from onpremvault.graph.client import GraphClient, GraphError
from onpremvault.history import PartKey, Recorder
from onpremvault.mail.calendars import back_up_calendars
from onpremvault.mail.contacts import back_up_contacts
from onpremvault.mail.job import DOWNLOADS, MailboxJob, NoMailbox
from onpremvault.mail.mailboxes import Mailbox, Selection, select_mailboxes
from onpremvault.mail.messages import back_up_mail
from onpremvault.sharepoint.library import OneDriveJob, SiteJob
from onpremvault.sharepoint.onedrive import NoDrive, select_onedrives
from onpremvault.sharepoint.sites import Site, SiteSelection, folder_name, select_sites
from onpremvault.storage import Archive, Run, RunSummary, ScopeSummary
from onpremvault.writer import FATAL, Writer, describe_unexpected

log = logging.getLogger(__name__)

MAILBOXES_AT_ONCE = 4
SITES_AT_ONCE = 2  # and one library of a site at a time
FILES_AT_ONCE = 4  # downloads from all sites together

# Feature name -> the kind of its scopes, and what backs it up.
KINDS: dict[str, tuple[str, Callable[[MailboxJob], None]]] = {
    "mail": ("mail", back_up_mail),
    "calendar": ("calendar", back_up_calendars),
    "contacts": ("contact", back_up_contacts),
}

# The kinds of scopes with files, and what the history calls their owners.
LIBRARIES = {"sp": "site", "od": "onedrive"}

# All kinds of scopes, and what the history calls their owners.
SCOPES = {kind: "mailbox" for kind, _ in KINDS.values()} | LIBRARIES

PREFIXES = {"site": "site ", "onedrive": "OneDrive "}  # of names that come from the archive

LISTED = "listed"  # it still exists, so there is nothing to ask

# The kinds of scopes whose entries are items for people. An .ics or .vcf file is not one: it is
# made from an event or contact, which counts already.
ITEM_KINDS = frozenset({"sp", "od", *(kind for kind, _ in KINDS.values())})


@dataclass
class MailboxResult:
    """The state of one mailbox in the archive, and what this run did."""

    address: str
    summary: ScopeSummary = field(default_factory=ScopeSummary)
    errors: int = 0
    reasons: Counter[str] = field(default_factory=Counter)  # the kinds of errors


@dataclass
class SiteResult:
    """The state of one SharePoint site or OneDrive in the archive, and what this run did."""

    name: str
    summary: ScopeSummary = field(default_factory=ScopeSummary)
    errors: int = 0
    reasons: Counter[str] = field(default_factory=Counter)  # the kinds of errors
    locked: bool = False  # in Microsoft 365; the archive keeps the last state


@dataclass
class BackupResult:
    """The outcome of a finished run. Mailboxes and so on are None if they were not wanted."""

    run: RunSummary
    mailboxes: list[MailboxResult] | None
    sites: list[SiteResult] | None
    onedrives: list[SiteResult] | None
    problems: list[str]
    notes: list[str]


def back_up(
    client: GraphClient,
    archive: Archive,
    mailbox_config: MailboxConfig | None,
    features: Iterable[str],
    site_config: SiteConfig | None = None,
    recorder: Recorder | None = None,
    skipped: Set[str] = frozenset(),
    onedrive_config: MailboxConfig | None = None,
) -> BackupResult:
    """Back up the given features of the selected mailboxes, sites and OneDrives in one run.

    ``skipped`` has "mailbox" if a wanted feature is missing, so that nobody takes the mailboxes
    in the history for complete.
    """
    recorder = recorder or Recorder(None)
    mailboxes = select_mailboxes(client, mailbox_config) if mailbox_config else Selection()
    sharepoint = client.with_shared_pause()
    sites = select_sites(sharepoint, site_config) if site_config else SiteSelection()
    onedrives = select_onedrives(client, onedrive_config) if onedrive_config else Selection()
    all_users = mailbox_config is not None and mailbox_config.wanted is None
    for name, config, selection in (
        ("mailboxes", mailbox_config, mailboxes),
        ("sites", site_config, sites),
        ("onedrives", onedrive_config, onedrives),
    ):
        if config:
            recorder.coverage(**{name: "incomplete" if selection.problems else "complete"})
    names = {
        PartKey("mailbox", mailbox.user_id): mailbox.address for mailbox in mailboxes.mailboxes
    }
    names |= {PartKey("site", site.key): site.name for site in sites.sites}
    names |= {
        PartKey("onedrive", user.user_id): f"OneDrive {user.address}"
        for user in onedrives.mailboxes
    }
    writer = Writer(archive, client.stop)
    try:
        locked = {
            PartKey("site", key): path
            for path, key in writer.call(_find_sites, writer.run, sites.locked).items()
        }
        names |= locked
        others = _find_others(
            writer,
            recorder,
            names,
            {
                "mailbox": mailboxes.listed if mailbox_config else None,
                "site": frozenset() if site_config else None,
                "onedrive": onedrives.listed if onedrive_config else None,
            },
        )
        site_host = next((site.id.split(",")[0] for site in sites.sites), None)
        before = {part for part, (_, cause) in others.items() if cause == DEPARTED}
        departed = find_departed(
            sharepoint,
            [part for part, (_, cause) in others.items() if cause != LISTED],
            before,
            site_host,
        )
        gone = {part: others[part][0] for part in sorted(departed)}
        recorder.run_started(writer.run.run_id, names | gone, departed)
        backup = _Backup(client, writer, set(features), recorder, all_users=all_users)
        for kind, problems in (
            ("mailbox", mailboxes.problems),
            ("site", sites.problems),
            ("onedrive", onedrives.problems),
        ):
            for problem in problems:
                name = problem.partition(":")[0]
                writer.call(writer.run.record_error, f"{kind}:{name}", problem)
        for part, (name, _) in others.items():
            if part not in departed:
                backup.notes.append(f"{name}: not backed up in this run; its last state is kept")
        with recorder.following(lambda: _progress(writer.run.progress(), names)):
            results, libraries = backup.run(
                mailboxes.mailboxes,
                sites.sites,
                onedrives.mailboxes,
                sharepoint,
                all_onedrives=onedrive_config is not None and onedrive_config.wanted is None,
            )
        libraries |= {part: SiteResult(path, locked=True) for part, path in locked.items()}
        summary = writer.call(writer.run.finish_run)
    finally:
        writer.close()
    for user_id, result in results.items():
        result.summary = _sum_scopes(summary, user_id)
    for part, library_result in libraries.items():
        library_result.summary = _sum_libraries(summary, part)
    parts = {
        PartKey("mailbox", id): (result.address, result.summary, result.errors)
        for id, result in results.items()
    }
    parts |= {
        part: (names[part], result.summary, result.errors) for part, result in libraries.items()
    }
    parts |= {part: (name, _sum_part(summary, part), 0) for part, name in gone.items()}
    names |= gone
    causes = {part: LOCKED for part, result in libraries.items() if result.locked}
    causes |= dict.fromkeys(gone, DEPARTED)
    for part, cause in causes.items():
        last = recorder.last_success(part)
        state = (
            f"its last state, of {last.astimezone():%Y-%m-%d %H:%M}," if last else "what is stored"
        )
        backup.notes.append(f"{names[part]}: {cause_text(cause)}; {state} is kept")
    recorder.results(summary, parts, skipped, causes)

    def of_kind(kind: str) -> list[SiteResult]:
        found = [result for part, result in libraries.items() if part.kind == kind]
        return sorted(found, key=lambda result: result.name)

    return BackupResult(
        summary,
        sorted(results.values(), key=lambda result: result.address) if mailbox_config else None,
        of_kind("site") if site_config else None,
        of_kind("onedrive") if onedrive_config else None,
        mailboxes.problems + sites.problems + onedrives.problems,
        sorted(backup.notes),
    )


class _Backup:
    def __init__(
        self,
        client: GraphClient,
        writer: Writer,
        features: Set[str],
        recorder: Recorder,
        *,
        all_users: bool,
    ) -> None:
        self._client = client
        self._recorder = recorder
        self._writer = writer
        self._features = features
        self._all_users = all_users
        self._check_archives = True
        self.notes: list[str] = []

    def run(
        self,
        mailboxes: list[Mailbox],
        sites: list[Site],
        onedrives: list[Mailbox],
        sharepoint: GraphClient,
        *,
        all_onedrives: bool,
    ) -> tuple[dict[str, MailboxResult], dict[PartKey, SiteResult]]:
        """Back up several mailboxes, sites and OneDrives at a time; return the results by ID.

        Mail and SharePoint are different services with their own limits, so they do not wait for
        each other.
        """
        results: dict[str, MailboxResult] = {}
        libraries: dict[PartKey, SiteResult] = {}

        def back_up_mailbox(mailbox: Mailbox) -> None:
            part = PartKey("mailbox", mailbox.user_id)
            self._recorder.part_started(part)
            if result := self._back_up(mailbox):
                results[mailbox.user_id] = result
                self._recorder.part_done(part, result.errors)
            else:
                self._recorder.part_absent(part)

        def back_up_site(site: Site) -> None:
            part = PartKey("site", site.key)
            self._recorder.part_started(part)
            job = SiteJob(sharepoint, self._writer, site, files)
            libraries[part] = self._back_up_libraries(site.name, f"site:{site.key}", job)
            self._recorder.part_done(part, libraries[part].errors)

        def back_up_onedrive(user: Mailbox) -> None:
            part = PartKey("onedrive", user.user_id)
            self._recorder.part_started(part)
            job = OneDriveJob(sharepoint, self._writer, user, files)
            key = f"onedrive:{user.user_id}"
            try:
                libraries[part] = self._back_up_libraries(user.address, key, job)
            except NoDrive:
                if all_onedrives and not self._writer.call(self._writer.run.scopes, job.prefix):
                    log.info("%s: has no OneDrive", user.address)
                    self._recorder.part_absent(part)
                    return
                job.error(key, "has no OneDrive; what is in the archive is kept")
                libraries[part] = SiteResult(user.address, errors=job.errors, reasons=job.reasons)
            self._recorder.part_done(part, libraries[part].errors)

        with (
            ThreadPoolExecutor(FILES_AT_ONCE, "file") as files,
            ThreadPoolExecutor(MAILBOXES_AT_ONCE, "mailbox") as mailbox_pool,
            ThreadPoolExecutor(SITES_AT_ONCE, "site") as site_pool,
        ):
            futures = [mailbox_pool.submit(back_up_mailbox, mailbox) for mailbox in mailboxes]
            futures += [site_pool.submit(back_up_site, site) for site in sites]
            futures += [site_pool.submit(back_up_onedrive, user) for user in onedrives]
            try:
                for future in as_completed(futures):
                    future.result()
            except BaseException as error:
                self._writer.stop(error)
                for pool in (mailbox_pool, site_pool):
                    pool.shutdown(wait=False, cancel_futures=True)
                if self._writer.failure not in (None, error):
                    raise self._writer.failure from None  # type: ignore[misc]
                raise
        return results, libraries

    def _back_up_libraries(self, name: str, key: str, job: SiteJob | OneDriveJob) -> SiteResult:
        what = LIBRARIES[job.kind]
        log.info("%s %s: started", what, name)
        try:
            job.back_up()
        except NoDrive:
            raise
        except GraphError as error:
            job.failed(key, error)
        except FATAL as error:
            self._writer.stop(error)
            raise
        except Exception as error:
            job.error(key, describe_unexpected(error))
        log.info("%s %s: done, %d errors", what, name, job.errors)
        return SiteResult(name, errors=job.errors, reasons=job.reasons, locked=job.locked)

    def _back_up(self, mailbox: Mailbox) -> MailboxResult | None:
        """Back up one mailbox; return None if the user has none."""
        log.info("%s: started", mailbox.address)
        with ThreadPoolExecutor(DOWNLOADS, "download") as downloads:
            job = MailboxJob(self._client, self._writer, mailbox, downloads)
            for feature, (kind, function) in KINDS.items():
                if feature not in self._features:
                    continue
                try:
                    function(job)
                except NoMailbox:
                    if self._all_users and not self._is_known(mailbox):
                        log.info("%s: has no mailbox in Exchange Online", mailbox.address)
                        return None
                    job.error(f"mailbox:{mailbox.user_id}", "has no mailbox in Exchange Online")
                    break
                except GraphError as error:
                    job.error(f"{kind}:{mailbox.user_id}", error)
                except FATAL as error:
                    self._writer.stop(error)  # before waiting for the other downloads
                    raise
                except Exception as error:
                    job.error(f"{kind}:{mailbox.user_id}", describe_unexpected(error))
            self._check_online_archive(mailbox)
        log.info("%s: done, %d errors", mailbox.address, job.errors)
        return MailboxResult(mailbox.address, errors=job.errors, reasons=job.reasons)

    def _is_known(self, mailbox: Mailbox) -> bool:
        run = self._writer.run
        return any(
            self._writer.call(run.scopes, f"{kind}:{mailbox.user_id}:")
            for kind, _ in KINDS.values()
        )

    def _check_online_archive(self, mailbox: Mailbox) -> None:
        """Say once per mailbox that its online archive is not backed up.

        Only the beta version of Graph tells whether there is one, so this must never matter
        to the backup: after the first failure it is not tried again in this run.
        """
        name = f"online-archive-note:{mailbox.user_id}"
        writer = self._writer
        if not self._check_archives or writer.call(writer.archive.get_delta_link, name):
            return
        try:
            url = self._client.beta_url(f"{mailbox.url}/settings/exchange")
            settings = self._client.get_json(url)
        except GraphError:
            self._check_archives = False
            log.info("cannot tell which mailboxes have an online archive")
            return
        if settings.get("inPlaceArchiveMailboxId"):
            self.notes.append(
                f"{mailbox.address}: has an online archive (In-Place Archive), "
                "which is not backed up yet"
            )
            writer.call(writer.run.set_delta_link, name, "shown")


def _find_others(
    writer: Writer,
    recorder: Recorder,
    selected: Container[PartKey],
    listed: Mapping[str, Set[str] | None],
) -> dict[PartKey, tuple[str, str | None]]:
    """Return what was backed up before but is not part of this run: its name and last cause.

    ``listed`` has the IDs that Microsoft listed in this run, by kind, and None for a kind that is
    turned off. The cause of those is ``LISTED``.
    """
    known = recorder.known_parts()

    def find(run: Run) -> dict[PartKey, str]:
        found: dict[PartKey, str] = {}
        for kind, what in SCOPES.items():
            for scope in run.scopes(f"{kind}:") if listed[what] is not None else []:
                part = PartKey(what, scope.split(":")[1])
                if part not in selected and part not in found:
                    folder = next(run.items(scope)).path.split("/")[1]
                    found[part] = PREFIXES.get(what, "") + folder
        return found

    stored = writer.call(find, writer.run)
    # A OneDrive that was locked from the start is in the history but not in the archive.
    for part, (name, _) in known.items():
        if listed.get(part.kind) is not None and part not in selected:
            stored[part] = name
    return {
        part: (
            name,
            LISTED if part.key in (listed[part.kind] or ()) else known.get(part, ("", None))[1],
        )
        for part, name in stored.items()
    }


def _find_sites(run: Run, paths: Iterable[str]) -> dict[str, str]:
    """Return the keys of sites by path, from the archive: Graph does not say them if locked.

    A site that is not in the archive gets its path as the key.
    """
    found = {path: path for path in paths}
    wanted = {folder_name(path).casefold(): path for path in found}
    for scope in run.scopes("sp:") if wanted else []:
        folder = next(run.items(scope)).path.split("/")[1].casefold()
        if folder in wanted:
            found[wanted[folder]] = scope.split(":")[1]
    return found


def _progress(
    scopes: Mapping[str, tuple[int, int]], parts: Iterable[PartKey]
) -> dict[PartKey, tuple[int, int]]:
    """Add up the progress of the scopes by mailbox, site and OneDrive."""
    total = dict.fromkeys(parts, (0, 0))
    for scope, (items, size) in scopes.items():
        kind, key = scope.split(":")[:2]
        part = PartKey(LIBRARIES.get(kind, "mailbox"), key)
        before = total.get(part, (0, 0))
        total[part] = (before[0] + (items if kind in ITEM_KINDS else 0), before[1] + size)
    return total


def _sum_part(summary: RunSummary, part: PartKey) -> ScopeSummary:
    return (
        _sum_scopes(summary, part.key) if part.kind == "mailbox" else _sum_libraries(summary, part)
    )


def _sum_scopes(summary: RunSummary, user_id: str) -> ScopeSummary:
    """Add up the scopes of a mailbox. Derived files count as size, but not as items."""
    total = ScopeSummary()
    for scope, part in summary.scopes.items():
        kind, _, rest = scope.partition(":")
        # A OneDrive has the ID of its user, too, but it is not a part of the mailbox.
        if kind in LIBRARIES or rest.partition(":")[0] != user_id:
            continue
        total.size += part.size
        if kind in ITEM_KINDS:
            total.items += part.items
            total.added += part.added
            total.changed += part.changed
            total.deleted += part.deleted
    return total


def _sum_libraries(summary: RunSummary, owner: PartKey) -> ScopeSummary:
    """Add up the libraries of a site or a OneDrive."""
    parts = [
        part
        for scope, part in summary.scopes.items()
        if LIBRARIES.get(scope.split(":")[0]) == owner.kind and scope.split(":")[1] == owner.key
    ]
    return ScopeSummary(
        **{f.name: sum(getattr(part, f.name) for part in parts) for f in fields(ScopeSummary)}
    )
