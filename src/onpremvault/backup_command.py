"""``opv backup``: one run over all selected mailboxes and SharePoint sites.

Exit codes: 0 success, 1 finished with errors or without a permission, 2 no finished run.
"""

import logging
import sqlite3
import sys
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta

from onpremvault.backup import ITEM_KINDS, KINDS, BackupResult, SiteResult, back_up
from onpremvault.causes import BUSY, PERMISSION, cause_of
from onpremvault.commands import show_progress
from onpremvault.config import (
    ConfigError,
    ConnectionConfig,
    MissingPermission,
    load_backup_wait,
    load_connection_config,
    load_mailbox_config,
    load_onedrive_config,
    load_site_config,
    load_storage_config,
    state_folder,
)
from onpremvault.features import FEATURES
from onpremvault.graph.auth import (
    AuthError,
    CertificateTokenSource,
    TokenSource,
    load_certificate,
    token_roles,
    with_patience,
)
from onpremvault.graph.client import GraphClient, GraphError
from onpremvault.graph.permissions import PermissionReport, check_permissions
from onpremvault.history import Recorder, reason
from onpremvault.managed import WAITING_TEXT, effective_env, is_waiting
from onpremvault.processes import Terminated, terminate_like_interrupt
from onpremvault.sharepoint.onedrive import find_refused
from onpremvault.storage import (
    Archive,
    ArchiveError,
    ArchiveLocked,
    ScopeSummary,
    describe_error,
)
from onpremvault.waiting import FIRST, FREE, NOT_NEEDED, Waiting
from onpremvault.writer import describe_unexpected

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_PROBLEM = 1
EXIT_FAILED = 2

SHAREPOINT = "sharepoint"
ONEDRIVE = "onedrive"


def run_backup(env: Mapping[str, str], trigger: str = "manual") -> int:
    """Back up everything that is configured, print a summary and record the attempt."""
    show_progress()
    if is_waiting(env):  # not a failed backup: nothing is recorded and nobody gets a mail
        print(WAITING_TEXT)
        return EXIT_OK if trigger == "scheduled" else EXIT_FAILED
    recorder = Recorder.from_env(env)
    end = _End(EXIT_FAILED, "failed", "the backup ended unexpectedly")
    try:
        with terminate_like_interrupt():
            recorder.begin(trigger)
            if trigger == "scheduled":
                end = _wait_and_back_up(env, recorder)
            else:
                end = _back_up(env, recorder)
    except Exception as error:
        end = _End(EXIT_FAILED, "failed", describe_unexpected(error), cause_of(error))
        raise
    finally:
        recorder.finish(end.code, end.outcome, end.message, end.cause)
        if end.archive and end.run_id:
            _save_history(recorder, end.archive, end.run_id)
        recorder.close()
    return end.code


@dataclass
class _End:
    """How the attempt ended: exit code, outcome and message for the history."""

    code: int
    outcome: str
    message: str = ""
    cause: str | None = None
    archive: Archive | None = None
    run_id: str = ""


def _wait_and_back_up(env: Mapping[str, str], recorder: Recorder) -> _End:
    """Back up when no other command writes to the archive any more, unless that did the work."""
    try:
        waiting = Waiting(env, state_folder(env), recorder.attempt, load_backup_wait(env))
        while True:
            state = waiting.wait()
            if state != FREE:
                return _after_waiting(state, waiting)
            end = _back_up(env, recorder)
            if end.outcome != "busy" or waiting.is_over():
                return end
            waiting.pause()
    except (ConfigError, sqlite3.Error) as error:
        # The history or a setting cannot be read. The backup itself reports a wrong setting.
        log.warning("this backup does not wait for others: %s", error)
        return _back_up(env, recorder)
    except KeyboardInterrupt as error:
        return _interrupted(error)


def _after_waiting(state: str, waiting: Waiting) -> _End:
    began = f"{waiting.other.astimezone():%Y-%m-%d %H:%M}" if waiting.other else "unknown"
    if state == NOT_NEEDED:
        text = f"not needed: the backup of {began} was running and is complete"
        print(text)
        return _End(EXIT_OK, "busy", text)
    minutes = waiting.limit // timedelta(minutes=1)
    if state == FIRST:
        text = (
            f"not started after {minutes} minutes: the first full backup of this archive, "
            f"begun {began}, is still running"
        )
        print(text)
        return _End(EXIT_OK, "busy", text)
    text = f"not started after {minutes} minutes: another opv command is still running"
    print(f"ERROR: {text}", file=sys.stderr)
    return _End(EXIT_FAILED, "failed", text, BUSY)


def _interrupted(error: KeyboardInterrupt) -> _End:
    print("Interrupted. The next run continues from here.", file=sys.stderr)
    by = "SIGTERM" if isinstance(error, Terminated) else "Ctrl+C"
    return _End(EXIT_FAILED, "stopped", f"stopped by {by}")


