"""``opv web``: serve the status page, without HTTPS only on this computer."""

import socket
import sys
from collections.abc import Mapping
from dataclasses import replace

from onpremvault.commands import show_progress
from onpremvault.config import ConfigError, load_web_config, state_folder
from onpremvault.local import config_folder, secrets_folder
from onpremvault.serving import INSTALL, check_certificate, serve

EXIT_OK = 0
EXIT_FAILED = 2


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
        if config.cert_file and config.key_file:
            names = "OPV_WEB_CERT_FILE and OPV_WEB_KEY_FILE"
            check_certificate(config.cert_file, config.key_file, names)
    except ConfigError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return EXIT_FAILED
    try:
        import uvicorn  # noqa: F401

        from onpremvault.admin.fleet import Fleet
        from onpremvault.web.access import Access
        from onpremvault.web.app import create_app
    except ModuleNotFoundError as error:
        if (error.name or "").partition(".")[0] == "onpremvault":
            raise
        print(f"ERROR: {INSTALL}", file=sys.stderr)
        return EXIT_FAILED

    names = (*config.hosts, socket.gethostname()) if config.https else config.hosts
    app = create_app(
        Fleet(env), state, config.max_age, access=Access(config.allow, names), **folders
    )
    try:
        serve(
            config.host,
            config.port,
            app,
            config.cert_file,
            config.key_file,
            lambda address: print(f"Status page: {address}  (Ctrl+C ends it)", flush=True),
        )
    except ConfigError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return EXIT_FAILED
    return EXIT_OK
