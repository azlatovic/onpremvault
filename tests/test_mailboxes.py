"""Settings for mailboxes and looking them up."""

import logging
from collections.abc import Iterator

import pytest
from fake_graph import graph_error
from fake_mailbox import FakeTenant

from onpremvault.config import ConfigError, MailboxConfig, load_mailbox_config
from onpremvault.graph.client import GraphClient
from onpremvault.mail.mailboxes import select_mailboxes

ANA, BIRO, GOST = (f"0000000{n}-0000-0000-0000-000000000000" for n in range(3))


class Tokens:
    def get_token(self) -> str:
        return "token"

    def discard_token(self) -> None:
        pass


@pytest.fixture
def tenant() -> Iterator[FakeTenant]:
    tenant = FakeTenant()
    tenant.add_mailbox(
        ANA, "ana@example.com", upn="ana@tenant.onmicrosoft.com", aliases=("a@x.hr",)
    )
    tenant.add_mailbox(BIRO, "biro@example.com")
    tenant.add_mailbox(GOST, "gost@elsewhere.com", user_type="Guest")
    with tenant.server:
        yield tenant


@pytest.fixture
def client(tenant: FakeTenant) -> GraphClient:
    return GraphClient(Tokens(), base_url=tenant.server.url, sleep=lambda _: None)


def addresses(client: GraphClient, wanted: tuple[str, ...] | None, *excluded: str) -> list[str]:
    selection = select_mailboxes(client, MailboxConfig(wanted, excluded))
    assert selection.problems == []
    return [mailbox.address for mailbox in selection.mailboxes]


def test_all_without_guests(client: GraphClient) -> None:
    assert addresses(client, None) == ["ana@example.com", "biro@example.com"]


def test_users_without_an_address_are_skipped(client: GraphClient, tenant: FakeTenant) -> None:
    tenant.mailboxes[BIRO].address = ""
    assert addresses(client, None) == ["ana@example.com"]


@pytest.mark.parametrize("name", [ANA, "ana@example.com", "ana@tenant.onmicrosoft.com", "a@x.hr"])
def test_every_name_of_a_mailbox(client: GraphClient, name: str) -> None:
    assert addresses(client, (name,)) == ["ana@example.com"]
    assert addresses(client, (name, "ana@example.com", "biro@example.com"), name) == [
        "biro@example.com"
    ]
    assert addresses(client, None, name) == ["biro@example.com"]


def test_unknown_mailboxes_do_not_stop_the_others(client: GraphClient, tenant: FakeTenant) -> None:
    tenant.failures["/users/biro"] = graph_error(403, "Authorization_RequestDenied")
    wanted = ("missing@example.com", GOST[:-1] + "9", "biro@example.com", "ana@example.com")
    selection = select_mailboxes(client, MailboxConfig(wanted))

    assert [mailbox.address for mailbox in selection.mailboxes] == ["ana@example.com"]
    assert [problem.partition(":")[0] for problem in selection.problems] == list(wanted[:3])


def test_exclusion_that_matches_nothing(
    client: GraphClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        addresses(client, None, "typo@example.com")
    assert "typo@example.com matches no selected mailbox" in caplog.text


def test_settings() -> None:
    assert load_mailbox_config({"OPV_MAILBOXES": " All "}) == MailboxConfig(None)
    assert load_mailbox_config(
        {"OPV_MAILBOXES": f"Ana@example.com, {ANA},,", "OPV_MAILBOX_EXCLUDE": "B@example.com"}
    ) == MailboxConfig(("ana@example.com", ANA), ("b@example.com",))


@pytest.mark.parametrize("value", ["", " , ", "all,ana@example.com", "ana", "a@b/c"])
def test_wrong_settings(value: str) -> None:
    with pytest.raises(ConfigError, match="OPV_MAILBOXES"):
        load_mailbox_config({"OPV_MAILBOXES": value})
    with pytest.raises(ConfigError, match="OPV_MAILBOX_EXCLUDE"):
        load_mailbox_config({"OPV_MAILBOXES": "all", "OPV_MAILBOX_EXCLUDE": "all"})
