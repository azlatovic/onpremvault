"""A real worker API with HTTPS in this process, and an admin that is paired with it."""

import os
import socket
import threading
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uvicorn
from starlette.types import ASGIApp

from onpremvault.admin.client import WorkerClient
from onpremvault.admin.pairing import Worker, WorkerStore
from onpremvault.config import WorkerConfig
from onpremvault.history import Recorder
from onpremvault.local import secrets_folder
from onpremvault.worker.api import create_api
from onpremvault.worker.identity import ensure_certificate, fingerprint, new_token
from onpremvault.worker.launcher import Launcher

ARCHIVE = "aaaaaaaa-0000-4000-8000-000000000001"


@dataclass
class Running:
    """A worker that answers on a port of this computer."""

    worker: Worker
    env: Mapping[str, str]

    @property
    def client(self) -> WorkerClient:
        return WorkerClient(self.worker)


@contextmanager
def listening(app: ASGIApp, cert_file: Path | None, key_file: Path | None) -> Iterator[int]:
    """Serve an application in a thread; yield its port."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                log_config=None,
                lifespan="off",
                ssl_certfile=cert_file,
                ssl_keyfile=key_file,
                timeout_graceful_shutdown=0,  # nothing is under way at the end
            )
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        yield listener.getsockname()[1]
        server.should_exit = True
        thread.join(10)


@contextmanager
def running_worker(
    env: MutableMapping[str, str] | None = None,
    *,
    launcher: Launcher | None = None,
    admin: str | None = None,
    name: str = "backup-1",
    **options: Any,  # noqa: ANN401
) -> Iterator[Running]:
    """Run the API with the settings in the environment, or in ``env``."""
    env = os.environ if env is None else env
    env["OPV_ARCHIVE_ID"] = env.get("OPV_ARCHIVE_ID") or ARCHIVE
    env["OPV_TENANT_ID"] = env.get("OPV_TENANT_ID") or "tenant"
    secrets = secrets_folder(env)
    cert_file, key_file = ensure_certificate(secrets)
    if (Path(env["OPV_STATE_DIR"]) / "history.sqlite").exists():
        Recorder.from_env(env).close()
    app = create_api(
        env, WorkerConfig("127.0.0.1", 0, admin), secrets, launcher=launcher, **options
    )
    with listening(app, cert_file, key_file) as port:
        yield Running(
            Worker(
                env["OPV_ARCHIVE_ID"],
                env["OPV_TENANT_ID"],
                "127.0.0.1",
                port,
                fingerprint(cert_file),
                name,
                new_token(secrets),
            ),
            env,
        )


def pair(running: Running) -> None:
    WorkerStore.from_env(os.environ).save(running.worker)


@contextmanager
def paired_worker(launcher: Launcher | None = None, **options: Any) -> Iterator[Running]:  # noqa: ANN401
    with running_worker(launcher=launcher, **options) as running:
        pair(running)
        yield running


def other_env(folder: Path, archive_id: str, **more: str) -> dict[str, str]:
    """Settings of another worker that has nothing in common with the first one."""
    return {
        "OPV_ARCHIVE_ID": archive_id,
        "OPV_TENANT_ID": "tenant-2",
        "OPV_STATE_DIR": str(folder / "state"),
        "OPV_CONFIG_DIR": str(folder / "config"),
        **more,
    }
