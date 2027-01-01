"""One mail for every export, and what is in it."""

import os
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from fake_smtp import FakeSmtp
from test_notify import World
from worker_tools import paired_worker

from onpremvault.config import load_storage_config
from onpremvault.notify import smtp
from onpremvault.storage.exports import record_export
from onpremvault.worker.exports import Exports

USER = "user@example.com"
SELECTION = {
    **{"source": "mail", "owners": [USER], "folders": ["Tajni projekt"], "state": "2026-12-31"},
    **{"received": [None, None], "pim": False, "format": "zip"},
}


class Untidy(Exports):
    """Does not notice that no process belongs to the exports of these tests."""

    def tidy(self) -> None:
        pass


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    with FakeSmtp(tmp_path) as server:
        monkeypatch.setattr(smtp, "tls_context", server.context)
        monkeypatch.setenv("OPV_TENANT_ID", "tenant")
        monkeypatch.setenv("OPV_ENV_FILE", str(tmp_path / "opv.env"))
        (tmp_path / "opv.env").write_text("OPV_WORKER_EXPORTS=1\n")
        world = World(tmp_path, server, monkeypatch)
        world.past.attempt({USER: 0})
        with paired_worker(exports=Untidy(os.environ, world.state, lambda: world.past.now)):
            yield world


def record(world: World, step: str, id: str = "2026-12-22_0030", **details: object) -> None:
    config = load_storage_config(os.environ)
    record_export(config.data_dir, config.guard, id, step, world.past.now, details)


def request(world: World, id: str = "2026-12-22_0030", **change: object) -> None:
    planned = {"items": 7, "size": 5 << 20}
    who = {"by": "admin", "client": "192.0.2.77", "planned": planned}
    record(world, "requested", id, **who, selection=SELECTION | change)


def test_one_mail_for_every_export(world: World) -> None:
    assert world.notify() == []
    world.past.now += timedelta(minutes=1)
    request(world)
    mail = world.one(minutes=10)
    assert "an export was requested\n" in mail
    for part in (USER, "192.0.2.77", "7 items, 5 MB", "2026-12-22_0030", "opv web-password"):
        assert part in mail
    assert "Tajni" not in mail
    record(world, "completed", run="x", items=7, left_out=0, size=1, sha256="0", keys_sha256="0")
    assert world.notify(minutes=10) == []
    request(world, "2026-12-22_0040", owners=None, folders=None)
    sites = {"source": "sharepoint", "owners": ["A", "B"], "folders": None}
    request(world, "2026-12-22_0050", **sites)
    first, second = world.notify(minutes=10)
    assert "all mailboxes" in first and "sites A, B" in second
    assert world.notify(minutes=10) == []


def test_export_that_fails(world: World) -> None:
    world.notify()
    world.past.now += timedelta(minutes=1)
    request(world)
    record(world, "failed", reason="space")
    request(world, "2026-12-22_0040")
    first, second = world.notify(minutes=10)
    assert "an export has failed" in first and "an export was requested" in second
    record(world, "failed", "2026-12-22_0040", reason="error")
    assert "did not complete" in world.one(minutes=10)
    assert world.notify(minutes=10) == []


def test_exports_from_before_and_by_hand(world: World) -> None:
    request(world)
    world.past.now += timedelta(hours=1)
    assert world.notify() == []  # the worker was added only now
    world.past.now += timedelta(minutes=1)
    record(world, "requested", "2026-12-22_0040", by="shell", selection=SELECTION)
    assert "inside the worker" in world.one(minutes=10)


def test_no_names(world: World) -> None:
    world.store.save(replace(world.settings, names=False), FakeSmtp.PASSWORD)
    world.notify()
    world.past.now += timedelta(minutes=1)
    request(world)
    mail = world.one(minutes=10)
    assert "1 mailbox" in mail and USER not in mail


def test_mail_server_down(world: World) -> None:
    world.notify()
    world.past.now += timedelta(minutes=1)
    request(world)
    world.store.save(replace(world.settings, port=1), FakeSmtp.PASSWORD)
    assert world.notify(1, minutes=10) == []
    world.store.save(world.settings, FakeSmtp.PASSWORD)
    assert "was requested" in world.one(minutes=10)


def test_problems_are_still_reported(world: World) -> None:
    world.notify()
    world.past.now += timedelta(minutes=1)
    request(world)
    world.past.attempt({USER: 3}, "problem")
    first, second = world.notify(minutes=10)
    assert "export" in first and "1 new problem" in second
