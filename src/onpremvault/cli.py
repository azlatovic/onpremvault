"""Command line interface (``opv``)."""

import argparse
import os
from collections.abc import Sequence
from pathlib import Path

from onpremvault import __version__
from onpremvault.archive_commands import parse_time, run_gc, run_init, run_reindex, run_view
from onpremvault.backup_command import run_backup
from onpremvault.check import run_check
from onpremvault.export import commands as export_commands
from onpremvault.managed import run_settings


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level argument parser."""
    parser = argparse.ArgumentParser(
        prog="opv",
        description="Back up a Microsoft 365 tenant to your own disks.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="<command>")
    check = commands.add_parser(
        "check",
        help="check Graph permissions and the archive's disk",
        description="Check the certificate, sign-in and the Graph permissions that the "
        "enabled features need, and whether a backup can write to the archive. Exit code: "
        "0 all good, 1 a permission is missing, the certificate expires within 30 days or "
        "space is low, 2 configuration or sign-in error, or a backup cannot write.",
    )
    check.add_argument(
        "--connection",
        action="store_true",
        help="check only Microsoft 365, not the disk; for regular checks by a timer",
    )
    init = commands.add_parser(
        "init",
        help="create an archive in OPV_DATA_DIR",
        description="Create an archive in the empty folder OPV_DATA_DIR and print its ID. The "
        "other commands write only to the archive whose ID is in OPV_ARCHIVE_ID.",
    )
    init.add_argument(
        "--existing", action="store_true", help="give an ID to an archive that has none"
    )
    backup = commands.add_parser(
        "backup",
        help="back up mail, calendars, contacts, SharePoint and OneDrive",
        description="Back up the mailboxes in OPV_MAILBOXES and the sites in OPV_SITES, and "
        "with the feature onedrive also the OneDrives in OPV_ONEDRIVES. "
        "Exit code: 0 all good, 1 finished with errors or a permission is missing, 2 the "
        "backup could not run or was not finished.",
    )
    backup.add_argument(
        "--trigger",
        choices=("manual", "scheduled", "admin"),
        default="manual",
        help="what the history of backups shows as the reason (default: manual). A scheduled "
        "one waits for another one, up to OPV_BACKUP_WAIT_MINUTES (default: 120)",
    )
    settings = commands.add_parser(
        "settings",
        help="show or change what is backed up",
        description="Show the client ID, features, mailboxes, sites and OneDrives, or change them, "
        "for example: opv settings mailboxes=all sites=https://example.sharepoint.com/sites/a. The "
        "new values are stored in OPV_CONFIG_DIR, win over the environment, and are recorded in "
        "the archive. The admin can change the same ones, unless OPV_WORKER_SETTINGS_LOCKED is 1.",
    )
    settings.add_argument("changes", nargs="*", metavar="name=value", help="lists have commas")
    commands.add_parser(
        "onedrive-sizes",
        help="show how large the OneDrives in the tenant are",
        description="Ask Microsoft 365 for the used space of every OneDrive, to judge the disk "
        "space before turning on the feature onedrive. Nothing is changed or downloaded.",
    )
    web = commands.add_parser(
        "web",
        help="show the status page on this computer",
        description="Show the history of backups in a browser, with a button to start one. "
        "Listens only on this computer, unless OPV_WEB_HOST, OPV_WEB_ALLOW and a certificate for "
        "HTTPS are set. The password is set with 'opv web-password'.",
    )
    web.add_argument(
        "--port", type=int, help="port (default: OPV_WEB_PORT, or 8443 with HTTPS and 8080 without)"
    )
    commands.add_parser(
        "worker",
        help="answer the admin (the status page) about this archive",
        description="Serve the API through which 'opv web' shows and starts backups. "
        "Listens only on this computer, unless OPV_WORKER_HOST and OPV_WORKER_ADMIN are set. "
        "Scheduled backups do not need it.",
    )
    commands.add_parser(
        "worker-token",
        help="create a new token for the admin",
        description="Create a new token for the API of this worker and print what the "
        "admin needs for 'opv pair', as JSON. The old token is invalid at once. Use it with a "
        "pipe: opv worker-token | opv pair",
    )
    pair = commands.add_parser(
        "pair",
        help="connect the status page with a worker",
        description="Read the output of 'opv worker-token' from standard input, check the "
        "worker and remember it. The token is stored in OPV_SECRETS_DIR.",
    )
    pair.add_argument("--address", help="address of the worker, if it is not the one in the input")
    unpair = commands.add_parser(
        "unpair",
        help="forget a worker of the status page",
        description="Remove a worker and its token from this admin. The page no longer shows it, "
        "and no mails are sent about it. The worker and its archive are not changed. "
        "'install.sh --remove-worker' on the Proxmox host does this, too.",
    )
    unpair.add_argument("archive_id", help="which worker; 'opv workers' shows the IDs")
    unpair.add_argument(
        "--forget-history", action="store_true", help="also delete the copy of its history here"
    )
    commands.add_parser(
        "workers",
        help="show the workers of the status page",
        description="Ask every worker and show the result. Exit codes: 0 = all answered, 1 = one "
        "did not, 2 = there is none.",
    )
    link = commands.add_parser(
        "script-link",
        help="create a link for the script that prepares a tenant",
        description="Create a link to the PowerShell script that creates the app in Microsoft "
        "Entra or adds the certificate to one, and print its path on the status page. It needs no "
        "login, works once and for one hour.",
    )
    link.add_argument("archive_id", nargs="?", help="which worker; not needed if there is only one")
    commands.add_parser(
        "notify",
        help="send a mail about new and solved problems",
        description="Look for problems with backups, free space and the certificate, and send one "
        "mail for each new or solved one. Meant to run every few minutes. The mail server is set "
        "on the status page. Exit codes: 0 = fine, 1 = the mail could not be sent, 2 = error.",
    )
    commands.add_parser(
        "web-password",
        help="set the password for the status page",
        description="Ask for a new password for the status page and store its hash in "
        "OPV_SECRETS_DIR. Everybody who is logged in must log in again.",
    )
    view = commands.add_parser(
        "view",
        help="build a folder with the archive's state at a date",
        description="Build a folder with everything that existed at a date, from the newest "
        "run at or before it that still has a full manifest.",
    )
    view.add_argument(
        "date", type=parse_time, help="YYYY-MM-DD (end of that day) or YYYY-MM-DDTHH:MM, local time"
    )
    view.add_argument("folder", type=Path, help="new or empty folder")
    commands.add_parser(
        "reindex",
        help="rebuild the index from the archive",
        description="Rebuild the index from the archive and check that all content exists.",
    )
    gc = commands.add_parser(
        "gc",
        help="report content that nothing refers to, or delete it with --delete",
        description="Report files in store/ that no manifest and no change list refers to. "
        "Nothing is deleted without --delete.",
    )
    gc.add_argument(
        "--delete", action="store_true", help="delete the reported files, after a confirmation"
    )
    gc.add_argument("--yes", action="store_true", help="with --delete: do not ask")
    export_commands.add_parsers(commands)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return the process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "check":
        return run_check(os.environ, connection_only=args.connection)
    if args.command == "init":
        return run_init(os.environ, existing=args.existing)
    if args.command == "backup":
        return run_backup(os.environ, args.trigger)
    if args.command == "settings":
        return run_settings(os.environ, args.changes)
    if args.command == "onedrive-sizes":
        from onpremvault.onedrive_command import run_onedrive_sizes

        return run_onedrive_sizes(os.environ)
    if args.command in ("worker", "worker-token"):
        from onpremvault.worker.command import run_worker, run_worker_token

        return (run_worker if args.command == "worker" else run_worker_token)(os.environ)
    if args.command == "pair":
        from onpremvault.admin.command import run_pair

        return run_pair(os.environ, args.address)
    if args.command == "workers":
        from onpremvault.admin.command import run_workers

        return run_workers(os.environ)
    if args.command == "unpair":
        from onpremvault.admin.command import run_unpair

        return run_unpair(os.environ, args.archive_id, history=args.forget_history)
    if args.command == "script-link":
        from onpremvault.admin.command import run_script_link

        return run_script_link(os.environ, args.archive_id)
    if args.command == "web":
        from onpremvault.web.command import run_web  # needs the optional extra "web"

        return run_web(os.environ, args.port)
    if args.command == "notify":
        from onpremvault.notify.command import run_notify

        return run_notify(os.environ)
    if args.command == "web-password":
        from onpremvault.web.password_command import run_web_password

        return run_web_password(os.environ)
    if args.command == "view":
        return run_view(os.environ, args.date, args.folder)
    if args.command in ("export", "export-confirm", "export-job"):
        return export_commands.run(os.environ, args)
    if args.command == "reindex":
        return run_reindex(os.environ)
    if args.command == "gc":
        if args.yes and not args.delete:
            parser.error("--yes needs --delete")
        return run_gc(os.environ, delete=args.delete, yes=args.yes)
    parser.print_help()
    return 0
