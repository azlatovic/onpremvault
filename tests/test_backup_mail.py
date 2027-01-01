"""Mail backups from the fake Exchange into a real archive."""

import logging
import re
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from archive_tools import read_changes, read_tree
from backup_tools import Setup
from fake_graph import Reply, graph_error
from fake_mailbox import FakeMailbox, FakeTenant

from onpremvault.config import MailboxConfig
from onpremvault.graph.auth import AuthError
from onpremvault.graph.client import GraphClient, GraphError
from onpremvault.storage import Archive, ArchiveError, Run

DENIED = graph_error(403, "ErrorAccessDenied")


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    tenant = FakeTenant()
    with tenant.server:
        yield tenant


@pytest.fixture
def ana(tenant: FakeTenant) -> FakeMailbox:
    box = tenant.add_mailbox("u1", "Ana@example.com")
    box.add_folder("in", "Inbox")
    box.add_folder("projects", "Projekti", "in")
    box.add_folder("trash", "Deleted Items")
    for n in range(5):
        box.add(f"m{n}", "in", f"Mail {n}")
    box.add("p1", "projects", "Čokolada i šljive")
    return box


@pytest.fixture
def setup(tmp_path: Path, tenant: FakeTenant, ana: FakeMailbox) -> Setup:
    return Setup(tmp_path, tenant)


def test_first_and_second_run(setup: Setup, tmp_path: Path) -> None:
    result = setup.back_up(added=6)

    folder = "mail/ana@example.com/Inbox"
    assert setup.paths() == {
        **{f"{folder}/20260102-030405_Mail {n}.eml": f"Subject: x\r\n\r\nm{n}" for n in range(5)},
        f"{folder}/Projekti/20260102-030405_Čokolada i šljive.eml": "Subject: x\r\n\r\np1",
    }
    entry = setup.manifest()["mail:u1:p1"]
    assert entry["scope"] == "mail:u1:projects"
    assert entry["source_version"] == "p1-v1"
    assert entry["modified"] == "2026-01-02T03:04:05Z"
    assert entry["meta"] == {
        "subject": "Čokolada i šljive",
        "from": "sender@example.com",
        "message_id": "<p1@example.com>",
    }
    [mailbox] = result.mailboxes
    assert mailbox.address == "ana@example.com"
    assert (mailbox.summary.items, mailbox.summary.added, mailbox.errors) == (6, 6, 0)
    assert mailbox.summary.size == 6 * len("Subject: x\r\n\r\nm0")
    assert len(setup.downloads()) == 6

    result = setup.back_up()
    assert setup.downloads() == []
    assert result.mailboxes[0].summary.items == 6
    setup.check_reindex()
    with setup.open() as archive:
        archive.view(setup.clock(), tmp_path / "view")
    assert len(read_tree(tmp_path / "view")) == 6


def test_new_edited_and_deleted_mail(setup: Setup, ana: FakeMailbox) -> None:
    setup.back_up(added=6)
    ana.add("new", "in", "New")
    ana.edit("m0", subject="Draft, second version", mime=b"edited")
    ana.delete("m1")

    setup.back_up(added=1, changed=1, deleted=1)

    assert sorted(setup.changes()) == [
        ("added", "mail:u1:new"),
        ("changed", "mail:u1:m0"),
        ("deleted", "mail:u1:m1"),
    ]
    assert len(setup.downloads()) == 2
    assert b"Subject: x\r\n\r\nm1" in read_tree(setup.data / "store").values()
    setup.back_up()
    setup.check_reindex()


def test_marking_as_read_stores_nothing_new(setup: Setup, ana: FakeMailbox) -> None:
    setup.back_up(added=6)
    before = read_tree(setup.data / "store")
    ana.edit("m0")  # another changeKey, the same content

    setup.back_up(changed=1)

    assert read_tree(setup.data / "store") == before