def _back_up(env: Mapping[str, str], recorder: Recorder) -> _End:
    started = False
    try:
        env = effective_env(env)
        connection = load_connection_config(env)
        enabled = {feature.name for feature in connection.features}
        mailboxes = load_mailbox_config(env) if enabled & KINDS.keys() else None
        sites = load_site_config(env) if SHAREPOINT in enabled else None
        onedrives = load_onedrive_config(env) if ONEDRIVE in enabled else None
        storage = load_storage_config(env)
        archive = Archive.open(
            storage.data_dir,
            storage.index_dir,
            guard=storage.guard,
            hardlinks=storage.hardlinks,
            retention=storage.retention,
            settings=env,
        )
        recorder.sample("backup", disk=archive.check_and_log())
        recorder.sample("backup", certificate_expires=_expiry(connection))
        tokens, report = _sign_in(connection, recorder, env)
        recorder.coverage(
            mailboxes="off" if mailboxes is None else "skipped",
            sites="off" if sites is None else "skipped",
            onedrives="off" if onedrives is None else "skipped",
        )
        features = [feature.name for feature in report.granted if feature.name in KINDS]
        # A refused one is tried anyway: perhaps only the users that were asked for are locked.
        granted = {feature.name for feature in report.granted} | report.refused
        missing = {feature.name for feature in report.missing}
        no_users = "users" not in granted and (mailboxes or onedrives) is not None
        if no_users:
            kinds = " and ".join(
                name
                for name, config in (("mailboxes", mailboxes), ("OneDrives", onedrives))
                if config
            )
            problem = (
                f"finding {kinds} needs the feature 'users' (OPV_FEATURES) and the permission "
                f"{FEATURES['users'].permission}"
            )
            if SHAREPOINT not in granted:
                lacking = "users" in missing
                raise MissingPermission(problem) if lacking else ConfigError(problem)
            print(f"WARNING: {kinds} are skipped: {problem}")
            recorder.message("warning", f"{kinds} are skipped: {problem}")
        wanted = {*KINDS, SHAREPOINT, ONEDRIVE} - report.refused
        skipped = [feature for feature in report.missing if feature.name in wanted]
        for feature in skipped:
            text = f"{feature.name} is skipped: {feature.permission} is not granted"
            print(f"WARNING: {text}")
            recorder.message("warning", text)
        if not features or no_users:
            mailboxes = None
        if SHAREPOINT not in granted:
            sites = None
        if ONEDRIVE not in granted or no_users:
            onedrives = None
        for feature in report.missing:
            if feature.name in report.refused:
                text = (
                    f"Microsoft refuses access to OneDrive; {feature.permission} is needed. Run "
                    "the script from Settings > Microsoft 365 again with -ClientId"
                )
                print(f"WARNING: {text}")
                recorder.message("warning", text)
        if not mailboxes and not sites and not onedrives:
            problem = "nothing to back up: check OPV_FEATURES and run 'opv check'"
            raise MissingPermission(problem) if skipped else ConfigError(problem)
        started = True
        with archive:
            incomplete = {"mailbox" for feature in skipped if feature.name in KINDS}
            result = back_up(
                connect(tokens),
                archive,
                mailboxes,
                features,
                sites,
                recorder,
                incomplete,
                onedrives,
            )
            _record_archive(recorder, archive)
    except (ConfigError, AuthError, GraphError, ArchiveError, OSError, sqlite3.Error) as error:
        print(f"ERROR: {describe_error(error)}", file=sys.stderr)
        if started:
            print("The backup stopped. The next backup continues from here.", file=sys.stderr)
        outcome = "busy" if isinstance(error, ArchiveLocked) else "failed"
        text = reason(error) if isinstance(error, GraphError) else describe_error(error)
        cause = None if outcome == "busy" else cause_of(error)
        return _End(EXIT_FAILED, outcome, "; ".join(text.splitlines()), cause)
    except KeyboardInterrupt as error:
        return _interrupted(error)
    print_result(result)
    _record_messages(recorder, result)
    problems = [f"{result.run.errors} errors"] if result.run.errors else []
    problems += [f"{feature.name} skipped" for feature in skipped]
    problems += [f"{kinds} skipped"] if no_users else []
    problems += ["the work after the run failed"] if result.run.problem else []
    if problems:
        lacks_users = no_users and "users" in missing
        cause = PERMISSION if skipped or lacks_users or report.refused else None
        end = _End(EXIT_PROBLEM, "problem", ", ".join(problems), cause)
    else:
        end = _End(EXIT_OK, "ok")
    end.archive, end.run_id = archive, result.run.run_id
    return end


def _expiry(config: ConnectionConfig) -> datetime | None:
    try:
        return load_certificate(config.cert_file).expires
    except AuthError:
        return None  # signing in reports it


def _record_archive(recorder: Recorder, archive: Archive) -> None:
    """Record what the index knows. The run is complete, so this must not fail."""
    try:
        recorder.sample("backup", archive_size=archive.content_size())
        recorder.import_runs(archive.finished_runs(), lambda: archive.run_totals(ITEM_KINDS))
    except sqlite3.Error as error:
        log.warning("the size of the archive is not recorded: %s", error)


