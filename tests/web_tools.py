"""A running status page and a visitor who has logged in."""

import os
import re
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import requests
import uvicorn

from onpremvault.local import config_folder, secrets_folder
from onpremvault.web import login
from onpremvault.web.app import create_app
from onpremvault.web.launcher import Launcher
from onpremvault.web.login import Password

PASSWORD = "correct horse battery"

browser = requests.Session()  # keeps the cookie of the last ``serve``


@contextmanager
def serve(
    launcher: Launcher | None = None,
    *,
    logged_in: bool = True,
    **options: Any,  # noqa: ANN401
) -> Iterator[str]:
    """Run the status page with the settings in the environment; yield its address."""
    secrets = secrets_folder(os.environ)
    app = create_app(
        os.environ,
        Path(os.environ["OPV_STATE_DIR"]),
        timedelta(hours=26),
        config_dir=config_folder(os.environ),
        secrets_dir=secrets,
        launcher=launcher,
        **options,
    )
    browser.cookies.clear()
    if logged_in:
        with cheap_hashes():
            Password(secrets).save(PASSWORD)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        if logged_in:
            assert log_in(url).status_code == 303
        yield url
        server.should_exit = True
        thread.join(10)


@contextmanager
def cheap_hashes() -> Iterator[None]:
    """The real cost would slow down every test; the file says what it was made with."""
    cost, login.COST = login.COST, 2**4
    try:
        yield
    finally:
        login.COST = cost


def log_in(url: str, password: str = PASSWORD, **headers: str) -> requests.Response:
    return browser.post(
        f"{url}/login",
        data={"password": password},
        headers={"Origin": url} | headers,
        allow_redirects=False,
        timeout=10,
    )


def token(url: str) -> str:
    found = re.search(r'name="token" value="([^"]+)"', browser.get(url, timeout=10).text)
    assert found
    return found[1]