def test_read_state_without_a_change_key(
    setup: Setup, ana: FakeMailbox, tenant: FakeTenant
) -> None:
    setup.back_up(added=6)
    delta = r"/users/u1/mailFolders/in/messages/delta"
    link = f"{tenant.server.url}{delta}?$deltatoken=99"
    partial = [{"id": "m0", "isRead": True}, {"id": "unknown", "isRead": True}]
    ana.add("unknown", "in", "Unknown until now")
    tenant.server.on(delta, Reply(json={"value": partial, "@odata.deltaLink": link}))

    setup.back_up(added=1)

    assert ("added", "mail:u1:unknown") in setup.changes()


# --- moves


@pytest.mark.parametrize(("source", "target"), [("in", "trash"), ("trash", "in")])
def test_moved_mail(setup: Setup, ana: FakeMailbox, source: str, target: str) -> None:
    ana.add("moving", source, "Moving")
    setup.back_up(added=7)
    files = setup.stored_files()
    ana.move("moving", target)

    setup.back_up(changed=1)

    assert setup.changes() == [("changed", "mail:u1:moving")]
    entry = setup.manifest()["mail:u1:moving"]
    assert entry["scope"] == f"mail:u1:{target}"
    assert {"in": "/Inbox/", "trash": "/Deleted Items/"}[target] in entry["path"]
    assert setup.downloads() == []
    assert setup.stored_files() == files
    setup.back_up()


def test_renamed_and_moved_folders(setup: Setup, ana: FakeMailbox) -> None:
    setup.back_up(added=6)
    ana.folders["in"]["displayName"] = "Primljeno"
    setup.back_up(changed=6)
    assert "/Primljeno/Projekti/" in setup.manifest()["mail:u1:p1"]["path"]

    ana.folders["projects"]["parentFolderId"] = "trash"
    setup.back_up(changed=1)
    assert "/Deleted Items/Projekti/" in setup.manifest()["mail:u1:p1"]["path"]
    assert setup.downloads() == []
    assert setup.stored_files() == 6
    setup.back_up()


def test_changed_address(setup: Setup, ana: FakeMailbox) -> None:
    setup.back_up(added=6)
    ana.address = "ana.anic@example.com"
    setup.back_up(changed=6)
    assert all(path.startswith("mail/ana.anic@example.com/") for path in setup.paths())
    assert setup.downloads() == []


def test_folder_renamed_while_mail_moves_out(setup: Setup, ana: FakeMailbox) -> None:
    setup.back_up(added=6)
    ana.folders["in"]["displayName"] = "Primljeno"
    ana.move("m0", "trash")
    ana.delete("m1")
    setup.back_up(changed=5, deleted=1)
    assert "/Deleted Items/" in setup.manifest()["mail:u1:m0"]["path"]


def test_purged_folder(setup: Setup, ana: FakeMailbox) -> None:
    setup.back_up(added=6)
    ana.delete_folder("projects")
    setup.back_up(deleted=1)
    assert setup.changes() == [("deleted", "mail:u1:p1")]
    setup.back_up()


@pytest.mark.parametrize("reply", [Reply(json={"id": "projects"}), DENIED])
def test_folder_missing_from_the_list_but_not_gone(
    setup: Setup, ana: FakeMailbox, tenant: FakeTenant, reply: Reply
) -> None:
    setup.back_up(added=6)
    ana.delete_folder("projects")
    tenant.failures["mailFolders/projects$"] = reply
    ana.delete("m0")
    setup.back_up(**({"errors": 1} if reply is DENIED else {"deleted": 1}))
    assert "mail:u1:p1" in setup.manifest()


# --- failures


def test_failed_folder_deletes_nothing(setup: Setup, ana: FakeMailbox, tenant: FakeTenant) -> None:
    setup.back_up(added=6)
    ana.move("m0", "trash")
    ana.delete("m1")
    ana.add("new", "in", "New")
    tenant.failures["mailFolders/trash/messages"] = DENIED

    result = setup.back_up(added=1, errors=1)
    assert result.mailboxes[0].errors == 1
    assert {"mail:u1:m0", "mail:u1:m1"} <= setup.manifest().keys()

    tenant.failures.clear()
    setup.back_up(changed=1, deleted=1)
    assert setup.downloads() == []
    assert "/Deleted Items/" in setup.manifest()["mail:u1:m0"]["path"]


