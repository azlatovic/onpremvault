"""One backup run over all selected mailboxes and SharePoint sites."""

import logging
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Set
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, fields

from onpremvault.config import MailboxConfig, SiteConfig
from onpremvault.graph.client import GraphClient, GraphError
from onpremvault.history import PartKey, Recorder
from onpremvault.mail.calendars import back_up_calendars
from onpremvault.mail.contacts import back_up_contacts
from onpremvault.mail.job import DOWNLOADS, MailboxJob, NoMailbox
from onpremvault.mail.mailboxes import Mailbox, Selection, select_mailboxes
from onpremvault.mail.messages import back_up_mail
from onpremvault.sharepoint.library import SiteJob
from onpremvault.sharepoint.sites import Site, SiteSelection, select_sites
from onpremvault.storage import Archive, RunSummary, ScopeSummary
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

# The kinds of scopes whose entries are items for people. An .ics or .vcf file is not one: it is
# made from an event or contact, which counts already.
ITEM_KINDS = frozenset({"sp", *(kind for kind, _ in KINDS.values())})


@dataclass
class MailboxResult:
    """The state of one mailbox in the archive, and what this run did."""

    address: str
    summary: ScopeSummary = field(default_factory=ScopeSummary)
    errors: int = 0
    reasons: Counter[str] = field(default_factory=Counter)  # the kinds of errors


@dataclass
class SiteResult:
    """The state of one SharePoint site in the archive, and what this run did."""

    name: str
    summary: ScopeSummary = field(default_factory=ScopeSummary)
    errors: int = 0
    reasons: Counter[str] = field(default_factory=Counter)  # the kinds of errors


