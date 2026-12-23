"""Events as iCalendar, read back with the library."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from icalendar import Calendar

from onpremvault.mail.ics import find_zone, to_ics

ZAGREB = "Central European Standard Time"


def event(**values: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "id": "e1",
        "iCalUId": "uid-1",
        "type": "singleInstance",
        "subject": "Sastanak, šljive; čaj",
        "start": {"dateTime": "2026-03-02T08:00:00.0000000", "timeZone": "UTC"},
        "end": {"dateTime": "2026-03-02T09:30:00.0000000", "timeZone": "UTC"},
        "originalStartTimeZone": ZAGREB,
        "lastModifiedDateTime": "2026-01-02T03:04:05Z",
        **values,
    }


def series(pattern: dict[str, Any], limits: dict[str, Any] | None = None, **values: Any) -> Any:  # noqa: ANN401
    recurrence = {"pattern": {"interval": 1, **pattern}, "range": limits or {"type": "noEnd"}}
    return event(type="seriesMaster", recurrence=recurrence, **values)


def read(value: dict[str, Any]) -> tuple[Calendar, list[Any]]:
    content = to_ics(value)
    assert content == to_ics(value)
    assert all(len(line) <= 75 for line in content.split(b"\r\n"))
    calendar = Calendar.from_ical(content)
    return calendar, calendar.walk("VEVENT")


def rule(value: dict[str, Any]) -> str:
    return read(value)[1][0]["RRULE"].to_ical().decode()


def test_single_event() -> None:
    value = event(
        body={
            "contentType": "html",
            "content": "<style>x{}</style><p>Prvi&nbsp;red</p><p>Drugi &lt;red&gt;</p>",
        },
        location={"displayName": "Dvorana 1"},
        organizer={"emailAddress": {"name": 'Ana "A" Anić', "address": "ana@example.com"}},
        attendees=[
            {
                "type": "optional",
                "status": {"response": "tentativelyAccepted"},
                "emailAddress": {"name": "Biro", "address": "biro@example.com"},
            },
            {"type": "resource", "emailAddress": {"address": "room@example.com"}},
            {"type": "required", "emailAddress": {"name": "No address"}},
        ],
        categories=["Crveno", "A,B"],
        isReminderOn=True,
        reminderMinutesBeforeStart=15,
        sensitivity="private",
        importance="high",
        showAs="free",
        onlineMeeting={"joinUrl": "https://teams.example.com/1"},
    )
    calendar, [found] = read(value)

    assert calendar.walk("VTIMEZONE") == []
    assert found["UID"] == "uid-1"
    assert found["SUMMARY"] == "Sastanak, šljive; čaj"
    assert found["DTSTART"].dt == datetime(2026, 3, 2, 8, tzinfo=UTC)
    assert found["DTEND"].dt == datetime(2026, 3, 2, 9, 30, tzinfo=UTC)
    assert found["DTSTAMP"].dt == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert found["DESCRIPTION"].replace("\xa0", " ").split() == "Prvi red Drugi <red>".split()
    assert found["X-ALT-DESC"].params["FMTTYPE"] == "text/html"
    assert found["LOCATION"] == "Dvorana 1"
    assert (found["CLASS"], found["PRIORITY"], found["TRANSP"]) == ("PRIVATE", 1, "TRANSPARENT")
    assert found["URL"] == "https://teams.example.com/1"
    assert found["ORGANIZER"].params["CN"] == "Ana 'A' Anić"
    optional, room = found["ATTENDEE"]
    assert optional.params["PARTSTAT"] == "TENTATIVE"
    assert optional.params["ROLE"] == "OPT-PARTICIPANT"
    assert room.params["CUTYPE"] == "RESOURCE"
    [alarm] = found.walk("VALARM")
    assert alarm["TRIGGER"].dt == timedelta(minutes=-15)


def test_all_day_event() -> None:
    value = event(
        isAllDay=True,
        start={"dateTime": "2026-03-02T00:00:00.0000000", "timeZone": "UTC"},
        end={"dateTime": "2026-03-04T00:00:00.0000000", "timeZone": "UTC"},
    )
    _, [found] = read(value)
    assert (found["DTSTART"].dt, found["DTEND"].dt) == (date(2026, 3, 2), date(2026, 3, 4))


def test_minimal_event() -> None:
    value = {name: event()[name] for name in ("id", "start", "end")}
    _, [found] = read({**value, "subject": None, "attendees": None, "body": None})
    assert found["UID"] == "e1"
    assert found["STATUS"] == "CONFIRMED"


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ({"type": "daily", "interval": 3}, "FREQ=DAILY;INTERVAL=3"),
        (
            {"type": "weekly", "daysOfWeek": ["monday", "friday"], "firstDayOfWeek": "monday"},
            "FREQ=WEEKLY;INTERVAL=1;BYDAY=MO,FR;WKST=MO",
        ),
        ({"type": "absoluteMonthly", "dayOfMonth": 15}, "FREQ=MONTHLY;INTERVAL=1;BYMONTHDAY=15"),
        (
            {"type": "absoluteMonthly", "dayOfMonth": 30},
            "FREQ=MONTHLY;INTERVAL=1;BYMONTHDAY=28,29,30;BYSETPOS=-1",
        ),
        (
            {"type": "relativeMonthly", "daysOfWeek": ["thursday"], "index": "second"},
            "FREQ=MONTHLY;INTERVAL=1;BYDAY=TH;BYSETPOS=2",
        ),
        (
            {"type": "absoluteYearly", "dayOfMonth": 2, "month": 3},
            "FREQ=YEARLY;INTERVAL=1;BYMONTHDAY=2;BYMONTH=3",
        ),
        (
            {
                "type": "relativeYearly",
                "daysOfWeek": ["monday", "tuesday"],
                "index": "last",
                "month": 11,
            },
            "FREQ=YEARLY;INTERVAL=1;BYDAY=MO,TU;BYMONTH=11;BYSETPOS=-1",
        ),
    ],
)
def test_patterns(pattern: dict[str, Any], expected: str) -> None:
    assert set(rule(series(pattern)).split(";")) == set(expected.split(";"))


def test_ends_of_a_series() -> None:
    daily = {"type": "daily"}
    assert "COUNT=5" in rule(series(daily, {"type": "numbered", "numberOfOccurrences": 5}))
    until = {"type": "endDate", "endDate": "2026-07-01"}
    assert "UNTIL=20260701T215959Z" in rule(series(daily, until))  # summer time in Zagreb
    assert "UNTIL=20260701" in rule(series(daily, until, isAllDay=True)).split(";")


def test_series_with_changed_and_cancelled_occurrences() -> None:
    changed = event(
        type="exception",
        subject="Later",
        start={"dateTime": "2026-04-06T10:00:00", "timeZone": "UTC"},
        end={"dateTime": "2026-04-06T11:00:00", "timeZone": "UTC"},
        originalStart="2026-04-06T07:00:00Z",
        occurrenceId="OID.e1.2026-04-06",
        iCalUId="different",
    )
    value = series(
        {"type": "weekly", "daysOfWeek": ["monday"]},
        exceptionOccurrences=[changed, event(type="exception")],
        cancelledOccurrences=["OID.e1.2026-03-30", "OID.e1.2026-04-13"],
    )
    calendar, [master, occurrence] = read(value)

    [zone] = calendar.walk("VTIMEZONE")
    assert zone["TZID"] == master["DTSTART"].params["TZID"]
    assert master["DTSTART"].dt.replace(tzinfo=None) == datetime(2026, 3, 2, 9)
    excluded = [entry.dt.replace(tzinfo=None) for each in master["EXDATE"] for entry in each.dts]
    assert excluded == [datetime(2026, 3, 30, 9), datetime(2026, 4, 13, 9)]
    assert occurrence["UID"] == "uid-1"
    assert occurrence["SUMMARY"] == "Later"
    # 07:00 UTC in summer is the same 9 o'clock in Zagreb as 08:00 UTC in winter.
    assert occurrence["RECURRENCE-ID"].dt.replace(tzinfo=None) == datetime(2026, 4, 6, 9)
    assert occurrence["DTSTART"].dt.replace(tzinfo=None) == datetime(2026, 4, 6, 12)
    assert "RRULE" not in occurrence


def test_all_day_series() -> None:
    changed = event(
        isAllDay=True, occurrenceId="OID.e1.2026-03-09", originalStart="2026-03-08T23:00:00Z"
    )
    value = series(
        {"type": "weekly", "daysOfWeek": ["monday"]},
        isAllDay=True,
        exceptionOccurrences=[changed],
        cancelledOccurrences=["OID.e1.2026-03-16"],
    )
    calendar, [master, occurrence] = read(value)
    assert calendar.walk("VTIMEZONE") == []
    assert master["EXDATE"].dts[0].dt == date(2026, 3, 16)
    assert occurrence["RECURRENCE-ID"].dt == date(2026, 3, 9)


def test_time_zones() -> None:
    assert find_zone("Pacific Standard Time").key == "America/Los_Angeles"  # type: ignore[union-attr]
    assert find_zone("Europe/Zagreb").key == "Europe/Zagreb"  # type: ignore[union-attr]
    for name in ("UTC", "tzone://Microsoft/Utc", "tzone://Microsoft/Custom", "../x", "", None):
        assert find_zone(name) is None
    value = series({"type": "daily"}, originalStartTimeZone="tzone://Microsoft/Custom")
    assert read(value)[1][0]["DTSTART"].dt == datetime(2026, 3, 2, 8, tzinfo=UTC)
