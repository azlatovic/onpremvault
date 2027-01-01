"""``opv worker`` serves the API for the admin; ``opv worker-token`` creates its token."""

import json
import socket
import sys
from collections.abc import Mapping
from ipaddress import ip_address

from onpremvault.commands import show_progress
from onpremvault.config import ConfigError, load_worker_config, state_folder
from onpremvault.history import Recorder
from onpremvault.local import secrets_folder
from onpremvault.serving import INSTALL, check_certificate, serve
from onpremvault.worker.identity import ensure_certificate, fingerprint, new_token

EXIT_OK = 0
EXIT_FAILED = 2


def run_worker(env: Mapping[str, str]) -> int:
    """Serve until Ctrl+C or SIGTERM. A running backup continues afterwards."""
    show_progress()
    try:
        config = load_worker_config(env)
        folder = secrets_folder(env)
        cert_file, key_file = ensure_certificate(folder)
        check_certificate(cert_file, key_file, f"{cert_file.name} and {key_file.name}")
        # Brings a history file of an earlier version up to date.
        Recorder.from_env(env).close()
        from onpremvault.worker.api import create_api
        from onpremvault.worker.exports import Exports

        exports = Exports(env, state_folder(env))
        exports.watch()

        serve(
            config.host,
            config.port,
            create_api(env, config, folder, exports=exports),
            cert_file,
            key_file,
            lambda address: print(f"Worker: {address}", flush=True),
        )
    except ModuleNotFoundError as error:
        if (error.name or "").partition(".")[0] == "onpremvault":
            raise
        print(f"ERROR: {INSTALL}", file=sys.stderr)
        return EXIT_FAILED
    except (ConfigError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return EXIT_FAILED
    return EXIT_OK


def run_worker_token(env: Mapping[str, str]) -> int:
    """Print what the admin needs to know this worker, as JSON for ``opv pair``."""
    try:
        config = load_worker_config(env)
        folder = secrets_folder(env)
        cert_file, _ = ensure_certificate(folder)
        address = config.host
        if ip_address(address).is_unspecified:
            address = _own_address()
        found = {
            "address": address,
            "port": config.port,
            "fingerprint": fingerprint(cert_file),
            "archive_id": env["OPV_ARCHIVE_ID"].strip(),
            "tenant_id": env["OPV_TENANT_ID"].strip(),
            "token": new_token(folder),
        }
    except (ConfigError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps(found, indent=2))
    print(
        "This contains a secret. Give it to 'opv pair' of the admin. The old token is invalid now.",
        file=sys.stderr,
    )
    return EXIT_OK


def _own_address() -> str:
    """Return the address of this computer in its network. Nothing is sent for this."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            return probe.getsockname()[0]
        except OSError as error:
            raise ConfigError("this computer has no address; set OPV_WORKER_HOST to one") from error
