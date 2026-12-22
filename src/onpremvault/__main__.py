"""Allow running the CLI as ``python -m onpremvault``."""

import sys

from onpremvault.cli import main

if __name__ == "__main__":
    sys.exit(main())
