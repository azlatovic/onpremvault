"""Which workers this admin knows, and how it recognises them."""

import re
import shutil
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path

from onpremvault.local import config_folder, read_private, secrets_folder, write_private

FOLDER = "workers"

_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class Worker:
    """One worker. Everything but the token comes from a file that is not secret."""

    archive_id: str
    tenant_id: str
    address: str
    port: int
    fingerprint: str
    name: str
    token: str = field(repr=False)
    added: datetime | None = None  # known for everyone that WorkerStore loads

    @property
    def url(self) -> str:
        host = f"[{self.address}]" if ip_address(self.address).version == 6 else self.address
        return f"https://{host}:{self.port}"


def make_worker(data: Mapping[str, object], token: object) -> Worker:
    """Check the values; raises ``ValueError``. The archive ID becomes the name of a file."""
    archive_id = str(data.get("archive_id", "")).lower()
    tenant_id = str(data.get("tenant_id", ""))
    fingerprint = str(data.get("fingerprint", "")).replace(":", "").lower()
    address, port = str(data.get("address", "")), data.get("port")
    if not _ID.fullmatch(archive_id):
        raise ValueError("archive_id is not an ID")
    if not 0 < len(tenant_id) <= 100 or not tenant_id.isprintable():
        raise ValueError("tenant_id is missing")
    if not _FINGERPRINT.fullmatch(fingerprint):
        raise ValueError("fingerprint must be 64 hexadecimal digits")
    try:
        ip_address(address)
    except ValueError:
        raise ValueError("address must be an IP address") from None
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("port must be a number from 1 to 65535")
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise ValueError("token is missing or not complete")
    name = "".join(sign for sign in str(data.get("name", "")) if sign.isprintable())[:100]
    return Worker(archive_id, tenant_id, address, port, fingerprint, name or archive_id[:8], token)


class WorkerStore:
    """The files: one per worker in the settings, and one with its token in the secrets."""

    def __init__(self, config: Path, secrets: Path) -> None:
        self._settings = config / FOLDER
        self._tokens = secrets / FOLDER

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "WorkerStore":
        return cls(config_folder(env), secrets_folder(env))

    def load(self) -> list[Worker]:
        """Return all workers by name. Raises ``ValueError`` if a file is damaged."""
        workers = []
        for path in sorted(self._settings.glob("*.json")):
            data = read_private(path) or {}
            token = (read_private(self._tokens / path.name) or {}).get("token")
            try:
                worker = make_worker(data, token)
            except ValueError as error:
                raise ValueError(f"{path} is damaged or has no token: {error}") from error
            if path.stem != worker.archive_id:
                raise ValueError(f"{path} is damaged")
            workers.append(replace(worker, added=_added(path, data)))
        return sorted(workers, key=lambda worker: (worker.name, worker.archive_id))

    def save(self, worker: Worker) -> None:
        path = self._settings / f"{worker.archive_id}.json"
        values = asdict(worker)
        # Connecting it again, as an upgrade can do, does not make it a new one.
        try:
            added = _added(path, read_private(path) or {}) if path.exists() else None
        except ValueError:
            added = None  # damaged, and about to be repaired
        values["added"] = (added or worker.added or datetime.now(UTC)).isoformat()
        # The token first: a worker without one would be an error.
        write_private(self._tokens / f"{worker.archive_id}.json", {"token": values.pop("token")})
        write_private(path, values)

    def remove(self, archive_id: str) -> bool:
        """Forget a worker, also if its files are damaged. Returns whether it was known."""
        if not _ID.fullmatch(archive_id):  # it becomes the name of files
            raise ValueError("this is not the ID of an archive")
        path, token = (each / f"{archive_id}.json" for each in (self._settings, self._tokens))
        known = path.exists()
        path.unlink(missing_ok=True)  # first: a worker without a token would be an error
        token.unlink(missing_ok=True)
        return known


def forget_history(state: Path, archive_id: str) -> None:
    """Delete the admin's copy of the history of a worker that was removed."""
    if not _ID.fullmatch(archive_id):
        raise ValueError("this is not the ID of an archive")
    folder = state / FOLDER / archive_id
    if folder.exists():
        shutil.rmtree(folder)


def _added(path: Path, data: Mapping[str, object]) -> datetime:
    """Return when a worker was connected. Earlier versions did not write it into the file."""
    try:
        return datetime.fromisoformat(str(data["added"])).astimezone(UTC)
    except (KeyError, ValueError):
        return datetime.fromtimestamp(path.stat().st_mtime, UTC)