def test_failed_folder_does_not_hold_back_new_ones(
    setup: Setup, ana: FakeMailbox, tenant: FakeTenant
) -> None:
    tenant.failures["mailFolders/trash/messages"] = DENIED
    setup.back_up(added=6, errors=1)
    assert len(tenant.requests("mailFolders/in/messages/delta")) == 2  # two pages
    setup.back_up(errors=1)
    assert len(tenant.requests("mailFolders/in/messages/delta")) == 1  # only changes


def test_failed_folder_list(setup: Setup, tenant: FakeTenant) -> None:
    setup.back_up(added=6)
    tenant.failures["mailFolders/in/childFolders"] = DENIED
    setup.back_up(errors=1)
    assert len(setup.manifest()) == 6


def test_failed_message(setup: Setup, ana: FakeMailbox, tenant: FakeTenant) -> None:
    tenant.failures[r"messages/m2/\$value"] = DENIED
    setup.back_up(added=5, errors=1)
    ana.edit("m0", mime=b"second version")
    tenant.failures = {r"messages/m0/\$value": DENIED}
    setup.back_up(added=1, errors=1)
    assert len(setup.downloads()) == 2  # the others are known although the folder is read again
    assert setup.manifest()["mail:u1:m0"]["source_version"] == "m0-v1"

    tenant.failures.clear()
    setup.back_up(changed=1)
    assert setup.manifest()["mail:u1:m0"]["source_version"] == "m0-v2"
    setup.back_up()
    assert setup.downloads() == []


def test_mail_deleted_between_listing_and_download(
    setup: Setup, ana: FakeMailbox, tenant: FakeTenant
) -> None:
    gone = graph_error(404, "ErrorItemNotFound")
    tenant.failures["messages/m2(/.*)?$"] = gone
    setup.back_up(added=5)
    tenant.failures = {r"messages/m3/\$value$": gone}  # exists, but has no content
    ana.edit("m3")
    setup.back_up(errors=1)


def test_expired_delta_link(setup: Setup, ana: FakeMailbox) -> None:
    setup.back_up(added=6)
    ana.delete("m0")
    ana.move("m1", "trash")
    ana.add("new", "in")
    ana.oldest_token = len(ana.changes)

    setup.back_up(added=1, changed=1, deleted=1)

    assert len(setup.downloads()) == 1
    setup.back_up()


def test_mail_removed_while_the_folder_is_listed(
    setup: Setup, ana: FakeMailbox, tenant: FakeTenant
) -> None:
    """Listed on the first page, removed on the second: the next run must see the removal."""
    setup.back_up(added=6)
    entry = ana.messages["m0"].to_json()
    delta = "/users/u1/mailFolders/in/messages/delta"
    ana.delete("m0")
    link = f"{tenant.server.url}{delta}?$deltatoken={len(ana.changes)}"
    page = {"value": [entry, {"id": "m0", "@removed": {}}], "@odata.deltaLink": link}
    tenant.server.on(delta, Reply(json=page))

    setup.back_up()
    assert "mail:u1:m0" in setup.manifest()
    setup.back_up(deleted=1)


def test_interrupted_first_run(setup: Setup, tenant: FakeTenant) -> None:
    def fail(self: Run) -> None:
        raise OSError(28, "No space left on device")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Run, "finish_run", fail)
        with pytest.raises(OSError):
            setup.back_up()
    # Everything that reached the change list is known; the last batch was not committed.
    [changes] = setup.data.glob("runs/*/changes.jsonl")
    recorded = len(read_changes(setup.data, changes.parent.name))
    setup.clock.advance(days=1)

    setup.back_up(added=6)
    assert len(setup.downloads()) == 6 - recorded
    setup.back_up()


