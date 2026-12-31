"""``opv onedrive-sizes``: how much space the OneDrives would need, before they are backed up."""

import sys
from collections.abc import Mapping

from onpremvault.config import ConfigError
from onpremvault.graph.auth import AuthError
from onpremvault.graph.client import GraphError
from onpremvault.graph.connection import connect
from onpremvault.managed import effective_env
from onpremvault.sharepoint.onedrive import measure
from onpremvault.storage.guard import size_text


def run_onedrive_sizes(env: Mapping[str, str]) -> int:
    """Print one line per user, the largest first. Only reads, and works while it is off."""
    try:
        sizes = measure(connect(effective_env(env)))
    except (AuthError, ConfigError, GraphError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    for address, used in sorted(sizes.used.items(), key=lambda each: (-each[1], each[0])):
        print(f"{size_text(used):>12}  {address}")
    print(f"{size_text(sum(sizes.used.values())):>12}  total of {len(sizes.used)} OneDrives")
    print("This is what Microsoft counts as used. It can include old versions of files.")
    if sizes.failed:
        print(f"WARNING: {sizes.failed} OneDrives could not be read; see the log above.")
    return 1 if sizes.failed else 0
