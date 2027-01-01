"""What is in an export, and how it is written; see docs/adr/0003."""

import gzip
import hashlib
import json
import mailbox
import random
import re
import subprocess
import zipfile
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from archive_tools import read_tree
from crashing_disk import CrashingDisk, FailingDisk, PowerFailure
from export_tools import USER, Setup, file, mail, steps

from onpremvault.export import build as build_module
from onpremvault.export import job as job_module
from onpremvault.export.build import write_mboxrd
from onpremvault.export.plan import DELETED, list_folders, list_owners
from onpremvault.export.selection import Selection, WrongSelection, read_selection
from onpremvault.storage import ArchiveError, ArchiveLocked, Item, NotEnoughSpace, Retention
from onpremvault.storage.disk import Disk
from onpremvault.storage.exports import (
    COMPLETED,
    CONFIRMED,
    export_lock,
    keys_path,
    read_exports,
    read_keys,
    record_export,
)
from onpremvault.storage.states import open_states

TODAY = date(2030, 1, 1)
MAIL = Selection("mail", None, state=TODAY)
ALL = Selection("mail", None)
SITES = Selection("sharepoint", None, state=TODAY)


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(tmp_path)


def inbox(name: str, folder: str = "Inbox", address: str = USER) -> str:
    return f"mail/{address}/{folder}/{name}.eml"


# --- what is chosen


def test_state_of_each_run_equals_the_view(setup: Setup, tmp_path: Path) -> None:
    """Also of runs whose manifest was pruned; the view is taken before that."""
    views, days = {}, []
    a, b, c = file("a", "Site/Docs/a.txt"), file("b", "Site/Docs/b.txt"), file("c", "Site/c.txt")
    same = file("x", "Site/Docs/A.TXT")  # differs only in case
    moved = file("a", "Site/Other/a.txt")
    changed = file("b", "Site/Docs/b.txt", version="2")
    for number, state in enumerate(
        (
            [(a, b"a"), (b, b"b")],
            [(a, b"a"), (b, b"b"), (same, b"x"), (c, b"c")],
            [(moved, b"a"), (changed, b"b2"), (c, b"c")],
            [(moved, b"a")],
        )
    ):
        days.append(setup.clock().date())
        setup.run(*state)
        with setup.open() as archive:
            archive.view(setup.clock(), tmp_path / f"v{number}")
        views[days[-1]] = read_tree(tmp_path / f"v{number}")
    setup.run((moved, b"a"), retention=Retention(daily=1, weekly=0, monthly=0))
    assert len(list(setup.data.glob("runs/*/manifest.jsonl.gz"))) == 1
    for day, view in views.items():
        assert setup.files(Selection("sharepoint", None, state=day)) == view
    assert len(views) == 4 and len(views[days[1]]) == 4


def test_everything_ever_archived(setup: Setup) -> None:
    first = setup.run((mail("a"), b"1"), (mail("b"), b"b"), (mail("m"), b"m"))
    setup.run((mail("a", version="2"), b"2"), (mail("m", folder="Moved"), b"m"))
    setup.run((mail("a", version="3"), b"1"), (mail("m", folder="Moved"), b"m"))
    found = setup.files(ALL)
    old = [name for name in found if first not in name and "~" not in name]
    assert found[inbox("a")] == b"1"
    assert found[inbox("m", "Moved")] == b"m"  # it only moved: once, at its last path
    assert found[f"{DELETED}/{inbox('b')}"] == b"b"
    assert sorted(found.values()) == [b"1", b"2", b"b", b"m"]  # the same content only once
    assert len(old) == 4
    (version,) = (name for name, content in found.items() if content == b"2")
    assert re.fullmatch(
        r"mail/user@example.com/Inbox/a\.2026-12-23_0030\.[0-9a-f]{12}\.eml", version
    )


