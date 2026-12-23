"""One backup run over all selected mailboxes."""

import logging
import sqlite3
from collections.abc import Callable, Iterable, Set
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from onpremvault.config import MailboxConfig
from onpremvault.graph.auth import AuthError
from onpremvault.graph.client import ClientStopped, GraphClient, GraphError
from onpremvault.mail.calendars import back_up_calendars
from onpremvault.mail.contacts import back_up_contacts
from onpremvault.mail.job import DOWNLOADS, MailboxJob, NoMailbox, Stopped, Writer
from onpremvault.mail.mailboxes import Mailbox, select_mailboxes
from onpremvault.mail.messages import back_up_mail
from onpremvault.storage import Archive, ArchiveError, RunSummary, ScopeSummary

log = logging.getLogger(__name__)

MAILBOXES_AT_ONCE = 4

# Feature name -> the kind of its scopes, and what backs it up.
KINDS: dict[str, tuple[str, Callable[[MailboxJob], None]]] = {
    "mail": ("mail", back_up_mail),
    "calendar": ("calendar", back_up_calendars),
    "contacts": ("contact", back_up_contacts),
}

# These end the whole backup; anything else is an error of one mailbox.
_FATAL = (AuthError, ArchiveError, OSError, sqlite3.Error, Stopped, ClientStopped)


@dataclass
class MailboxResult:
    """The state of one mailbox in the archive, and what this run did."""

    address: str
    summary: ScopeSummary = field(default_factory=ScopeSummary)
    errors: int = 0


@dataclass
class BackupResult:
    """The outcome of a finished run."""

    run: RunSummary
    mailboxes: list[MailboxResult]
    problems: list[str]
    notes: list[str]


def back_up(
    client: GraphClient, archive: Archive, config: MailboxConfig, features: Iterable[str]
) -> BackupResult:
    """Back up the given features of the selected mailboxes in one run."""
    selection = select_mailboxes(client, config)
    writer = Writer(archive, client.stop)
    try:
        backup = _Backup(client, writer, set(features), all_users=config.wanted is None)
        for problem in selection.problems:
            name = problem.partition(":")[0]
            writer.call(writer.run.record_error, f"mailbox:{name}", problem)
        backup.note_unselected(selection.mailboxes)
        results = backup.run(selection.mailboxes)
        summary = writer.call(writer.run.finish_run)
    finally:
        writer.close()
    for user_id, result in results.items():
        result.summary = _sum_scopes(summary, user_id)
    mailboxes = sorted(results.values(), key=lambda result: result.address)
    return BackupResult(summary, mailboxes, selection.problems, sorted(backup.notes))


class _Backup:
    def __init__(
        self, client: GraphClient, writer: Writer, features: Set[str], *, all_users: bool
    ) -> None:
        self._client = client
        self._writer = writer
        self._features = features
        self._all_users = all_users
        self._check_archives = True
        self.notes: list[str] = []

    def run(self, mailboxes: list[Mailbox]) -> dict[str, MailboxResult]:
        """Back up several mailboxes at a time; return the results by user ID."""
        results = {}
        with ThreadPoolExecutor(MAILBOXES_AT_ONCE, "mailbox") as pool:
            futures = {pool.submit(self._back_up, mailbox): mailbox for mailbox in mailboxes}
            try:
                for future in as_completed(futures):
                    if result := future.result():
                        results[futures[future].user_id] = result
            except BaseException as error:
                self._writer.stop(error)
                pool.shutdown(wait=False, cancel_futures=True)
                if self._writer.failure not in (None, error):
                    raise self._writer.failure from None  # type: ignore[misc]
                raise
        return results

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
                except _FATAL as error:
                    self._writer.stop(error)  # before waiting for the other downloads
                    raise
                except Exception as error:
                    # Only the type and place: the message could quote the mailbox's content.
                    trace = error.__traceback__
                    while trace and trace.tb_next:
                        trace = trace.tb_next
                    place = f"{trace.tb_frame.f_code.co_name}:{trace.tb_lineno}" if trace else "?"
                    job.error(
                        f"{kind}:{mailbox.user_id}",
                        f"unexpected {type(error).__name__} in {place}",
                    )
            self._check_online_archive(mailbox)
        log.info("%s: done, %d errors", mailbox.address, job.errors)
        return MailboxResult(mailbox.address, errors=job.errors)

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


def _sum_scopes(summary: RunSummary, user_id: str) -> ScopeSummary:
    """Add up the scopes of a mailbox. Derived files count as size, but not as items."""
    total = ScopeSummary()
    kinds = {kind for kind, _ in KINDS.values()}
    for scope, part in summary.scopes.items():
        kind, _, rest = scope.partition(":")
        if rest.partition(":")[0] != user_id:
            continue
        total.size += part.size
        if kind in kinds:
            total.items += part.items
            total.added += part.added
            total.changed += part.changed
            total.deleted += part.deleted
    return total
