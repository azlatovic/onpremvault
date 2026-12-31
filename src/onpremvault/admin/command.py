"""``opv pair`` connects the admin with a worker; ``opv workers`` shows all of them."""

import json
import sys
import time
from collections.abc import Mapping

from onpremvault.admin.client import NOT_REACHED, Declined, Unusable, WorkerClient
from onpremvault.admin.fleet import Fleet
from onpremvault.admin.pairing import WorkerStore, forget_history, make_worker
from onpremvault.config import ConfigError, state_folder
from onpremvault.entra.links import Links

EXIT_OK = 0
EXIT_PROBLEM = 1
EXIT_FAILED = 2
MAX_INPUT = 10_000
PATIENCE = 20.0  # a worker that was just started may need a moment


def run_pair(env: Mapping[str, str], address: str | None = None) -> int:
    """Read what ``opv worker-token`` printed, try it, and store it only if it works."""
    try:
        store = WorkerStore.from_env(env)
        try:
            data = json.loads(sys.stdin.read(MAX_INPUT))
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ValueError("the input is not the output of 'opv worker-token'")
        if address:
            data["address"] = address
        data.pop("name", None)
        worker = make_worker(data, data.get("token"))
        info = _ask(WorkerClient(worker))
        store.save(make_worker(data | {"name": info["host"]}, data["token"]))
    except Unusable as error:
        print(f"ERROR: the worker was not added: {error}", file=sys.stderr)
        return EXIT_FAILED
    except (ConfigError, Declined, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return EXIT_FAILED
    print(f"Connected with {info['host']}, opv {info['version']}.")
    return EXIT_OK


def _ask(client: WorkerClient) -> dict[str, str]:
    end = time.monotonic() + PATIENCE
    while True:
        try:
            return client.info()
        except Unusable as error:
            if str(error) != NOT_REACHED or time.monotonic() > end:
                raise
        time.sleep(0.5)


def run_unpair(env: Mapping[str, str], archive_id: str, *, history: bool = False) -> int:
    """Forget a worker. It is not asked, so this also works when it is off."""
    archive_id = archive_id.lower()
    try:
        known = WorkerStore.from_env(env).remove(archive_id)
        if history:
            forget_history(state_folder(env), archive_id)
    except (ConfigError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return EXIT_FAILED
    print("The worker is forgotten." if known else "This worker is not connected.")
    return EXIT_OK


def run_workers(env: Mapping[str, str]) -> int:
    """Ask every worker and print one line for each."""
    try:
        fleet = Fleet(env)
        workers = fleet.workers()
    except (ConfigError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return EXIT_FAILED
    if not workers:
        print("There is no worker yet. Connect one: opv worker-token | opv pair", file=sys.stderr)
        return EXIT_FAILED
    fleet.refresh(workers, wait=60.0)
    code = EXIT_OK
    for worker in workers:
        contact = fleet.contact(worker)
        good = fleet.status(worker) is not None and not contact.problem
        text = "OK" if good else contact.problem or "it did not answer in time"
        code = code if good else EXIT_PROBLEM
        print(f"{worker.name}  {worker.address}:{worker.port}  archive {worker.archive_id}  {text}")
    return code


def run_script_link(env: Mapping[str, str], archive_id: str | None = None) -> int:
    """Print the path of a new link for the setup script of one worker."""
    try:
        workers = WorkerStore.from_env(env).load()
        chosen = [w for w in workers if archive_id is None or w.archive_id == archive_id.lower()]
        if len(chosen) != 1:
            known = "".join(f"\n  {worker.archive_id}  {worker.name}" for worker in workers)
            raise ValueError(f"name one of the workers by its archive ID:{known or ' none'}")
        token = Links(state_folder(env)).create(chosen[0].archive_id)
    except (ConfigError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return EXIT_FAILED
    print(f"/script/{token}")
    text = "Open this path at the address of the status page. It works once, for an hour."
    print(text, file=sys.stderr)
    return EXIT_OK
