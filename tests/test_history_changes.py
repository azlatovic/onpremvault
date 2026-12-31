"""Numbers of changes in the history: a copy elsewhere gets everything, once, in portions."""

import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from onpremvault.history import Cursor, History, PartKey, Recorder
from onpremvault.history import reader as reader_module
from onpremvault.storage import RunSummary, ScopeSummary

ANA = PartKey("mailbox", "a")


@pytest.fixture
def state() -> Path:
    return Path(os.environ["OPV_STATE_DIR"])


def attempt(state: Path, run: str = "r") -> None:
    recorder = Recorder(state)
    recorder.begin("scheduled")
    recorder.coverage(mailboxes="complete", sites="off")
    recorder.run_started(run, {ANA: "ana@example.com"})
    recorder.results(RunSummary(run, 1, 0, 0, 0, 0), {ANA: ("ana@example.com", ScopeSummary(1), 0)})
    recorder.message("note", "text")
    recorder.finish(0, "ok")
    recorder.close()


def after(portion: dict[str, Any]) -> Cursor:
    def last(name: str, key: str) -> int:
        return max((row[key] for row in portion[name]), default=0)

    return Cursor(last("attempts", "number"), last("samples", "row"), last("sign_ins", "row"))


def test_only_what_is_new_or_changed(state: Path) -> None:
    attempt(state)
    recorder = Recorder(state)
    recorder.sign_in("check", None)
    recorder.sample("check", archive_size=5)
    first = History(state).portion(Cursor())
    (sent,) = first["attempts"]
    assert (sent["id"], sent["outcome"], sent["mailboxes"]) == (1, "ok", "complete")
    assert sent["parts"][0]["name"] == "ana@example.com" and sent["messages"] == [["note", "text"]]
    assert "pid" not in sent and "process" not in sent
    assert first["samples"][0]["archive_size"] == 5 and first["sign_ins"][0]["cause"] is None
    assert not first["more"] and first["last"] == sent["number"]

    cursor = after(first)
    nothing = History(state).portion(cursor)
    assert (nothing["attempts"], nothing["samples"], nothing["sign_ins"]) == ([], [], [])
    recorder.begin("manual")
    recorder.close()
    with closing(sqlite3.connect(state / "history.sqlite")) as db, db:
        db.execute("UPDATE results SET errors = 3 WHERE attempt = 1")  # a late correction
    new = History(state).portion(cursor)
    assert [a["id"] for a in new["attempts"]] == [2, 1]  # in the order of the changes
    assert new["attempts"][1]["parts"][0]["errors"] == 3
    assert new["unfinished"] == [[2, "running"]]


def test_portions_together_are_everything(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reader_module, "PORTION", 2)
    monkeypatch.setattr(reader_module, "PORTION_ROWS", 3)
    for n in range(5):
        attempt(state, f"r{n}")
    recorder = Recorder(state)
    for n in range(7):
        recorder.sample("check", archive_size=n)
    recorder.close()
    cursor, runs, sizes = Cursor(), [], []
    for _ in range(10):
        portion = History(state).portion(cursor)
        runs += [a["run"] for a in portion["attempts"]]
        sizes += [s["archive_size"] for s in portion["samples"]]
        new = after(portion)
        cursor = Cursor(max(cursor.change, new.change), max(cursor.sample, new.sample), 0)
        if not portion["more"]:
            break
    assert runs == [f"r{n}" for n in range(5)] and sizes == list(range(7))


def test_killed_process(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder(state)
    recorder.begin("scheduled")
    cursor = after(History(state).portion(Cursor()))
    with monkeypatch.context() as patch:
        patch.setattr("onpremvault.history.reader.process_identity", lambda pid: None)
        assert History(state).portion(cursor)["unfinished"] == [[1, "interrupted"]]
    with monkeypatch.context() as patch:
        patch.setattr("onpremvault.history.recorder.process_identity", lambda pid: f"new{pid}")
        recorder.begin("scheduled")  # the next one writes down what happened to the first
    assert [a["outcome"] for a in History(state).portion(cursor)["attempts"]][0] == "interrupted"


def test_file_of_the_previous_version(state: Path) -> None:
    """It gets numbers for what is there, and the previous version can go on writing to it."""
    attempt(state)
    path = state / "history.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        names = db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall()
        for (name,) in names:
            db.execute(f"DROP TRIGGER {name}")
        db.execute("DROP TABLE changes")
        db.execute("DROP TABLE identity")
    before = History(state).portion(Cursor())
    assert (before["history"], before["attempts"]) == ("", [])  # not upgraded yet, no error
    Recorder(state).close()
    first = History(state).portion(Cursor())
    assert first["history"] and [a["id"] for a in first["attempts"]] == [1]
    with closing(sqlite3.connect(path)) as db, db:  # as the previous version does it
        now = datetime.now(UTC).isoformat()
        new = db.execute(
            "INSERT INTO attempts (started, trigger, pid, process) VALUES (?, 'x', 1, 'x')", (now,)
        ).lastrowid
        assert new == 2
        db.execute("INSERT INTO messages VALUES (2, 'note', 'x')")
        db.execute("INSERT INTO samples VALUES (?, 'x', 1, 1, NULL, NULL, NULL)", (now,))
    assert [a["id"] for a in History(state).portion(after(first))["attempts"]] == [2]


def test_copy_has_another_identity(state: Path, tmp_path: Path) -> None:
    attempt(state)
    recorder = Recorder(state)
    assert recorder.export(tmp_path / "history.sqlite")
    recorder.close()
    here, copy = History(state).portion(Cursor()), History(tmp_path).portion(Cursor())
    assert here["attempts"] == copy["attempts"] and here["history"] != copy["history"]
    Recorder(state).close()
    assert History(state).portion(Cursor())["history"] == here["history"]


def test_empty_history(state: Path) -> None:
    assert History(state).portion(Cursor())["attempts"] == []
