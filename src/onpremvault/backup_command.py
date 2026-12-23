"""``opv backup``: one run over all selected mailboxes.

Exit codes: 0 success, 1 finished with errors or without a permission, 2 no finished run.
"""

import sqlite3
import sys
from collections.abc import Mapping

from onpremvault.backup import KINDS, BackupResult, MailboxResult, back_up
from onpremvault.commands import show_progress
from onpremvault.config import (
    ConfigError,
    ConnectionConfig,
    load_connection_config,
    load_mailbox_config,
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


def run_backup(env: Mapping[str, str]) -> int:
    """Back up everything that is configured and print a summary."""
    show_progress()
    started = False
    try:
        connection = load_connection_config(env)
        mailboxes = load_mailbox_config(env)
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
        if FEATURES["users"] not in report.granted:
            raise ConfigError(
                "finding mailboxes needs the feature 'users' (OPV_FEATURES) and the permission "
                f"{FEATURES['users'].permission}"
            )
        skipped = [feature for feature in report.missing if feature.name in KINDS]
        for feature in skipped:
            print(f"WARNING: {feature.name} is skipped: {feature.permission} is not granted")
        if not features:
            raise ConfigError("nothing to back up: check OPV_FEATURES and run 'opv check'")
        started = True
        with archive:
            result = back_up(connect(tokens), archive, mailboxes, features)
    except (ConfigError, AuthError, GraphError, ArchiveError, OSError, sqlite3.Error) as error:
        print(f"ERROR: {describe_error(error)}", file=sys.stderr)
        if started:
            print("The backup stopped. The next backup continues from here.", file=sys.stderr)
        return EXIT_FAILED
    except KeyboardInterrupt:
        print("Interrupted. The next run continues from here.", file=sys.stderr)
        return EXIT_FAILED
    print_result(result)
    return EXIT_PROBLEM if result.run.errors or result.run.problem or skipped else EXIT_OK


def sign_in(config: ConnectionConfig) -> TokenSource:
    """Return the source of access tokens."""
    certificate = load_certificate(config.cert_file)
    return CertificateTokenSource(config.tenant_id, config.client_id, certificate, config.key_file)


def connect(tokens: TokenSource) -> GraphClient:
    """Return the client for Microsoft Graph."""
    return GraphClient(tokens)


def print_result(result: BackupResult) -> None:
    """Print one line per mailbox; never names or subjects of items."""
    columns = ("items", "bytes", "added", "changed", "deleted", "errors")
    rows = [(mailbox.address, _numbers(mailbox)) for mailbox in result.mailboxes]
    if len(rows) != 1:
        rows.append(
            ("Total", [sum(column) for column in zip(*(row[1] for row in rows), strict=True)])
        )
    names = max(len("Mailbox"), *(len(name) for name, _ in rows))
    print(f"\nRun {result.run.run_id} (UTC)\n")
    print(f"{'Mailbox':<{names}}" + "".join(f"{column:>16}" for column in columns))
    for name, numbers in rows:
        print(f"{name:<{names}}" + "".join(f"{number:>16,}" for number in numbers))
    print()
    for problem in result.problems:
        print(f"ERROR: {problem}")
    for note in result.notes:
        print(f"NOTE: {note}")
    if result.run.problem:
        print(f"ERROR: {result.run.problem}")
    if result.run.errors:
        print(f"Finished with {result.run.errors} errors; see the log above.")


def _numbers(mailbox: MailboxResult) -> list[int]:
    summary: ScopeSummary = mailbox.summary
    return [
        summary.items,
        summary.size,
        summary.added,
        summary.changed,
        summary.deleted,
        mailbox.errors,
    ]
