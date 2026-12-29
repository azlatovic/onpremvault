"""``opv web-password``: set the password for the status page."""

import sys
from collections.abc import Mapping
from getpass import getpass

from onpremvault.config import ConfigError
from onpremvault.local import secrets_folder
from onpremvault.web.login import Password


def run_web_password(env: Mapping[str, str]) -> int:
    """Ask for the password twice and store its hash. Without a terminal, read one line."""
    try:
        password = Password(secrets_folder(env))
        if sys.stdin.isatty():
            new = getpass("New password for the status page: ")
            if getpass("The same again: ") != new:
                raise ValueError("the two passwords are different")
        else:
            new = sys.stdin.readline().rstrip("\n")
        password.save(new)
    except (ConfigError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except (EOFError, KeyboardInterrupt):
        print("\nNothing was changed.", file=sys.stderr)
        return 2
    print(f"Saved in {password.path}. Everybody who was logged in must log in again.")
    return 0