@pytest.mark.parametrize("problem", [OSError(28, "disk full"), ArchiveError("closed")])
def test_storage_problem_ends_the_run(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, problem: Exception
) -> None:
    def fail(self: Run, *args: object) -> None:
        raise problem

    monkeypatch.setattr(Run, "put_item", fail)
    with pytest.raises(type(problem)):
        setup.back_up()
    assert not list(setup.data.glob("runs/*/run.json"))


def test_sign_in_problem_ends_the_run(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise AuthError("certificate expired")

    monkeypatch.setattr(GraphClient, "download", fail)
    with pytest.raises(AuthError):
        setup.back_up()
    assert not list(setup.data.glob("runs/*/run.json"))


def test_unexpected_answer_is_an_error_of_one_mailbox(setup: Setup, tenant: FakeTenant) -> None:
    other = tenant.add_mailbox("u2", "biro@example.com")
    other.add_folder("other", "Inbox")
    other.add("o1", "other")
    tenant.failures["users/u1/mailFolders$"] = Reply(json={"value": [{"secret": "x"}]})
    result = setup.back_up(added=1, errors=1)
    assert [mailbox.errors for mailbox in result.mailboxes] == [1, 0]


# --- names


def test_names(setup: Setup, ana: FakeMailbox) -> None:
    ana.add_folder("odd", 'A/B: "C"', "in")
    subjects = {
        "slash": "Ponuda 1/2: šđčćž?",
        "long": "š" * 200,
        "emoji": "👩‍👩‍👧‍👦" * 30,
        "half": "cut \ud83d",
        "none": None,
        "blank": "  \r\n ",
        "dots": "..",
        "device": "CON",
        "same": "Hello",
        "same2": "Hello",
    }
    for id, subject in subjects.items():
        ana.add(id, "odd", subject)
    ana.add("draft", "odd", "Draft", received=None)
    setup.back_up(added=6 + 11)

    names = {
        key.removeprefix("mail:u1:"): entry["path"].rpartition("/")[2]
        for key, entry in setup.manifest().items()
        if entry["scope"] == "mail:u1:odd"
    }
    assert all(re.fullmatch(r"\d{8}-\d{6}_.+_[0-9a-f]{8}\.eml", name) for name in names.values())
    assert all(len(name.encode()) <= 180 for name in names.values())
    assert len(set(names.values())) == 11
    titles = {id: name[16:-13] for id, name in names.items()}
    assert titles["slash"] == "Ponuda 1_2_ šđčćž_"
    assert titles["long"] == "š" * 60
    assert titles["half"] == "cut �"
    assert titles["none"] == titles["blank"] == "untitled"
    assert names["draft"].startswith("20260101-000000_Draft_")
    path = setup.manifest()["mail:u1:slash"]["path"]
    assert path.rpartition("/")[0] == "mail/ana@example.com/Inbox/A_B_ _C_"
    setup.back_up()
    setup.check_reindex()


# --- mailboxes


def test_search_folders_are_skipped(setup: Setup, ana: FakeMailbox) -> None:
    ana.add_folder("search", "Unread", "in", **{"@odata.type": "#microsoft.graph.mailSearchFolder"})
    ana.add("copy", "search")
    setup.back_up(added=6)


def test_shared_mailboxes_and_users_without_one(setup: Setup, tenant: FakeTenant) -> None:
    shared = tenant.add_mailbox("u2", "biro@example.com")
    shared.add_folder("s-in", "Inbox")
    shared.add("s1", "s-in")
    tenant.add_mailbox("u3", "none@example.com", has_mailbox=False)

    result = setup.back_up(added=7)
    assert [(m.address, m.summary.items) for m in result.mailboxes] == [
        ("ana@example.com", 6),
        ("biro@example.com", 1),
    ]

    shared.has_mailbox = False  # licence removed: an error, because it was backed up before
    result = setup.back_up(errors=1)
    assert [(m.address, m.summary.items, m.errors) for m in result.mailboxes] == [
        ("ana@example.com", 6, 0),
        ("biro@example.com", 1, 1),
    ]

    setup.mailboxes = MailboxConfig(("none@example.com", "missing@example.com"))
    result = setup.back_up(errors=2)
    assert result.problems == ["missing@example.com: there is no such mailbox"]


def test_excluded_and_removed_mailboxes_keep_their_state(setup: Setup, tenant: FakeTenant) -> None:
    setup.back_up(added=6)
    del tenant.mailboxes["u1"]
    result = setup.back_up()
    assert result.notes == ["ana@example.com: no longer in Microsoft 365; what is stored is kept"]
    assert len(setup.manifest()) == 6


def test_user_without_an_address_has_no_mailbox(setup: Setup, tenant: FakeTenant) -> None:
    setup.back_up(added=6)
    answer = tenant._user
    tenant._user = lambda box: answer(box) | ({"mail": None} if box.id == "u1" else {})  # type: ignore[method-assign]
    notes = setup.back_up().notes
    assert notes == ["ana@example.com: no longer in Microsoft 365; what is stored is kept"]


def test_online_archive_is_mentioned_once(
    setup: Setup, ana: FakeMailbox, tenant: FakeTenant
) -> None:
    assert setup.back_up(added=6).notes == []
    ana.archive_id = "MBX:archive"
    [note] = setup.back_up().notes
    assert note.startswith("ana@example.com: has an online archive")
    assert setup.back_up().notes == []

    tenant.add_mailbox("u2", "biro@example.com", archive_id="MBX:other")
    tenant.failures["^/beta/"] = DENIED
    assert setup.back_up().notes == []
    tenant.failures.clear()
    assert len(setup.back_up().notes) == 1


def test_lookup_failure_starts_no_run(setup: Setup, tenant: FakeTenant) -> None:
    tenant.failures["^/users$"] = DENIED
    with pytest.raises(GraphError):
        setup.back_up()
    assert list((setup.data / "runs").iterdir()) == []


# --- concurrency and logs


def test_concurrency(setup: Setup, tenant: FakeTenant, monkeypatch: pytest.MonkeyPatch) -> None:
    for n in range(2, 8):
        box = tenant.add_mailbox(f"u{n}", f"user{n}@example.com")
        box.add_folder(f"f{n}", "Inbox")
        for m in range(12):
            box.add(f"{n}-{m}", f"f{n}")
    tenant.delay = 0.01
    threads = set()
    names = ("reuse", "put_item", "mark_present", "mark_deleted", "scope_complete", "scopes")
    for name in (*names, "items", "set_delta_link", "finish_run"):
        original = getattr(Run, name)

        def record(*args: object, _original: object = original, **kwargs: object) -> object:
            threads.add(threading.get_ident())
            return _original(*args, **kwargs)  # type: ignore[operator]

        monkeypatch.setattr(Run, name, record)
    begin = Archive.begin_run

    def begin_run(self: Archive) -> Run:
        threads.add(threading.get_ident())
        return begin(self)

    monkeypatch.setattr(Archive, "begin_run", begin_run)

    setup.back_up(added=6 + 6 * 12)

    assert len(threads) == 1
    assert set(tenant.most_at_once) == {f"u{n}" for n in range(1, 8)}
    assert max(tenant.most_at_once.values()) in (2, 3, 4)


def test_logs_have_no_content(
    setup: Setup, ana: FakeMailbox, tenant: FakeTenant, caplog: pytest.LogCaptureFixture
) -> None:
    ana.add("secret", "in", "Secret subject")
    tenant.failures[r"messages/(secret|m0)/\$value"] = DENIED
    with caplog.at_level(logging.DEBUG):
        setup.back_up(added=5, errors=2)
        ana.delete("m1")
        setup.back_up(deleted=1, errors=2)
    text = caplog.text
    assert "mail:u1:secret" in text
    for private in ("Secret subject", "Mail 0", "secret-token", "deltatoken", "$select", "Inbox"):
        assert private not in text
