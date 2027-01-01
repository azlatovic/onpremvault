"""What an export contains, as the page or the command line describes it."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

# What each source is called at the beginning of scopes.
SOURCES = {
    "mail": ("mail", "calendar-ics", "contact-vcf"),
    "sharepoint": ("sp",),
    "onedrive": ("od",),
}
FORMATS = ("zip", "mbox")
EVERYTHING = "everything"
MAX_ENTRIES = 10_000
MAX_LENGTH = 2000


class WrongSelection(ValueError):
    """The selection is not valid. The text is for people and names no folders."""


@dataclass(frozen=True)
class Selection:
    """``owners`` are names of mailboxes, sites or users as in the archive; None means all.

    ``folders`` are paths below the only owner, each with everything below it. ``state`` is the day
    whose end counts; None means everything ever archived. ``received`` are first and last day.
    """

    source: str
    owners: tuple[str, ...] | None
    folders: tuple[str, ...] | None = None
    state: date | None = None
    received: tuple[date | None, date | None] = (None, None)
    pim: bool = False  # also calendars and contacts
    format: str = "zip"

    def to_json(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "owners": None if self.owners is None else list(self.owners),
            "folders": None if self.folders is None else list(self.folders),
            "state": EVERYTHING if self.state is None else self.state.isoformat(),
            "received": [None if day is None else day.isoformat() for day in self.received],
            "pim": self.pim,
            "format": self.format,
        }


def read_selection(data: object) -> Selection:
    """Check the form of a selection. Raises ``WrongSelection``."""
    names = {"source", "owners", "folders", "state", "received", "pim", "format"}
    if not isinstance(data, Mapping) or set(data) != names:
        raise WrongSelection(f"A selection has exactly these fields: {', '.join(sorted(names))}.")
    source, pim, form = data["source"], data["pim"], data["format"]
    if source not in SOURCES or form not in FORMATS or not isinstance(pim, bool):
        raise WrongSelection("The source or the format is not known.")
    owners, folders = _texts(data["owners"]), _texts(data["folders"])
    received = data["received"]
    if not isinstance(received, list) or len(received) != 2:
        raise WrongSelection("The dates are not valid.")
    first, last = (None if day is None else _day(day) for day in received)
    state = None if data["state"] == EVERYTHING else _day(data["state"])
    if owners is not None and not owners:
        raise WrongSelection("Choose at least one mailbox, site or user.")
    if folders is not None and not folders:
        raise WrongSelection("Choose at least one folder, or all.")
    if folders is not None and (owners is None or len(owners) != 1):
        raise WrongSelection("Folders can be chosen only for a single mailbox, site or user.")
    if first and last and first > last:
        raise WrongSelection("The first day is after the last one.")
    if source != "mail" and (pim or first or last or form != "zip" or state is None):
        raise WrongSelection("Files are exported as ZIP, as of a date, and without other filters.")
    return Selection(source, owners, folders, state, (first, last), pim, form)


def _texts(value: object) -> tuple[str, ...] | None:
    if value is None:
        return None
    if (
        not isinstance(value, list)
        or len(value) > MAX_ENTRIES
        or not all(isinstance(each, str) and 0 < len(each) <= MAX_LENGTH for each in value)
    ):
        raise WrongSelection("A list of names is not valid.")
    return tuple(dict.fromkeys(value))


def _day(value: object) -> date:
    try:
        if not isinstance(value, str) or len(value) != len("YYYY-MM-DD"):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        raise WrongSelection("A date is not valid; use YYYY-MM-DD.") from None


def day_start(day: date) -> datetime:
    """Return the first moment of a day in the time zone of this computer."""
    return datetime.combine(day, time.min).astimezone()


def day_end(day: date) -> datetime:
    return datetime.combine(day, time.max).astimezone()
