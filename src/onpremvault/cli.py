"""Command line interface (``opv``)."""

import argparse
import os
from collections.abc import Sequence

from onpremvault import __version__
from onpremvault.check import run_check


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level argument parser."""
    parser = argparse.ArgumentParser(
        prog="opv",
        description="Back up a Microsoft 365 tenant to your own disks.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="<command>")
    commands.add_parser(
        "check",
        help="check the certificate, sign-in and Graph permissions",
        description="Check the certificate, sign-in and the Graph permissions that the "
        "enabled features need. Exit code: 0 all good, 1 a permission is missing or the "
        "certificate expires within 30 days, 2 configuration or sign-in error.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return the process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "check":
        return run_check(os.environ)
    parser.print_help()
    return 0
