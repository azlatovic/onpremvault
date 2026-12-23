"""Deleting items in an archive that was opened again, as in every nightly run."""

import io
from pathlib import Path

import pytest
from archive_tools import START, Clock, open_archive, read_changes, read_manifest

from onpremvault.storage import Item


@pytest.mark.parametrize("by_scope", [False, True], ids=["marked", "complete scope"])
@pytest.mark.parametrize("deleted", [1, 2, 6, 500])
@pytest.mark.parametrize("kept", [0, 1, 5, 500])
def test_deletions_after_reopening(tmp_path: Path, deleted: int, kept: int, by_scope: bool) -> None:
    """Regression: the query for deletions was still open while a table was created.

    SQLite then failed with "abort due to ROLLBACK", but only for the first run on a new
    connection, and depending on how it read the items.
    """
    data = tmp_path / "data"
    data.mkdir()
    clock = Clock()
    gone = [f"gone{n}" for n in range(deleted)]
    with open_archive(data, tmp_path / "index", clock=clock) as archive:
        run = archive.begin_run()
        for key in (*gone, *(f"kept{n}" for n in range(kept))):
            item = Item(key, f"scope-{key[:4]}", "file", key, START, "1")
            run.put_item(item, io.BytesIO(b"x"))
        run.finish_run()
    clock.advance(days=1)

    with open_archive(data, tmp_path / "index", clock=clock) as archive:
        run = archive.begin_run()
        if by_scope:
            run.scope_complete("scope-gone")
        else:
            for key in gone:
                run.mark_deleted(key)
        summary = run.finish_run()

    assert (summary.deleted, summary.items) == (deleted, kept)
    changes = read_changes(data, summary.run_id)
    assert [(line["op"], line["key"]) for line in changes] == [("deleted", k) for k in sorted(gone)]
    assert len(read_manifest(data, summary.run_id)) == kept
