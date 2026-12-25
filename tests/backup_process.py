"""``opv backup`` against a fake tenant, as a process of its own. Not a test module."""

import os
import sys

from backup_tools import ALL, RoleTokens

from onpremvault import backup_command
from onpremvault.cli import main
from onpremvault.graph.client import GraphClient

if __name__ == "__main__":
    backup_command.sign_in = lambda config: RoleTokens(*ALL)
    backup_command.connect = lambda tokens: GraphClient(tokens, base_url=os.environ["FAKE_GRAPH"])
    sys.exit(main(sys.argv[1:]))