@dataclass
class BackupResult:
    """The outcome of a finished run. Mailboxes or sites are None if they were not wanted."""

    run: RunSummary
    mailboxes: list[MailboxResult] | None
    sites: list[SiteResult] | None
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
) -> BackupResult:
    """Back up the given features of the selected mailboxes, and the selected sites, in one run.

    ``skipped`` has "mailbox" if a wanted feature is missing, so that nobody takes the mailboxes
    in the history for complete.
    """
    recorder = recorder or Recorder(None)
    mailboxes = select_mailboxes(client, mailbox_config) if mailbox_config else Selection()
    sharepoint = client.with_shared_pause()
    sites = select_sites(sharepoint, site_config) if site_config else SiteSelection()
    all_users = mailbox_config is not None and mailbox_config.wanted is None
    for name, config, selection in (
        ("mailboxes", mailbox_config, mailboxes),
        ("sites", site_config, sites),
    ):
        if config:
            recorder.coverage(**{name: "incomplete" if selection.problems else "complete"})
    names = {
        PartKey("mailbox", mailbox.user_id): mailbox.address for mailbox in mailboxes.mailboxes
    }
    names |= {PartKey("site", site.key): site.name for site in sites.sites}
    writer = Writer(archive, client.stop)
    try:
        recorder.run_started(writer.run.run_id, names)
        backup = _Backup(client, writer, set(features), recorder, all_users=all_users)
        for kind, problems in (("mailbox", mailboxes.problems), ("site", sites.problems)):
            for problem in problems:
                name = problem.partition(":")[0]
                writer.call(writer.run.record_error, f"{kind}:{name}", problem)
        if mailbox_config:
            backup.note_unselected(mailboxes.mailboxes)
        if site_config:
            backup.note_unselected_sites(sites.sites)
        with recorder.following(lambda: _progress(writer.run.progress(), names)):
            results, site_results = backup.run(mailboxes.mailboxes, sites.sites, sharepoint)
        summary = writer.call(writer.run.finish_run)
    finally:
        writer.close()
    for user_id, result in results.items():
        result.summary = _sum_scopes(summary, user_id)
    for site_key, site_result in site_results.items():
        site_result.summary = _sum_site(summary, site_key)
    parts = {
        PartKey("mailbox", id): (result.address, result.summary, result.errors)
        for id, result in results.items()
    }
    parts |= {
        PartKey("site", key): (result.name, result.summary, result.errors)
        for key, result in site_results.items()
    }
    recorder.results(summary, parts, skipped)
    return BackupResult(
        summary,
        sorted(results.values(), key=lambda result: result.address) if mailbox_config else None,
        sorted(site_results.values(), key=lambda result: result.name) if site_config else None,
        mailboxes.problems + sites.problems,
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
        self, mailboxes: list[Mailbox], sites: list[Site], sharepoint: GraphClient
    ) -> tuple[dict[str, MailboxResult], dict[str, SiteResult]]:
        """Back up several mailboxes and sites at a time; return the results by ID.

        Mail and SharePoint are different services with their own limits, so they do not wait for
        each other.
        """
        results: dict[str, MailboxResult] = {}
        site_results: dict[str, SiteResult] = {}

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
            site_results[site.key] = self._back_up_site(site, sharepoint, files)
            self._recorder.part_done(part, site_results[site.key].errors)

        with (
            ThreadPoolExecutor(FILES_AT_ONCE, "file") as files,
            ThreadPoolExecutor(MAILBOXES_AT_ONCE, "mailbox") as mailbox_pool,
            ThreadPoolExecutor(SITES_AT_ONCE, "site") as site_pool,
        ):
            futures = [mailbox_pool.submit(back_up_mailbox, mailbox) for mailbox in mailboxes]
            futures += [site_pool.submit(back_up_site, site) for site in sites]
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
        return results, site_results

    def note_unselected(self, mailboxes: list[Mailbox]) -> None:
        """Mention mailboxes that are in the archive but not part of this run."""
        selected = {mailbox.user_id for mailbox in mailboxes}
        run = self._writer.run

        def find() -> dict[str, str]:
            found: dict[str, str] = {}
            for kind, _ in KINDS.values():
                for scope in run.scopes(f"{kind}:"):
                    user_id = scope.split(":")[1]
                    if user_id not in selected and user_id not in found:
                        found[user_id] = next(run.items(scope)).path.split("/")[1]
            return found

        for address in self._writer.call(find).values():
            self.notes.append(f"{address}: not backed up in this run; its last state is kept")

    def note_unselected_sites(self, sites: list[Site]) -> None:
        """Mention sites that are in the archive but not part of this run."""
        selected = {site.key for site in sites}
        run = self._writer.run

        def find() -> dict[str, str]:
            found: dict[str, str] = {}
            for scope in run.scopes("sp:"):
                key = scope.split(":")[1]
                if key not in selected and key not in found:
                    found[key] = next(run.items(scope)).path.split("/")[1]
            return found

        for name in self._writer.call(find).values():
            self.notes.append(f"site {name}: not backed up in this run; its last state is kept")

    def _back_up_site(
        self, site: Site, client: GraphClient, files: ThreadPoolExecutor
    ) -> SiteResult:
        log.info("%s: started", site.name)
        job = SiteJob(client, self._writer, site, files)
        key = f"site:{site.key}"
        try:
            job.back_up()
        except GraphError as error:
            job.error(key, error)
        except FATAL as error:
            self._writer.stop(error)
            raise
        except Exception as error:
            job.error(key, describe_unexpected(error))
        log.info("%s: done, %d errors", site.name, job.errors)
        return SiteResult(site.name, errors=job.errors, reasons=job.reasons)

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


def _progress(
    scopes: Mapping[str, tuple[int, int]], parts: Iterable[PartKey]
) -> dict[PartKey, tuple[int, int]]:
    """Add up the progress of the scopes by mailbox and site."""
    total = dict.fromkeys(parts, (0, 0))
    for scope, (items, size) in scopes.items():
        kind, key = scope.split(":")[:2]
        part = PartKey("site" if kind == "sp" else "mailbox", key)
        before = total.get(part, (0, 0))
        total[part] = (before[0] + (items if kind in ITEM_KINDS else 0), before[1] + size)
    return total


def _sum_scopes(summary: RunSummary, user_id: str) -> ScopeSummary:
    """Add up the scopes of a mailbox. Derived files count as size, but not as items."""
    total = ScopeSummary()
    for scope, part in summary.scopes.items():
        kind, _, rest = scope.partition(":")
        if rest.partition(":")[0] != user_id:
            continue
        total.size += part.size
        if kind in ITEM_KINDS:
            total.items += part.items
            total.added += part.added
            total.changed += part.changed
            total.deleted += part.deleted
    return total


def _sum_site(summary: RunSummary, site_key: str) -> ScopeSummary:
    """Add up the libraries of a site."""
    parts = [
        part
        for scope, part in summary.scopes.items()
        if scope.startswith("sp:") and scope.split(":")[1] == site_key
    ]
    return ScopeSummary(
        **{f.name: sum(getattr(part, f.name) for part in parts) for f in fields(ScopeSummary)}
    )
