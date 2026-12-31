"""A running status page and a visitor who has logged in."""

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from pathlib import Path
from typing import Any

import requests
from worker_tools import listening, paired_worker

from onpremvault.admin.fleet import Fleet
from onpremvault.local import config_folder, secrets_folder
from onpremvault.web import login
from onpremvault.web.app import create_app
from onpremvault.web.login import Password
from onpremvault.worker.launcher import Launcher

PASSWORD = "correct horse battery"

browser = requests.Session()  # keeps the cookie of the last ``serve``


@contextmanager
def serve(
    launcher: Launcher | None = None,
    *,
    logged_in: bool = True,
    with_worker: bool = True,
    **options: Any,  # noqa: ANN401
) -> Iterator[str]:
    """Run a worker and the status page with the settings in the environment; yield its address."""
    with paired_worker(launcher) if with_worker else nullcontext():
        with serve_page(logged_in=logged_in, **options) as url:
            yield url


@contextmanager
def serve_page(*, logged_in: bool = True, **options: Any) -> Iterator[str]:  # noqa: ANN401
    """Run only the status page, for the workers that are paired already."""
    secrets = secrets_folder(os.environ)
    app = create_app(
        Fleet(os.environ),
        Path(os.environ["OPV_STATE_DIR"]),
        timedelta(hours=26),
        config_dir=config_folder(os.environ),
        secrets_dir=secrets,
        **options,
    )
    browser.cookies.clear()
    if logged_in:
        with cheap_hashes():
            Password(secrets).save(PASSWORD)
    with listening(app, None, None) as port:
        url = f"http://127.0.0.1:{port}"
        if logged_in:
            assert log_in(url).status_code == 303
        yield url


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
