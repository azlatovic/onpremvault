"""What the commands have in common."""

import logging
import sys


def show_progress() -> None:
    """Log our own progress to standard error, and only warnings of the libraries."""
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.getLogger("onpremvault").setLevel(logging.INFO)