def _record_messages(recorder: Recorder, result: BackupResult) -> None:
    for problem in result.problems:
        recorder.message("error", problem.partition(": HTTP ")[0])
    parts = [(box.address, box.reasons) for box in result.mailboxes or []]
    parts += [(site.name, site.reasons) for site in result.sites or []]
    parts += [(f"OneDrive {user.name}", user.reasons) for user in result.onedrives or []]
    for name, reasons in parts:
        for text, count in sorted(reasons.items()):
            recorder.message("error", f"{name}: {count} × {text}")
    if result.run.problem:
        recorder.message("error", result.run.problem)
    for note in result.notes:
        recorder.message("note", note)


def _save_history(recorder: Recorder, archive: Archive, run_id: str) -> None:
    """Copy the history to the archive's disk. Only a warning if that is not possible."""
    if recorder.folder is None:
        return
    copy = recorder.folder / "copy.tmp"
    try:
        copy.unlink(missing_ok=True)
        if recorder.export(copy):
            archive.save_history(copy, run_id)
    except (ArchiveError, OSError) as error:
        text = f"the history was not copied to the archive: {describe_error(error)}"
        log.warning("%s", text)
        recorder.message("warning", text)
    finally:
        with suppress(OSError):
            copy.unlink(missing_ok=True)


def _sign_in(
    connection: ConnectionConfig, recorder: Recorder, env: Mapping[str, str]
) -> tuple[TokenSource, PermissionReport]:
    """Sign in, trying again if Microsoft 365 cannot be reached, and record how it went."""

    def attempt() -> tuple[TokenSource, PermissionReport]:
        tokens = sign_in(connection)
        roles = token_roles(tokens.get_token())
        refused = find_refused(
            lambda: connect(tokens), connection.features, roles, lambda: load_onedrive_config(env)
        )
        return tokens, check_permissions(connection.features, roles, refused)

    try:
        tokens, report = with_patience(attempt)
    except AuthError as error:
        recorder.sign_in("backup", cause_of(error))
        raise
    recorder.sign_in("backup", PERMISSION if report.missing else None)
    recorder.sample("backup", permissions=report)
    return tokens, report


def sign_in(config: ConnectionConfig) -> TokenSource:
    """Return the source of access tokens."""
    certificate = load_certificate(config.cert_file)
    return CertificateTokenSource(config.tenant_id, config.client_id, certificate, config.key_file)


def connect(tokens: TokenSource) -> GraphClient:
    """Return the client for Microsoft Graph."""
    return GraphClient(tokens)


def print_result(result: BackupResult) -> None:
    """Print one line per mailbox, site and OneDrive; never names or subjects of items."""
    print(f"\nRun {result.run.run_id} (UTC)\n")
    if result.mailboxes is not None:
        _print_table(
            "Mailbox",
            ("items", "bytes", "added", "changed", "deleted", "errors"),
            [(box.address, [*_numbers(box.summary), box.errors]) for box in result.mailboxes],
        )
    for title, sites in (("Site", result.sites), ("OneDrive", result.onedrives)):
        if sites is None:
            continue
        _print_table(
            title,
            (
                *("items", "bytes", "added", "changed", "deleted"),
                *("not verified", "OneNote parts", "no content", "errors"),
            ),
            [
                (
                    site.name,
                    [
                        *_numbers(site.summary),
                        site.summary.unverified,
                        site.summary.unhashed,
                        site.summary.placeholders,
                        site.errors,
                    ],
                )
                for site in sites
            ],
        )
    _explain([*(result.sites or []), *(result.onedrives or [])])
    for problem in result.problems:
        print(f"ERROR: {problem}")
    for note in result.notes:
        print(f"NOTE: {note}")
    if result.run.problem:
        print(f"ERROR: {result.run.problem}")
    if result.run.errors:
        print(f"Finished with {result.run.errors} errors; see the log above.")


def _explain(sites: list[SiteResult]) -> None:
    """Say what the special columns mean, only when this run found new items of that sort."""
    if unverified := sum(site.summary.new_unverified for site in sites):
        print(
            f"NOTE: {unverified} new in 'not verified': stored, but a hash from SharePoint could "
            "not confirm the content"
        )
    if unhashed := sum(site.summary.new_unhashed for site in sites):
        print(
            f"NOTE: {unhashed} new in 'OneNote parts': files of OneNote notebooks. They are "
            "stored like all others; SharePoint only reports no hash to compare them with"
        )
    if placeholders := sum(site.summary.new_placeholders for site in sites):
        print(
            f"NOTE: {placeholders} new in 'no content': items such as OneNote notebooks or "
            "shortcuts have nothing to download; a description is stored"
        )


def _print_table(title: str, columns: tuple[str, ...], rows: list[tuple[str, list[int]]]) -> None:
    if len(rows) != 1:
        rows = [*rows, ("Total", [sum(row[n] for _, row in rows) for n in range(len(columns))])]
    names = max(len(title), *(len(name) for name, _ in rows))
    print(f"{title:<{names}}" + "".join(f"{column:>16}" for column in columns))
    for name, numbers in rows:
        print(f"{name:<{names}}" + "".join(f"{number:>16,}" for number in numbers))
    print()


def _numbers(summary: ScopeSummary) -> list[int]:
    return [summary.items, summary.size, summary.added, summary.changed, summary.deleted]