def test_dates_are_local_days_and_inclusive(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    monkeypatch.setenv("TZ", "Europe/Zagreb")
    time.tzset()
    try:
        times = {
            "before": datetime(2026, 11, 30, 22, 59, 59, tzinfo=UTC),  # 23:59:59 on 30 November
            "first": datetime(2026, 11, 30, 23, tzinfo=UTC),
            "last": datetime(2026, 12, 2, 22, 59, 59, tzinfo=UTC),
            "after": datetime(2026, 12, 2, 23, tzinfo=UTC),
        }
        setup.run(*((mail(name, received=when), name.encode()) for name, when in times.items()))

        def found(first: date | None, last: date | None) -> set[bytes]:
            chosen = Selection("mail", None, state=TODAY, received=(first, last))
            return set(setup.files(chosen).values())

        assert found(date(2026, 12, 1), date(2026, 12, 2)) == {b"first", b"last"}
        assert found(date(2026, 12, 3), None) == {b"after"}
        assert found(None, date(2026, 11, 30)) == {b"before"}
    finally:
        monkeypatch.undo()
        time.tzset()


def test_mailboxes_and_folders(setup: Setup) -> None:
    other = "other@example.com"
    setup.run(
        (mail("a"), b"a"),
        (mail("b", folder="Inbox/Sub"), b"b"),
        (mail("c", folder="Inbox 2"), b"c"),
        (mail("d", user="u2", address=other), b"d"),
        (file("e", f"{USER}/e.txt", site="u1", area="od"), b"e"),  # the same user's OneDrive
    )
    assert set(setup.files(MAIL).values()) == {b"a", b"b", b"c", b"d"}
    assert list(setup.files(Selection("mail", (other,), state=TODAY)).values()) == [b"d"]
    only = setup.files(Selection("mail", (USER,), ("Inbox",), state=TODAY))
    assert set(only.values()) == {b"a", b"b"}
    only = setup.files(Selection("mail", (USER,), ("Inbox/Sub", "Inbox 2"), state=TODAY))
    assert set(only.values()) == {b"b", b"c"}
    assert list(setup.files(Selection("onedrive", None, state=TODAY)).values()) == [b"e"]
    assert setup.files(SITES) == {}
    for folder in ("Missing", "../Inbox", "inbox", "Inbox/", "", "Inbox/a.eml"):
        with pytest.raises(WrongSelection):
            setup.export(Selection("mail", (USER,), (folder,), state=TODAY))
    with pytest.raises(WrongSelection, match="Not in the archive"):
        setup.export(Selection("mail", ("user@example.co",), state=TODAY))


def test_renamed_and_recreated_mailboxes(setup: Setup) -> None:
    first = setup.clock().date()
    setup.run((mail("a", address="old@example.com"), b"a"))
    setup.run((mail("a", address="new@example.com"), b"a"))
    setup.run(
        (mail("a", address="new@example.com"), b"a"),
        (mail("b", user="u2", address="old@example.com"), b"b"),
    )
    with open_states(setup.data, setup.index) as states:
        owners = list_owners(states, "mail")
        assert owners == {"new@example.com": {"u1"}, "old@example.com": {"u2"}}
        assert list_folders(states, "mail", "new@example.com", first) == ["Inbox"]
    # Its last name also finds it at a date when it had another one.
    assert setup.files(Selection("mail", ("new@example.com",), state=first)) == {
        inbox("a", address="old@example.com"): b"a"
    }


def event(id: str, start: str, end: str | None = None, **values: Any) -> list[tuple[Item, bytes]]:  # noqa: ANN401
    content = {"start": {"dateTime": start, "timeZone": "UTC"}, **values}
    if end is not None:
        limits = {"type": "endDate", "endDate": end} if end else {"type": "noEnd"}
        content["recurrence"] = {"pattern": {}, "range": limits}
    when, folder = datetime(2026, 1, 1, tzinfo=UTC), f"pim/{USER}/calendar/C"
    return [
        (
            Item(f"{kind}:u1:{id}", f"{kind}:u1:c", kind, f"{folder}/{id}.{ending}", when, "1"),
            data,
        )
        for kind, ending, data in (
            ("calendar", "json", json.dumps(content).encode()),
            ("calendar-ics", "ics", id.encode()),
        )
    ]  # fmt: skip


def test_events_and_contacts(setup: Setup) -> None:
    contact = Item(
        "contact-vcf:u1:k", "contact-vcf:u1:f", "contact-vcf", f"pim/{USER}/contacts/k.vcf",
        datetime(2020, 1, 1, tzinfo=UTC), "1",
    )  # fmt: skip
    broken = event("broken", "2001-01-01T00:00:00")
    broken[0] = (broken[0][0], b"not JSON")
    exception = {"exceptionOccurrences": [{"start": {"dateTime": "2026-06-10T08:00:00"}}]}
    setup.run(
        (mail("a", received=datetime(2026, 6, 15, tzinfo=UTC)), b"mail"),
        (contact, b"contact"),
        *event("before", "2026-05-01T08:00:00"),
        *event("inside", "2026-06-15T08:00:00.0000000"),
        *event("after", "2026-08-01T08:00:00"),
        *event("whole-day", "2026-06-01T00:00:00", isAllDay=True),
        *event("series-ended", "2026-01-01T08:00:00", "2026-03-01"),
        *event("series-moved", "2026-01-01T08:00:00", "2026-03-01", **exception),
        *event("series-running", "2026-01-01T08:00:00", "2026-06-20"),
        *event("series-endless", "2026-01-01T08:00:00", ""),
        *event("series-later", "2026-08-01T08:00:00", ""),
        *broken,
    )
    june = (date(2026, 6, 1), date(2026, 6, 30))
    chosen = Selection("mail", None, state=TODAY, received=june, pim=True)
    assert set(setup.files(chosen).values()) == {
        *(b"mail", b"contact", b"inside", b"whole-day", b"series-moved", b"series-running"),
        *(b"series-endless", b"broken"),
    }
    everything = setup.files(Selection("mail", None, state=TODAY, pim=True))
    assert len(everything) == 12 and not [name for name in everything if name.endswith(".json")]
    assert list(setup.files(MAIL).values()) == [b"mail"]


def test_dates_before_the_first_backup(setup: Setup) -> None:
    with pytest.raises(ArchiveError, match="no index"):
        setup.export(MAIL)
    setup.run((mail("a"), b"a"))
    with pytest.raises(ArchiveError, match="no finished backup"):
        setup.export(Selection("mail", None, state=date(2020, 1, 1)))
    assert steps(setup.data) == ["requested", "failed"] * 2


def test_missing_and_lagging_index(setup: Setup) -> None:
    setup.run((mail("a"), b"a"))
    old = (setup.index / "index.sqlite").read_bytes()
    setup.run((mail("a"), b"a"), (mail("b"), b"b"))
    for path in setup.index.iterdir():
        path.unlink()
    with pytest.raises(ArchiveError, match="opv reindex"):
        setup.export(MAIL)
    (setup.index / "index.sqlite").write_bytes(old)
    with pytest.raises(ArchiveError, match="opv reindex"):
        setup.export(MAIL)  # never the state of an older run without saying so


@pytest.mark.parametrize(
    "change",
    [
        {"source": "teams"}, {"format": "pst"}, {"state": "2026-13-01"}, {"state": None},
        {"state": "20261201"}, {"owners": []}, {"owners": "all"}, {"owners": [1]}, {"folders": []},
        {"folders": ["a"], "owners": None}, {"folders": ["a"], "owners": ["a", "b"]},
        {"received": ["2026-01-02", "2026-01-01"]}, {"received": None}, {"pim": "yes"},
        {"more": 1}, {"source": "sharepoint", "format": "mbox"},
        {"source": "onedrive", "pim": True}, {"source": "sharepoint", "state": "everything"},
        {"owners": ["a"] * 10_001}, {"owners": ["a" * 2001]},
    ],
)  # fmt: skip
def test_wrong_selections(change: dict[str, object]) -> None:
    good = Selection("mail", ("a",), None, date(2026, 1, 1)).to_json()
    assert read_selection(good) == Selection("mail", ("a",), None, date(2026, 1, 1))
    with pytest.raises(WrongSelection):
        read_selection(good | change)


# --- the file


def test_zip_opens_with_unzip(setup: Setup) -> None:
    setup.run(
        (mail("Račun čšž"), b"a" * 100_000),
        (mail("b", received=datetime(1970, 1, 1, tzinfo=UTC)), b"b"),
    )
    done = setup.export(MAIL)
    subprocess.run(["unzip", "-tqq", done.path], check=True)
    with zipfile.ZipFile(done.path) as archive:
        entry = archive.getinfo(inbox("Račun čšž"))
        assert entry.compress_type == zipfile.ZIP_DEFLATED and entry.compress_size < 2000
        assert archive.getinfo(inbox("b")).date_time[0] == 1980  # ZIP has nothing earlier
    assert done.path.stat().st_mode & 0o777 == 0o600


def test_more_files_than_an_old_zip_can_have(setup: Setup) -> None:
    """65,535 entries; the plan is filled directly, because a run with so many takes minutes."""
    content = b"x"
    setup.run((mail("a"), content))
    (stored,) = [path for path in (setup.data / "store").rglob("*") if path.is_file()]
    import sqlite3

    from onpremvault.export.plan import Plan, Planned

    with sqlite3.connect("") as db:
        plan = Plan(db)
        name = str(stored.relative_to(setup.data / "store"))
        for number in range(66_000):
            sha256 = hashlib.sha256(content).hexdigest()
            plan.add(
                Planned(f"f/{number}.bin", name, sha256, 1, "2026-01-01T00:00:00Z", "k", "file")
            )
        target = setup.target / "many.zip"
        with target.open("wb") as out:
            result = build_module.build(
                out, setup.data / "store", plan, MAIL, "t", lambda items, size: None
            )
    assert result.items == 66_000
    with zipfile.ZipFile(target) as archive:
        assert len(archive.namelist()) == 66_001
    listed = subprocess.run(["unzip", "-Z1", target], check=True, capture_output=True).stdout
    assert listed.count(b"\n") == 66_001


def test_large_entries_use_zip64(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real limit is 4 GB, so here it is lower; unzip must understand the result."""
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 1000)
    monkeypatch.setattr(build_module, "LARGE", 1000)
    setup.run((file("a", "S/a.bin"), b"a" * 5000), (file("b", "S/b.bin"), b"b" * 5000))
    done = setup.export(SITES)
    assert b"PK\x06\x06" in done.path.read_bytes()
    subprocess.run(["unzip", "-tqq", done.path], check=True)


def unquoted(path: Path) -> list[bytes]:
    """Read an mboxrd with Python's reader, and remove the signs that were added."""
    found = []
    box = mailbox.mbox(path, factory=None, create=False)
    for number in box.keys():
        found.append(re.sub(rb"(?m)^>(>*From )", rb"\1", box.get_bytes(number)))
    return found


def test_mbox(setup: Setup, tmp_path: Path) -> None:
    originals = {
        "a": b"Subject: a\n\nFrom here on\n>From there\n>>From x\n From y\nFromage\n",
        "b": b"Subject: b\n\nno end of line",
        "c": b"Subject: c\n\n\n\nFrom \n\n",
        "d": b"Subject: d\r\n\r\nFrom windows\r\n.\r\n",
    }
    times = {
        name: datetime(2026, 12, 1 + number, tzinfo=UTC) for number, name in enumerate(originals)
    }
    setup.run(
        *((mail(name, received=times[name]), content) for name, content in originals.items()),
        (mail("s", folder="Inbox/Sub"), b"Subject: s\n\ns\n"),
        (mail("u", folder="inbox"), b"Subject: u\n\nu\n"),
        *event("e", "2026-01-01T00:00:00"),
    )
    chosen = Selection("mail", None, state=TODAY, format="mbox", pim=True)
    found = setup.files(chosen)
    assert found.pop(f"pim/{USER}/calendar/C/e.ics") == b"e"
    other = next(name for name in found if "~" in name)
    assert sorted(found) == sorted(
        [f"mail/{USER}/Inbox.mbox", f"mail/{USER}/Inbox/Sub.mbox", other]
    )
    (tmp_path / "x.mbox").write_bytes(found[f"mail/{USER}/Inbox.mbox"])
    read = unquoted(tmp_path / "x.mbox")
    assert read == [
        *(originals[name] for name in "a"),
        originals["b"] + b"\n",
        *(originals[n] for n in "cd"),
    ]
    assert found[other].startswith(b"From MAILER-DAEMON Tue Dec 01 12:00:00 2026\nSubject: ")
    assert keys(setup) == 7


def test_quoting_does_not_depend_on_the_pieces() -> None:
    def simple(message: bytes) -> bytes:
        lines = re.findall(rb"[^\n]*\n|[^\n]+$", message)
        text = b"".join(re.sub(rb"^(>*From )", rb">\1", line) for line in lines)
        return text + (b"\n" if text.endswith(b"\n") or not text else b"\n\n")

    dice = random.Random(1)
    words = (b"From ", b">", b"\n", b"\r\n", b"x", b"Fro", b"m ", b"abcdefghij")
    for _ in range(5000):
        message = b"".join(dice.choice(words) for _ in range(dice.randrange(12)))
        pieces, rest = [], message
        while rest:
            length = dice.randrange(1, 9)
            pieces.append(rest[:length])
            rest = rest[length:]
        target = BytesIO()
        write_mboxrd(target, iter(pieces))
        assert target.getvalue() == simple(message), (message, pieces)


# --- damage, and the record


def keys(setup: Setup) -> int:
    with gzip.open(keys_path(setup.data, setup.id)) as file:
        return len(file.readlines())


@pytest.mark.parametrize("format", ["zip", "mbox"])
@pytest.mark.parametrize("large", [False, True])
def test_damaged_content_is_left_out(
    setup: Setup, format: str, large: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if large:
        monkeypatch.setattr(build_module, "IN_MEMORY", 0)
    setup.run(*((mail(name), name.encode()) for name in ("a", "missing", "wrong")))
    store = setup.data / "store"
    (store / inbox("missing")).unlink()
    (store / inbox("wrong")).chmod(0o644)
    (store / inbox("wrong")).write_bytes(b"WRONG")
    found = setup.files(Selection("mail", None, state=TODAY, format=format))
    assert len(found) == 1 and b"WRONG" not in b"".join(found.values())
    assert "Left out" in setup.report and inbox("missing") in setup.report
    record = read_exports(setup.data)[setup.id].steps[COMPLETED]
    assert (record["items"], record["left_out"], keys(setup)) == (1, 2, 1)


def test_disk_that_returns_something_else(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    setup.run((mail("a"), b"a"))
    monkeypatch.setattr(build_module, "_open_checked", lambda store, file: BytesIO(b"b"))
    with pytest.raises(ArchiveError, match="different content"):
        setup.export(MAIL)
    assert steps(setup.data) == ["requested", "failed"] and not list(setup.target.iterdir())


def test_space(setup: Setup) -> None:
    setup.run((mail("a"), b"a" * 1000))

    class Full(Disk):
        free = 0

        def free_space(self, path: Path) -> int:
            return self.free

    disk = Full()
    with pytest.raises(NotEnoughSpace):
        setup.export(MAIL, disk=disk)
    assert read_exports(setup.data)[setup.id].steps["failed"]["reason"] == "space"
    disk.free = 10 << 20
    setup.export(MAIL, disk=disk)


def test_space_runs_out(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    setup.run(*((mail(str(n)), b"a" * 1000) for n in range(20)))
    monkeypatch.setattr(job_module, "CHECK_SPACE", 5000)
    answers = iter([10 << 20, 10 << 20])

    class Filling(Disk):
        def free_space(self, path: Path) -> int:
            return next(answers, -1)

    with pytest.raises(NotEnoughSpace):
        setup.export(MAIL, disk=Filling())
    assert not list(setup.target.iterdir())


def test_record(setup: Setup) -> None:
    setup.run((mail("a"), b"a"), (mail("b"), b"b"))
    done = setup.export(MAIL)
    record = read_exports(setup.data)[setup.id]
    assert list(record.steps) == ["requested", "completed"] and not record.counts
    step = record.steps[COMPLETED]
    assert (step["run"], step["items"], step["size"]) == ("2026-12-22_0030", 2, done.size)
    assert keys(setup) == 2
    assert keys_path(setup.data, setup.id).stat().st_mode & 0o222 == 0
    setup.export(MAIL)
    assert setup.id.endswith("-02")


def is_exported(setup: Setup, key: str, content: bytes, *, reindex: bool = False) -> bool:
    with setup.open() as archive:
        if reindex:
            assert archive.reindex().problems == []
        archive.get_delta_link("x")  # brings the index up to date, as a backup does
        assert archive._index
        return archive._index.is_exported(key, hashlib.sha256(content).hexdigest())


@pytest.mark.parametrize("reindex", [False, True])
def test_only_confirmed_exports_count(setup: Setup, reindex: bool) -> None:
    setup.run((mail("a"), b"a"), (mail("b"), b"b"))
    setup.export(Selection("mail", (USER,), state=TODAY))
    a = ("mail:u1:a", b"a")
    for step in ("downloaded", "expired"):
        record_export(setup.data, setup.config.guard, setup.id, step, setup.clock())
        assert not is_exported(setup, *a, reindex=reindex)
    record_export(setup.data, setup.config.guard, setup.id, CONFIRMED, setup.clock())
    assert is_exported(setup, *a, reindex=reindex)
    assert not is_exported(setup, a[0], b"a newer version", reindex=reindex)
    assert not is_exported(setup, "mail:u1:c", b"a", reindex=reindex)


def test_damaged_list_of_items_counts_as_not_exported(setup: Setup) -> None:
    setup.run((mail("a"), b"a"))
    setup.export(MAIL)
    record_export(setup.data, setup.config.guard, setup.id, CONFIRMED, setup.clock())
    path = keys_path(setup.data, setup.id)
    good = path.read_bytes()
    for content in (good[:-3], gzip.compress(b"{}\n"), b"", None):
        path.unlink()
        if content is not None:
            path.write_bytes(content)
        else:
            path.touch()
            path.unlink()
        with setup.open() as archive:
            (problem,) = archive.reindex().problems
            assert "not exported" in problem
        assert not is_exported(setup, "mail:u1:a", b"a")
        path.touch()
    path.write_bytes(good)
    assert is_exported(setup, "mail:u1:a", b"a", reindex=True)


def test_damaged_lines_of_the_record(setup: Setup) -> None:
    setup.run((mail("a"), b"a"))
    setup.export(MAIL)
    path = setup.data / ".system/exports.jsonl"
    with path.open("ab") as out:
        out.write(b'{"export": "../x", "op": "confirmed", "time": "2026-01-01T00:00:00Z"}\n[]\n')
        out.write(b'{"export": "2026-01-01_0000", "op": "confirmed", "time": "2026-01-01"}\n{"ex')
    record_export(setup.data, setup.config.guard, setup.id, CONFIRMED, setup.clock())
    records = read_exports(setup.data)
    assert list(records) == [setup.id] and records[setup.id].counts


@pytest.mark.parametrize("keep_names", [False, True])
def test_power_failure_at_every_step(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, keep_names: bool
) -> None:
    setup.run((mail("a"), b"a"))
    monkeypatch.setattr(job_module, "_end_if_unfinished", lambda *_: None)
    outcomes = set()
    for step in range(1, 30):
        disk = CrashingDisk(step)
        try:
            setup.export(MAIL, disk=disk)
        except PowerFailure:
            disk.fail(keep_names=keep_names)
        else:
            break
        record = read_exports(setup.data).get(setup.id)
        complete = record is not None and COMPLETED in record.steps
        outcomes.add(complete)
        if record and complete:
            content = (setup.target / f"{setup.id}.zip").read_bytes()
            assert hashlib.sha256(content).hexdigest() == record.steps[COMPLETED]["sha256"]
            assert read_keys(setup.data, record) == [
                ("mail:u1:a", hashlib.sha256(b"a").hexdigest())
            ]
    else:
        raise AssertionError("it never ends")
    assert step > 8 and False in outcomes
    with setup.open() as archive:
        assert archive.reindex().problems == []


def test_failing_disk_at_every_step(setup: Setup) -> None:
    setup.run((mail("a"), b"a"))
    for step in range(1, 30):
        for once in (True, False):
            try:
                setup.export(MAIL, disk=FailingDisk(step, once=once))
            except OSError:
                # The line can be written although syncing its folder fails; then it is right.
                complete = COMPLETED in read_exports(setup.data)[setup.id].steps
                assert (setup.target / f"{setup.id}.zip").exists() == complete
            else:
                assert not once or step > 8
                return
    raise AssertionError("it never ends")


# --- beside other commands


def test_gc_waits_for_an_export(setup: Setup) -> None:
    setup.run((mail("a"), b"a"))
    extra = setup.data / "store/extra.txt"
    extra.write_bytes(b"x")
    lock = export_lock(setup.data)
    lock.acquire()
    with setup.open() as archive:
        report = archive.gc(to_delete=True)
        with pytest.raises(ArchiveLocked, match="export"):
            archive.delete_garbage(report)
        assert extra.exists()
        with pytest.raises(ArchiveLocked):
            setup.export(MAIL)  # only one at a time
        lock.release()
        archive.delete_garbage(report)
    assert not extra.exists()


def test_during_a_backup(setup: Setup) -> None:
    setup.run((mail("a"), b"a"))
    with setup.open() as archive:
        run = archive.begin_run()
        run.put_item(mail("b"), BytesIO(b"b"))
        assert list(setup.files(MAIL).values()) == [b"a"]
        run.finish_run()
    assert set(setup.files(MAIL).values()) == {b"a", b"b"}


def test_ignored_by_everything_else(setup: Setup, tmp_path: Path) -> None:
    setup.run((mail("a"), b"a"))
    staging = setup.data / "exports" / "2026-12-22_0000"
    staging.mkdir(parents=True)
    (staging / "export.zip").write_bytes(b"x")
    with setup.open() as archive:
        assert archive.reindex().problems == []
        assert archive.gc().files == []
        archive.view(setup.clock() + timedelta(days=1), tmp_path / "view")
    assert list(read_tree(tmp_path / "view").values()) == [b"a"]
