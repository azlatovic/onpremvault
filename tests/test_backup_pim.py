"""Contacts and calendars from the fake Exchange into a real archive."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from archive_tools import read_changes, read_content
from backup_tools import Setup
from fake_graph import graph_error
from fake_mailbox import FakeMailbox, FakeTenant

DENIED = graph_error(403, "ErrorAccessDenied")


def contact(id: str, name: str, version: int = 1) -> dict[str, Any]:
    return {
        "@odata.etag": f'W/"{version}"',
        "id": id,
        "changeKey": f"{id}-v{version}",
        "displayName": name,
        "lastModifiedDateTime": "2026-01-02T03:04:05Z",
    }


def event(id: str, subject: str, version: int = 1, **values: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "@odata.etag": f'W/"{version}"',
        "id": id,
        "iCalUId": f"uid-{id}",
        "changeKey": f"{id}-v{version}",
        "type": "singleInstance",
        "subject": subject,
        "start": {"dateTime": "2026-03-02T08:00:00.0000000", "timeZone": "UTC"},
        "end": {"dateTime": "2026-03-02T09:00:00.0000000", "timeZone": "UTC"},
        "lastModifiedDateTime": "2026-01-02T03:04:05Z",
        **values,
    }


WEEKLY = {
    "pattern": {"type": "weekly", "interval": 1, "daysOfWeek": ["monday"]},
    "range": {"type": "noEnd"},
}


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    tenant = FakeTenant()
    with tenant.server:
        yield tenant


@pytest.fixture
def ana(tenant: FakeTenant) -> FakeMailbox:
    box = tenant.add_mailbox("u1", "ana@example.com")
    box.contact_folders["f1"] = {"id": "f1", "displayName": "Kupci"}
    box.contact_folders["f2"] = {"id": "f2", "displayName": "Stari/bivši", "parent": "f1"}
    box.contacts = {
        "": {f"c{n}": contact(f"c{n}", f"Osoba {n}") for n in range(4)},
        "f2": {"c9": contact("c9", "Šime")},
    }
    owner = {"owner": {"address": "ana@example.com"}}
    box.calendars = {
        "k1": {"id": "k1", "name": "Kalendar", **owner},
        "k2": {"id": "k2", "name": "Projekti", **owner},
    }
    box.events = {
        "k1": {f"e{n}": event(f"e{n}", f"Sastanak {n}") for n in range(4)},
        "k2": {"s1": event("s1", "Tjedni", type="seriesMaster", recurrence=WEEKLY)},
    }
    box.series["s1"] = {
        "exceptionOccurrences": [],
        "cancelledOccurrences": ["OID.s1.2026-03-09"],
    }
    return box


@pytest.fixture
def setup(tmp_path: Path, tenant: FakeTenant, ana: FakeMailbox) -> Setup:
    setup = Setup(tmp_path, tenant)
    setup.features = ["contacts", "calendar"]
    return setup


def stored_json(setup: Setup, key: str) -> dict[str, Any]:
    return json.loads(read_content(setup.data, setup.manifest()[key]))


def test_first_and_second_run(setup: Setup) -> None:
    result = setup.back_up(added=20)

    paths = setup.paths()
    base = "pim/ana@example.com"
    assert set(paths) == {
        f"{base}/{path}.{extension}"
        for paths, extensions in (
            ([f"contacts/Contacts/Osoba {n}" for n in range(4)], ("json", "vcf")),
            (["contacts/Kupci/Stari_bivši/Šime"], ("json", "vcf")),
            (
                [f"calendar/Kalendar/20260302-080000_Sastanak {n}" for n in range(4)],
                ("json", "ics"),
            ),
            (["calendar/Projekti/20260302-080000_Tjedni"], ("json", "ics")),
        )
        for path in paths
        for extension in extensions
    }
    assert "FN:Šime" in paths[f"{base}/contacts/Kupci/Stari_bivši/Šime.vcf"]
    assert "EXDATE" in paths[f"{base}/calendar/Projekti/20260302-080000_Tjedni.ics"]
    saved = json.loads(paths[f"{base}/contacts/Contacts/Osoba 0.json"])
    assert saved == {
        name: value for name, value in contact("c0", "Osoba 0").items() if name[0] != "@"
    }
    [mailbox] = result.mailboxes
    assert (mailbox.summary.items, mailbox.summary.added) == (10, 10)  # derived files not counted
    assert mailbox.summary.size == sum(len(text.encode()) for text in paths.values())

    setup.back_up()
    setup.check_reindex()


def test_changes_moves_and_deletions(setup: Setup, ana: FakeMailbox) -> None:
    setup.back_up(added=20)
    ana.contacts[""]["c0"] = contact("c0", "Novo ime", 2)
    ana.contacts["f1"] = {"c1": ana.contacts[""].pop("c1")}
    del ana.contacts[""]["c2"]
    ana.events["k1"]["e0"] = event("e0", "Novi termin", 2)
    ana.events["k2"]["e1"] = ana.events["k1"].pop("e1")
    del ana.events["k1"]["e2"]

    result = setup.back_up(changed=8, deleted=4)

    summary = result.mailboxes[0].summary
    assert (summary.changed, summary.deleted) == (4, 2)
    assert "/Kupci/" in setup.manifest()["contact:u1:c1"]["path"]
    assert "/Projekti/" in setup.manifest()["calendar-ics:u1:e1"]["path"]
    setup.back_up()
    setup.check_reindex()


def test_removed_folder_and_calendar(setup: Setup, ana: FakeMailbox) -> None:
    setup.back_up(added=20)
    del ana.contact_folders["f2"], ana.calendars["k2"]
    setup.back_up(deleted=4)
    assert not {"contact:u1:c9", "contact-vcf:u1:c9", "calendar-ics:u1:s1"} & set(setup.manifest())


def test_renamed_calendar(setup: Setup, ana: FakeMailbox) -> None:
    setup.back_up(added=20)
    ana.calendars["k1"]["name"] = "Glavni"
    setup.back_up(changed=8)


def test_default_folder_that_is_also_listed(setup: Setup, ana: FakeMailbox) -> None:
    ana.contact_folders["f0"] = {"id": "f0", "displayName": "Contacts"}
    ana.contacts["f0"] = ana.contacts[""]
    setup.back_up(added=20)
    setup.back_up()


def test_changed_occurrence_of_an_unchanged_series(setup: Setup, ana: FakeMailbox) -> None:
    setup.back_up(added=20)
    changed = event(
        "s1x",
        "Iznimka",
        type="exception",
        occurrenceId="OID.s1.2026-03-16",
        originalStart="2026-03-16T08:00:00Z",
        hasAttachments=True,
    )
    ana.series["s1"]["exceptionOccurrences"] = [changed]
    ana.attachments["s1x"] = [{"id": "a1", "name": "plan.pdf", "contentBytes": "AAAA"}]

    setup.back_up(changed=2)

    saved = stored_json(setup, "calendar:u1:s1")
    [occurrence] = saved["exceptionOccurrences"]
    assert occurrence["subject"] == "Iznimka"
    assert occurrence["attachments"][0]["contentBytes"] == "AAAA"
    assert saved["cancelledOccurrences"] == ["OID.s1.2026-03-09"]
    assert "@odata.etag" not in occurrence
    setup.back_up()


def test_attachments_are_fetched_once(setup: Setup, ana: FakeMailbox, tenant: FakeTenant) -> None:
    ana.events["k1"]["e0"] = event("e0", "S privitkom", hasAttachments=True)
    ana.attachments["e0"] = [{"id": f"a{n}", "contentBytes": "BBBB"} for n in range(5)]
    setup.back_up(added=20)
    assert len(stored_json(setup, "calendar:u1:e0")["attachments"]) == 5
    setup.back_up()
    assert tenant.requests("attachments") == []


@pytest.mark.parametrize(
    "pattern",
    ["contactFolders/f1/childFolders", "contactFolders/f2/contacts", "calendars/k2/events"],
)
def test_failures_delete_nothing(
    setup: Setup, ana: FakeMailbox, tenant: FakeTenant, pattern: str
) -> None:
    setup.back_up(added=20)
    kind = "contacts" if "contact" in pattern else "calendar"
    setup.features = [kind]
    ana.contacts[""].clear()
    ana.events["k1"].clear()
    tenant.failures[pattern] = DENIED
    setup.back_up(errors=1)
    assert len(setup.manifest()) == 20
    tenant.failures.clear()
    setup.back_up(deleted=8)


def test_failed_event_keeps_both_files(setup: Setup, ana: FakeMailbox, tenant: FakeTenant) -> None:
    setup.back_up(added=20)
    ana.events["k2"]["s1"]["changeKey"] = "new"
    del ana.events["k1"]["e0"]
    tenant.failures["events/s1$"] = DENIED
    setup.back_up(deleted=2, errors=1)
    assert {"calendar:u1:s1", "calendar-ics:u1:s1"} <= set(setup.manifest())


def test_event_that_cannot_be_converted(setup: Setup, ana: FakeMailbox) -> None:
    ana.events["k2"]["s1"]["recurrence"] = {"pattern": {"type": "hourly"}}
    setup.back_up(added=19, errors=1)
    assert stored_json(setup, "calendar:u1:s1")["subject"] == "Tjedni"


def test_calendar_of_somebody_else(setup: Setup, ana: FakeMailbox, tenant: FakeTenant) -> None:
    setup.back_up(added=20)
    ana.calendars["k2"]["owner"] = {"address": "biro@example.com"}
    tenant.failures["calendars/k2/events"] = DENIED
    del ana.events["k1"]["e0"]
    setup.back_up(deleted=2)  # no error, and the rest works as usual
    assert "calendar:u1:s1" in setup.manifest()


def test_mail_and_the_rest_do_not_disturb_each_other(
    setup: Setup, ana: FakeMailbox, tenant: FakeTenant
) -> None:
    ana.add_folder("in", "Inbox")
    ana.add("m1", "in")
    setup.features = ["mail", "contacts", "calendar"]
    tenant.failures["/calendars$"] = DENIED
    setup.back_up(added=11, errors=1)
    tenant.failures.clear()
    setup.back_up(added=10)
    ana.delete("m1")
    setup.back_up(deleted=1)
    [line] = read_changes(setup.data, setup.run_id)
    assert line["key"] == "mail:u1:m1"
