"""Calendars: one ``.json`` and one derived ``.ics`` per event or series."""

import hashlib
import logging
from io import BytesIO
from itertools import batched
from typing import Any

from onpremvault.graph.client import GraphError
from onpremvault.mail.ics import to_ics
from onpremvault.mail.job import HEADERS, Listing, MailboxJob, without_annotations
from onpremvault.mail.text import clean, file_name, folder_path, parse_time, url_id
from onpremvault.storage import Item

log = logging.getLogger(__name__)

PAGE = 50
ICS_VERSION = "ics1"  # change it when the conversion changes

# Changed occurrences come only with the fields that are asked for.
EVENT_FIELDS = (
    "allowNewTimeProposals,attendees,body,bodyPreview,categories,changeKey,createdDateTime,end,"
    "hasAttachments,hideAttendees,iCalUId,importance,isAllDay,isCancelled,isDraft,"
    "isOnlineMeeting,isOrganizer,isReminderOn,lastModifiedDateTime,location,locations,"
    "occurrenceId,onlineMeeting,onlineMeetingProvider,onlineMeetingUrl,organizer,"
    "originalEndTimeZone,originalStart,originalStartTimeZone,recurrence,"
    "reminderMinutesBeforeStart,responseRequested,responseStatus,sensitivity,seriesMasterId,"
    "showAs,start,subject,type,webLink"
)


def back_up_calendars(job: MailboxJob) -> None:
    """List all events in every run; only new and changed ones are stored."""
    calendars = list(job.collection("/calendars", {"$top": "100"}))
    listings = []
    succeeded = True
    for calendar in calendars:
        scope = f"calendar:{job.mailbox.user_id}:{calendar['id']}"
        path = folder_path("pim", job.mailbox.address, "calendar", clean(calendar.get("name")))
        try:
            events = job.collection(
                f"/calendars/{url_id(calendar['id'])}/events", {"$top": str(PAGE)}
            )
            for page in batched(events, PAGE, strict=False):
                found = [_Event(job, scope, path, event) for event in page]
                list(job.downloads.map(_Event.store, found))
            listings.append(Listing(scope, complete=True))
        except GraphError as error:
            owner = clean((calendar.get("owner") or {}).get("address")).lower()
            if owner and owner not in job.mailbox.names:
                # Backed up with its owner's mailbox; what was stored of it here is kept.
                log.info("%s: skipped, a calendar of another mailbox: %s", scope, error)
                continue
            job.error(scope, error)
            succeeded = False
    job.finish(
        "calendar",
        listings,
        {calendar["id"] for calendar in calendars},
        succeeded=succeeded,
        path_of=lambda calendar_id: f"/calendars/{url_id(calendar_id)}",
        derived="calendar-ics",
    )


class _Event:
    def __init__(self, job: MailboxJob, scope: str, folder: str, event: dict[str, Any]) -> None:
        self._job = job
        self._event = without_annotations(event)
        self._key = f"calendar:{job.mailbox.user_id}:{event['id']}"
        self._derived_key = self._key.replace("calendar:", "calendar-ics:", 1)
        self._scope = scope
        self._folder = folder

    def store(self) -> None:
        event = self._event
        if event.get("type") in ("occurrence", "exception"):
            return  # part of its series
        try:
            version = event["changeKey"]
            if event.get("type") == "seriesMaster":
                version += "|" + self._add_occurrences()
            start = parse_time(event["start"]["dateTime"])
            path = f"{self._folder}/{file_name(start, event.get('subject'), self._key, '')}"
            modified = parse_time(event.get("lastModifiedDateTime"))
            original = Item(self._key, self._scope, "calendar", f"{path}.json", modified, version)
            derived = Item(
                self._derived_key,
                self._scope.replace("calendar:", "calendar-ics:", 1),
                "calendar-ics",
                f"{path}.ics",
                modified,
                f"{version}/{ICS_VERSION}",
            )
            missing = self._job.reuse([original, derived])
            if original in missing:
                for part in (event, *event.get("exceptionOccurrences", [])):
                    if part.get("hasAttachments"):
                        part["attachments"] = self._attachments(part["id"])
        except GraphError as error:
            self._fail(self._key, error)
            return
        if original in missing:
            self._job.put_json(original, event)
        if derived in missing:
            try:
                content = to_ics(event)
            except (KeyError, ValueError, TypeError, AttributeError) as error:
                # The original is stored; only the conversion did not work.
                self._fail(self._derived_key, f"cannot write .ics: {type(error).__name__}")
                return
            self._job.put(derived, BytesIO(content))

    def _add_occurrences(self) -> str:
        """Add changed and cancelled occurrences to a series; return what identifies them.

        They are asked for in every run, because Microsoft does not say that the series gets
        a new ``changeKey`` when only an occurrence changes.
        """
        details = self._job.get(
            f"/events/{url_id(self._event['id'])}",
            {
                "$select": f"{EVENT_FIELDS},exceptionOccurrences,cancelledOccurrences",
                "$expand": "exceptionOccurrences",
            },
        )
        changed = list(details.get("exceptionOccurrences") or [])
        if more := details.get("exceptionOccurrences@odata.nextLink"):
            changed += self._job.client.iter_items(more, headers=HEADERS)
        changed = sorted(without_annotations(changed), key=lambda occurrence: occurrence["id"])
        cancelled = sorted(details.get("cancelledOccurrences") or [])
        self._event["exceptionOccurrences"] = changed
        self._event["cancelledOccurrences"] = cancelled
        parts = [f"{item['id']} {item.get('changeKey')}" for item in changed] + cancelled
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]

    def _attachments(self, event_id: str) -> list[dict[str, Any]]:
        attachments = self._job.collection(f"/events/{url_id(event_id)}/attachments")
        return [without_annotations(attachment) for attachment in attachments]

    def _fail(self, key: str, message: object) -> None:
        """Record one error and keep the stored state of both files."""
        self._job.error(key, message)
        for each in {self._key, self._derived_key} - {key}:
            self._job.keep(each)
