"""``opv web``: serve the status page, without HTTPS only on this computer."""

import logging
import socket
import ssl
import sys
from collections.abc import Mapping
from dataclasses import replace
from ipaddress import ip_address

from onpremvault.commands import show_progress
from onpremvault.config import ConfigError, WebConfig, load_web_config, state_folder
from onpremvault.local import config_folder, secrets_folder

EXIT_OK = 0
EXIT_FAILED = 2

INSTALL = "the status page needs more packages; install them with: pip install -e '.[web]'"


def run_web(env: Mapping[str, str], port: int | None = None) -> int:
    """Serve until Ctrl+C or SIGTERM. A running backup continues afterwards."""
    show_progress()
    try:
        config = load_web_config(env)
        if port is not None:
            if not 1 <= port <= 65535:
                raise ConfigError(f"--port must be a number from 1 to 65535: {port}")
            config = replace(config, port=port)
        state = state_folder(env)
        folders = {"config_dir": config_folder(env), "secrets_dir": secrets_folder(env)}
        _check_certificate(config)
    except ConfigError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return EXIT_FAILED
    try:
        import uvicorn

        from onpremvault.web.access import Access
        from onpremvault.web.app import create_app
    except ModuleNotFoundError as error:
        if (error.name or "").partition(".")[0] == "onpremvault":
            raise
        print(f"ERROR: {INSTALL}", file=sys.stderr)
        return EXIT_FAILED

    family = socket.AF_INET6 if ip_address(config.host).version == 6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if config.host == "::":
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)  # also IPv4
        try:
            listener.bind((config.host, config.port))
        except OSError as error:
            print(
                f"ERROR: cannot listen on {config.host} port {config.port}: {error.strerror}",
                file=sys.stderr,
            )
            return EXIT_FAILED
        name = socket.gethostname()
        access = Access(config.allow, (*config.hosts, name) if config.https else config.hosts)
        host = f"[{config.host}]" if family == socket.AF_INET6 else config.host
        if ip_address(config.host).is_unspecified:
            host = name
        scheme = "https" if config.https else "http"
        print(f"Status page: {scheme}://{host}:{config.port}/  (Ctrl+C ends it)", flush=True)
        logging.getLogger("uvicorn").setLevel(logging.WARNING)
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(env, state, config.max_age, access=access, **folders),
                log_config=None,
                access_log=False,
                server_header=False,
                proxy_headers=False,
                lifespan="off",
                timeout_graceful_shutdown=5,
                ssl_certfile=config.cert_file,
                ssl_keyfile=config.key_file,
            )
        )
        try:
            server.run(sockets=[listener])
        except KeyboardInterrupt:
            pass
    return EXIT_OK


def _check_certificate(config: WebConfig) -> None:
    """Load the files once, for a clear message instead of a traceback."""
    if config.cert_file is None or config.key_file is None:
        return
    try:
        # With an empty password, a protected key fails instead of asking for its password.
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(
            config.cert_file, config.key_file, password=""
        )
    except (OSError, ValueError) as error:  # SSLError is an OSError
        raise ConfigError(
            f"cannot use OPV_WEB_CERT_FILE and OPV_WEB_KEY_FILE ({error}). They must be readable "
            "PEM files that belong together, and the key must have no password"
        ) from error
