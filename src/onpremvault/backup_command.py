"""``opv backup``: one run over all selected mailboxes and SharePoint sites.

Exit codes: 0 success, 1 finished with errors or without a permission, 2 no finished run.
"""

import sqlite3
import sys
from collections.abc import Mapping

from onpremvault.backup import KINDS, BackupResult, SiteResult, back_up
from onpremvault.commands import show_progress
from onpremvault.config import (
    ConfigError,
    ConnectionConfig,
    load_connection_config,
    load_mailbox_config,
    load_site_config,
    load_storage_config,
)
from onpremvault.features import FEATURES
from onpremvault.graph.auth import (
    AuthError,
    CertificateTokenSource,
    TokenSource,
    load_certificate,
    token_roles,
)
from onpremvault.graph.client import GraphClient, GraphError
from onpremvault.graph.permissions import check_permissions
from onpremvault.storage import Archive, ArchiveError, ScopeSummary, describe_error

EXIT_OK = 0
EXIT_PROBLEM = 1
EXIT_FAILED = 2

SHAREPOINT = "sharepoint"


def run_backup(env: Mapping[str, str]) -> int:
    """Back up everything that is configured and print a summary."""
    show_progress()
    started = False
    try:
        connection = load_connection_config(env)
        enabled = {feature.name for feature in connection.features}
        mailboxes = load_mailbox_config(env) if enabled & KINDS.keys() else None
        sites = load_site_config(env) if SHAREPOINT in enabled else None
        storage = load_storage_config(env)
        archive = Archive.open(
            storage.data_dir,
            storage.index_dir,
            guard=storage.guard,
            hardlinks=storage.hardlinks,
            retention=storage.retention,
            settings=env,
        )
        archive.check_and_log()
        tokens = sign_in(connection)
        report = check_permissions(connection.features, token_roles(tokens.get_token()))
        features = [feature.name for feature in report.granted if feature.name in KINDS]
        granted = {feature.name for feature in report.granted}
        no_users = mailboxes is not None and "users" not in granted
        if no_users:
            problem = (
                "finding mailboxes needs the feature 'users' (OPV_FEATURES) and the permission "
                f"{FEATURES['users'].permission}"
            )
            if SHAREPOINT not in granted:
                raise ConfigError(problem)
            print(f"WARNING: mailboxes are skipped: {problem}")
        wanted = {*KINDS, SHAREPOINT}
        skipped = [feature for feature in report.missing if feature.name in wanted]
        for feature in skipped:
            print(f"WARNING: {feature.name} is skipped: {feature.permission} is not granted")
        if not features or no_users:
            mailboxes = None
        if SHAREPOINT not in granted:
            sites = None
        if not mailboxes and not sites:
            raise ConfigError("nothing to back up: check OPV_FEATURES and run 'opv check'")
        started = True
        with archive:
            result = back_up(connect(tokens), archive, mailboxes, features, sites)
    except (ConfigError, AuthError, GraphError, ArchiveError, OSError, sqlite3.Error) as error:
        print(f"ERROR: {describe_error(error)}", file=sys.stderr)
        if started:
            print("The backup stopped. The next backup continues from here.", file=sys.stderr)
        return EXIT_FAILED
    except KeyboardInterrupt:
        print("Interrupted. The next run continues from here.", file=sys.stderr)
        return EXIT_FAILED
    print_result(result)
    incomplete = result.run.errors or result.run.problem or skipped or no_users
    return EXIT_PROBLEM if incomplete else EXIT_OK


def sign_in(config: ConnectionConfig) -> TokenSource:
    """Return the source of access tokens."""
    certificate = load_certificate(config.cert_file)
    return CertificateTokenSource(config.tenant_id, config.client_id, certificate, config.key_file)


def connect(tokens: TokenSource) -> GraphClient:
    """Return the client for Microsoft Graph."""
    return GraphClient(tokens)


def print_result(result: BackupResult) -> None:
    """Print one line per mailbox and site; never names or subjects of items."""
    print(f"\nRun {result.run.run_id} (UTC)\n")
    if result.mailboxes is not None:
        _print_table(
            "Mailbox",
            ("items", "bytes", "added", "changed", "deleted", "errors"),
            [(box.address, [*_numbers(box.summary), box.errors]) for box in result.mailboxes],
        )
    if result.sites is not None:
        _print_table(
            "Site",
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
                for site in result.sites
            ],
        )
        _explain(result.sites)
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
