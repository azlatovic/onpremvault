"""The test server itself, and the guard that keeps unit tests off the network."""

import pytest
import requests
from fake_graph import FakeGraph, Reply


def test_replies_are_served_in_order(fake_graph: FakeGraph) -> None:
    fake_graph.on("/items", Reply(json={"n": 1}), Reply(json={"n": 2}))
    fake_graph.on("/items?page=2", Reply(json={"n": 3}))

    url = f"{fake_graph.url}/items"
    assert [requests.get(url, timeout=5).json()["n"] for _ in range(2)] == [1, 2]
    assert requests.get(f"{url}?page=2", timeout=5).json()["n"] == 3
    assert requests.get(url, timeout=5).status_code == 404


@pytest.mark.parametrize("url", ["https://graph.microsoft.com/", "http://192.0.2.1/"])
def test_other_hosts_are_blocked(url: str) -> None:
    with pytest.raises(AssertionError, match="unit test tried to"):
        requests.get(url, timeout=5)
