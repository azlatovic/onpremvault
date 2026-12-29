"""Asking a run about its scopes and items, and the summary by scope."""

import io
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from archive_tools import START, Clock, open_archive

from onpremvault.storage import Archive, Item, ScopeSummary
from onpremvault.storage import run as run_module


def item(key: str, scope: str = "mail:A_:x", version: str = "1", folder: str = "old") -> Item:
    return Item(key, scope, "mail", f"{folder}/{key}", START, version, {"subject": key})


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def archive(tmp_path: Path, clock: Clock) -> Iterator[Archive]:
    (tmp_path / "data").mkdir()
    with open_archive(tmp_path / "data", tmp_path / "index", clock=clock) as archive:
        run = archive.begin_run()
        for key in "abc":
            run.put_item(item(key), io.BytesIO(b"123"))
        run.put_item(item("d", "mail:A_:y"), io.BytesIO(b"1"))
        run.put_item(item("e", "mail:AB:x"), io.BytesIO(b"1"))
        run.put_item(item("f", "mail:a_:x"), io.BytesIO(b"1"))
        run.finish_run()
        clock.advance(days=1)
        yield archive


def test_scopes_match_the_prefix_exactly(archive: Archive) -> None:
    run = archive.begin_run()
    assert run.scopes("mail:A_:") == ["mail:A_:x", "mail:A_:y"]
    assert run.scopes("nothing") == []
    assert len(run.scopes("")) == 4


def test_items_include_the_changes_of_this_run(archive: Archive) -> None:
    run = archive.begin_run()
    assert list(run.items("mail:A_:x")) == [item("a"), item("b"), item("c")]

    run.reuse(item("a", "mail:A_:y"))  # moved away
    run.reuse(item("d", "mail:A_:x"))  # moved in
    run.put_item(item("g", version="2"), io.BytesIO(b"g"))
    run.mark_deleted("b")

    assert [found.key for found in run.items("mail:A_:x")] == ["b", "c", "d", "g"]
    assert [found.key for found in run.items("mail:A_:y")] == ["a"]


def test_items_can_be_changed_while_iterating(
    archive: Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_module, "PAGE", 2)
    run = archive.begin_run()
    for found in run.items("mail:A_:x"):
        assert run.reuse(replace(found, path=found.path.replace("old", "new")))
    assert [found.path for found in run.items("mail:A_:x")] == ["new/a", "new/b", "new/c"]
    assert run.finish_run().changed == 3


def test_summary_by_scope(archive: Archive) -> None:
    run = archive.begin_run()
    run.reuse(item("a", "mail:A_:y"))
    run.mark_deleted("b")
    run.scope_complete("mail:AB:x")
    run.put_item(item("new", "mail:new"), io.BytesIO(b"12345"))

    assert run.finish_run().scopes == {
        "mail:A_:x": ScopeSummary(items=1, size=3, deleted=1),
        "mail:A_:y": ScopeSummary(items=2, size=4, changed=1),
        "mail:AB:x": ScopeSummary(deleted=1),
        "mail:a_:x": ScopeSummary(items=1, size=1),
        "mail:new": ScopeSummary(items=1, size=5, added=1),
    }


def test_older_index_gets_the_new_sql_index(archive: Archive, tmp_path: Path) -> None:
    archive.close()
    with sqlite3.connect(tmp_path / "index/index.sqlite") as db:
        db.execute("DROP INDEX items_scope")
    db.close()
    assert archive.begin_run().scopes("mail:A_:") == ["mail:A_:x", "mail:A_:y"]


def test_totals_of_all_runs(tmp_path: Path, archive: Archive, clock: Clock) -> None:
    """The index knows the numbers of every run, also without its manifest or after a reindex."""

    def derived(version: str) -> Item:
        return replace(item("a.ics", "mail-ics:A_:x", version), kind="mail-ics")

    run = archive.begin_run()
    run.put_item(item("a", version="2"), io.BytesIO(b"12345"))
    run.put_item(derived("1"), io.BytesIO(b"1234567"))
    run.mark_deleted("b")
    summaries = [run.finish_run()]
    clock.advance(days=1)
    run = archive.begin_run()
    run.reuse(item("c", "mail:A_:y", folder="new"))  # moved
    run.put_item(item("b"), io.BytesIO(b"123"))  # back again
    run.put_item(derived("2"), io.BytesIO(b"1"))
    summaries.append(run.finish_run())
    clock.advance(days=1)
    summaries.append(archive.begin_run().finish_run())

    totals = archive.run_totals({"mail"})
    assert list(totals.values()) == [
        ScopeSummary(items=6, size=12, added=6),
        ScopeSummary(items=5, size=5 + 7 + 6, added=0, changed=1, deleted=1),
        ScopeSummary(items=6, size=5 + 1 + 9, added=1, changed=1),
        ScopeSummary(items=6, size=5 + 1 + 9),
    ]
    everything = archive.run_totals({"mail", "mail-ics"})
    for summary in summaries:
        found = everything[summary.run_id]
        assert (found.items, found.added, found.changed, found.deleted) == (
            *(summary.items, summary.added, summary.changed),
            summary.deleted,
        )
        assert found.size == sum(scope.size for scope in summary.scopes.values())
    for manifest in sorted((tmp_path / "data/runs").glob("*/manifest.jsonl.gz"))[:-1]:
        manifest.unlink()  # as pruning does
    archive.reindex()
    assert archive.run_totals({"mail"}) == totals
