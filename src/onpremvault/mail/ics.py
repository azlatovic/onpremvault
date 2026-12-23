"""Events as iCalendar (RFC 5545), derived from Graph's JSON.

Graph describes a series by its first occurrence, a pattern, the changed occurrences and the
cancelled ones. That becomes one ``VEVENT`` with ``RRULE`` and ``EXDATE``, followed by one per
changed occurrence.
"""

import re
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from html.parser import HTMLParser
from typing import Any
from zoneinfo import ZoneInfo

from icalendar import Alarm, Calendar, Event, Timezone, vCalAddress, vRecur, vText
from icalendar.timezone.windows_to_olson import WINDOWS_TO_OLSON

from onpremvault.mail.text import clean, parse_time

Json = dict[str, Any]

_DAYS = {
    "sunday": "SU",
    "monday": "MO",
    "tuesday": "TU",
    "wednesday": "WE",
    "thursday": "TH",
    "friday": "FR",
    "saturday": "SA",
}
_POSITIONS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "last": -1}
_ANSWERS = {
    "accepted": "ACCEPTED",
    "organizer": "ACCEPTED",
    "tentativelyaccepted": "TENTATIVE",
    "declined": "DECLINED",
}
_CLASSES = {"personal": "PRIVATE", "private": "PRIVATE", "confidential": "CONFIDENTIAL"}
_ZONE_FIRST, _ZONE_LAST = date(1970, 1, 1), date(2050, 1, 1)


def to_ics(event: Json) -> bytes:
    """Write one event or a whole series."""
    calendar = Calendar()
    calendar.add("prodid", "-//OnPremVault//EN")
    calendar.add("version", "2.0")
    recurrence = event.get("recurrence") if event.get("type") != "occurrence" else None
    # Single events are written in UTC. A series needs its zone: its time of day must stay the
    # same when daylight saving time begins or ends.
    zone = find_zone(event.get("originalStartTimeZone")) if recurrence else None
    if zone and not event.get("isAllDay"):
        calendar.add_component(_timezone(zone.key))

    master = _event(event, event, zone)
    if recurrence:
        master.add("rrule", _rule(recurrence, event, zone))
        for cancelled in event.get("cancelledOccurrences") or []:
            if day := _occurrence_day(cancelled):
                master.add("exdate", _on_day(event, day, zone))
    calendar.add_component(master)
    for changed in event.get("exceptionOccurrences") or []:
        occurrence = _event(changed, event, zone)
        day = _occurrence_day(changed.get("occurrenceId"))
        if changed.get("originalStart") and not event.get("isAllDay"):
            original = parse_time(changed["originalStart"])
            occurrence.add("recurrence-id", original.astimezone(zone) if zone else original)
        elif day:
            occurrence.add("recurrence-id", _on_day(event, day, zone))
        else:
            continue  # without the original time it would replace the whole series
        calendar.add_component(occurrence)
    return calendar.to_ical()


def find_zone(name: Any) -> ZoneInfo | None:  # noqa: ANN401
    """Find a time zone by its Windows or IANA name; None means UTC or unknown."""
    name = clean(name)
    if name.upper() in ("", "UTC", "TZONE://MICROSOFT/UTC"):
        return None
    try:
        return ZoneInfo(WINDOWS_TO_OLSON.get(name, name))
    except (KeyError, ValueError, OSError):
        return None


@lru_cache
def _timezone(key: str) -> Timezone:
    return Timezone.from_tzid(key, first_date=_ZONE_FIRST, last_date=_ZONE_LAST)


def _event(event: Json, master: Json, zone: ZoneInfo | None) -> Event:
    result = Event()
    result.add("uid", clean(master.get("iCalUId") or master["id"]))
    # The time of the last change and not of the export, so that the same event gives the
    # same file.
    modified = parse_time(event.get("lastModifiedDateTime"))
    result.add("dtstamp", modified)
    result.add("last-modified", modified)
    if created := event.get("createdDateTime"):
        result.add("created", parse_time(created))
    result.add("dtstart", _moment(event, "start", zone))
    result.add("dtend", _moment(event, "end", zone))
    result.add("summary", clean(event.get("subject")))

    body = event.get("body") or {}
    content = clean(body.get("content"))
    if content and str(body.get("contentType")).lower() == "html":
        result.add("x-alt-desc", vText(content), parameters={"FMTTYPE": "text/html"})
        content = _html_to_text(content)
    if content.strip():
        result.add("description", content.strip())
    if location := clean((event.get("location") or {}).get("displayName")):
        result.add("location", location)
    if link := (event.get("onlineMeeting") or {}).get("joinUrl") or event.get("onlineMeetingUrl"):
        result.add("url", clean(link))
    if categories := [clean(category) for category in event.get("categories") or []]:
        result.add("categories", categories)

    result.add("status", _status(event))
    result.add("transp", "TRANSPARENT" if event.get("showAs") == "free" else "OPAQUE")
    if sensitivity := _CLASSES.get(str(event.get("sensitivity")).lower()):
        result.add("class", sensitivity)
    if priority := {"high": 1, "low": 9}.get(str(event.get("importance")).lower()):
        result.add("priority", priority)
    if organizer := _person((event.get("organizer") or {}).get("emailAddress")):
        result.add("organizer", organizer)
    for attendee in event.get("attendees") or []:
        if person := _person(attendee.get("emailAddress")):
            answer = str((attendee.get("status") or {}).get("response")).lower()
            person.params["PARTSTAT"] = _ANSWERS.get(answer, "NEEDS-ACTION")
            kind = str(attendee.get("type")).lower()
            person.params["ROLE"] = "OPT-PARTICIPANT" if kind == "optional" else "REQ-PARTICIPANT"
            if kind == "resource":
                person.params["CUTYPE"] = "RESOURCE"
            result.add("attendee", person)
    if event.get("isReminderOn"):
        alarm = Alarm()
        alarm.add("action", "DISPLAY")
        alarm.add("description", "Reminder")
        alarm.add("trigger", -timedelta(minutes=int(event.get("reminderMinutesBeforeStart") or 0)))
        result.add_component(alarm)
    return result


