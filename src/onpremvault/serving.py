"""Listening on a port and serving an application, for ``opv web`` and ``opv worker``."""

import logging
import socket
import ssl
from collections.abc import Callable
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING

from onpremvault.config import ConfigError

if TYPE_CHECKING:
    from starlette.types import ASGIApp

INSTALL = "this command needs more packages; install them with: pip install -e '.[web]'"


def serve(
    host: str,
    port: int,
    app: "ASGIApp",
    cert_file: Path | None,
    key_file: Path | None,
    announce: Callable[[str], None],
) -> None:
    """Serve until Ctrl+C or SIGTERM. Raises ``ConfigError`` if the port cannot be used.

    ``announce`` gets the address, as soon as connections are accepted.
    """
    import uvicorn

    family = socket.AF_INET6 if ip_address(host).version == 6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if host == "::":
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)  # also IPv4
        try:
            listener.bind((host, port))
        except OSError as error:
            raise ConfigError(f"cannot listen on {host} port {port}: {error.strerror}") from error
        shown = f"[{host}]" if family == socket.AF_INET6 else host
        if ip_address(host).is_unspecified:
            shown = socket.gethostname()
        announce(f"{'https' if cert_file else 'http'}://{shown}:{port}/")
        logging.getLogger("uvicorn").setLevel(logging.WARNING)
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                log_config=None,
                access_log=False,
                server_header=False,
                proxy_headers=False,
                lifespan="off",
                timeout_graceful_shutdown=5,
                ssl_certfile=cert_file,
                ssl_keyfile=key_file,
            )
        )
        try:
            server.run(sockets=[listener])
        except KeyboardInterrupt:
            pass


def check_certificate(cert_file: Path, key_file: Path, names: str) -> None:
    """Load the files once, for a clear message instead of a traceback."""
    try:
        # With an empty password, a protected key fails instead of asking for its password.
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert_file, key_file, password="")
    except (OSError, ValueError) as error:  # SSLError is an OSError
        raise ConfigError(
            f"cannot use {names} ({error}). They must be readable PEM files that belong together, "
            "and the key must have no password"
        ) from error
