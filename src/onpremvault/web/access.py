"""From which addresses and under which names the status page can be opened."""

import re
from collections.abc import Iterable
from ipaddress import (
    IPv4Address,
    IPv4Network,
    IPv6Address,
    IPv6Network,
    ip_address,
    ip_network,
)

LOCAL = frozenset({"localhost", "127.0.0.1", "::1"})

_HOST = re.compile(r"(?:\[([0-9a-f:.]+)\]|([a-z0-9._-]+))(?::[0-9]{1,5})?")


class Access:
    """The rules. This computer itself is always allowed, for example for a tunnel."""

    def __init__(
        self, networks: Iterable[IPv4Network | IPv6Network] = (), hosts: Iterable[str] = ()
    ) -> None:
        self._networks = tuple(networks)
        self._hosts = LOCAL | {host.lower() for host in hosts}

    def is_allowed(self, client: str) -> bool:
        """Tell whether requests from this address are answered at all."""
        address = to_address(client)
        if address is None:
            return False
        return address.is_loopback or any(address in network for network in self._networks)

    def is_known_host(self, header: str, server: str) -> bool:
        """Tell whether the ``Host`` header names this server.

        A foreign name can be made to point here (DNS rebinding), so names must be known. An
        address must be the one that the connection really came to; it can change with DHCP.
        """
        name = host_name(header)
        if name is None:
            return False
        if name in self._hosts:
            return True
        address = to_address(name)
        return address is not None and address == to_address(server)


def host_name(header: str) -> str | None:
    """Return the name or address in a ``Host`` header, without port and brackets."""
    match = _HOST.fullmatch(header.lower())
    return (match[1] or match[2]) if match else None


def to_address(text: str) -> IPv4Address | IPv6Address | None:
    """Read an address. An IPv4 address inside an IPv6 one becomes the IPv4 address."""
    try:
        address = ip_address(text)
    except ValueError:
        return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def client_group(client: str) -> str:
    """Return what counts as one visitor: an address, or a whole /64 network with IPv6."""
    address = to_address(client)
    if isinstance(address, IPv6Address):
        return str(ip_network((int(address) >> 64 << 64, 64)))
    return str(address)
