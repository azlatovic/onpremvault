"""Backup features and the Graph application permission each one needs."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Feature:
    """Something that can be backed up, with the read-only permission it needs."""

    name: str
    description: str
    permission: str
    default: bool = True
    fallback: str | None = None  # another one, if Microsoft refuses the first although granted


FEATURES: dict[str, Feature] = {
    feature.name: feature
    for feature in (
        Feature("mail", "Mail", "Mail.Read"),
        Feature("calendar", "Calendars", "Calendars.Read"),
        Feature("contacts", "Contacts", "Contacts.Read"),
        Feature("users", "List of all mailboxes", "User.Read.All"),
        Feature("sharepoint", "SharePoint", "Sites.Read.All"),
        Feature(
            *("onedrive", "OneDrive", "Sites.Read.All"), default=False, fallback="Files.Read.All"
        ),
        Feature("todo", "To Do tasks", "Tasks.Read.All", default=False),
        Feature("sizing", "Size estimate", "Reports.Read.All", default=False),
    )
}

DEFAULT_FEATURES: tuple[Feature, ...] = tuple(f for f in FEATURES.values() if f.default)