def _moment(event: Json, name: str, zone: ZoneInfo | None) -> datetime | date:
    value = event[name]
    if event.get("isAllDay"):
        return date.fromisoformat(value["dateTime"][:10])
    when = datetime.fromisoformat(value["dateTime"])
    if when.tzinfo is None:
        when = when.replace(tzinfo=find_zone(value.get("timeZone")) or UTC)
    return when.astimezone(zone or UTC)


def _on_day(event: Json, day: date, zone: ZoneInfo | None) -> datetime | date:
    """Return the start that the occurrence on a day has by the pattern."""
    start = _moment(event, "start", zone)
    if not isinstance(start, datetime):
        return day
    return datetime.combine(day, start.time(), start.tzinfo)


def _occurrence_day(occurrence_id: Any) -> date | None:  # noqa: ANN401
    """Read the day from an ID such as ``OID.<series>.2026-05-21``."""
    match = re.search(r"\.(\d{4}-\d{2}-\d{2})$", str(occurrence_id))
    return date.fromisoformat(match[1]) if match else None


def _rule(recurrence: Json, event: Json, zone: ZoneInfo | None) -> vRecur:
    pattern, limits = recurrence["pattern"], recurrence["range"]
    kind = pattern["type"].lower()
    frequency = {"daily": "DAILY", "weekly": "WEEKLY"}.get(
        kind, "YEARLY" if kind.endswith("yearly") else "MONTHLY"
    )
    rule: Json = {"FREQ": frequency, "INTERVAL": pattern.get("interval") or 1}
    days = [_DAYS[day.lower()] for day in pattern.get("daysOfWeek") or []]
    if kind == "weekly":
        rule["BYDAY"] = days
        rule["WKST"] = _DAYS[(pattern.get("firstDayOfWeek") or "sunday").lower()]
    elif kind.startswith("relative"):
        # Several days mean the first (or second, ...) day that is any of them.
        rule["BYDAY"] = days
        rule["BYSETPOS"] = _POSITIONS[(pattern.get("index") or "first").lower()]
    elif kind.startswith("absolute"):
        day = pattern["dayOfMonth"]
        if day > 28:  # Exchange uses the last day of shorter months, RRULE would skip them
            rule["BYMONTHDAY"] = list(range(28, day + 1))
            rule["BYSETPOS"] = -1
        else:
            rule["BYMONTHDAY"] = day
    if frequency == "YEARLY":
        rule["BYMONTH"] = pattern["month"]

    if limits["type"].lower() == "numbered":
        rule["COUNT"] = limits["numberOfOccurrences"]
    elif limits["type"].lower() == "enddate":
        last = date.fromisoformat(limits["endDate"][:10])
        if event.get("isAllDay"):
            rule["UNTIL"] = last
        else:
            end = datetime.combine(last, time(23, 59, 59), zone or UTC)
            rule["UNTIL"] = end.astimezone(UTC)
    return vRecur(rule)


def _status(event: Json) -> str:
    if event.get("isCancelled"):
        return "CANCELLED"
    return "TENTATIVE" if event.get("showAs") == "tentative" else "CONFIRMED"


def _person(address: Json | None) -> vCalAddress | None:
    if not address or not address.get("address"):
        return None
    person = vCalAddress(f"mailto:{clean(address['address'])}")
    if name := clean(address.get("name")).replace('"', "'"):
        person.params["CN"] = name
    return person


class _TextOnly(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in ("style", "script", "title"):
            self._hidden += 1
        elif tag in ("br", "p", "div", "tr", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("style", "script", "title"):
            self._hidden = max(0, self._hidden - 1)

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.parts.append(re.sub(r"\s+", " ", data))


def _html_to_text(html: str) -> str:
    parser = _TextOnly()
    parser.feed(html)
    parser.close()
    lines = [line.strip() for line in "".join(parser.parts).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
