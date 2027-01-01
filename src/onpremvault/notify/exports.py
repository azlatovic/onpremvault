"""One mail for every export, because content has left an archive; see docs/adr/0003."""

import logging
from collections.abc import Callable
from datetime import datetime

from onpremvault.admin.answers import Export
from onpremvault.admin.client import Declined, Unusable, WorkerClient
from onpremvault.admin.pairing import Worker
from onpremvault.notify.problems import PLURALS
from onpremvault.notify.state import NotifyState

log = logging.getLogger(__name__)

MAX_NAMES = 20
REQUESTED, FAILED = "requested", "failed"  # what somebody was told about an export
KINDS = {"mail": "mailbox", "sharepoint": "site", "onedrive": "onedrive"}


def tell(
    worker: Worker,
    state: NotifyState,
    *,
    names: bool,
    name: str,
    send: Callable[[str, str], None],
    save: Callable[[], None],
) -> int:
    """Send what nobody was told yet; return how many mails. What ``send`` raises goes on."""
    try:
        _, exports = WorkerClient(worker).exports()
    except Declined:
        return 0  # an older worker has none
    except Unusable as error:
        log.warning("%s: its exports are not known now: %s", worker.name, error)
        return 0
    joined = datetime.fromisoformat(state.joined[worker.archive_id])
    prefix = f"{worker.archive_id}/"
    known = {prefix + export.id for export in exports}
    state.exports = {
        key: told
        for key, told in state.exports.items()
        if not key.startswith(prefix) or key in known  # the worker lists those of 30 days
    }
    count = 0
    for export in reversed(exports):
        told = state.exports.get(prefix + export.id)
        new = FAILED if export.state == "failed" else REQUESTED
        if told in (new, FAILED) or export.requested < joined:
            continue
        send(*_mail(export, name, names=names, again=told is not None))
        state.exports[prefix + export.id] = new
        save()
        count += 1
    return count


def _mail(export: Export, name: str, *, names: bool, again: bool) -> tuple[str, str]:
    """Return subject and text: never folders, subjects or file names."""
    failed = export.state == "failed"
    title = "an export has failed" if failed else "an export was requested"
    origin = "With 'opv export' inside the worker"
    if export.by == "admin":
        origin = f"On the status page, from {' '.join(export.client.split())}"
    lines = [f"OnPremVault: {name}", ""]
    if failed:
        lines += ["This export did not complete, so there is no file of it.", ""]
    else:
        lines += ["Somebody is copying content out of the archive.", ""]
    lines += [
        f"Time: {export.requested.astimezone():%Y-%m-%d %H:%M}",
        f"Requested: {origin}",
        f"Content: {_content(export, names=names)}",
    ]
    if export.items is not None:
        lines.append(f"Size: {export.items} items, {_size(export.size or 0)}")
    elif export.planned_items is not None:
        lines.append(f"Size: {export.planned_items} items, {_size(export.planned_size or 0)}")
    lines.append(f"Number: {export.id}")
    if not again:
        lines += [
            "",
            "If you do not know about this, change the password of the status page with "
            "'opv web-password' in its container, and turn exports off in the worker: "
            'OPV_WORKER_EXPORTS="0" in /etc/onpremvault/opv.env.',
        ]
    return f"[OnPremVault] {name}: {title}", "\n".join(lines) + "\n"


def _content(export: Export, *, names: bool) -> str:
    chosen = export.selection
    if chosen is None:
        return "not known"
    kind = KINDS[chosen.source]
    if chosen.owners is None:
        return f"all {PLURALS[kind]}"
    count = len(chosen.owners)
    if not names:
        return f"{count} {kind if count == 1 else PLURALS[kind]}"
    more = f" and {count - MAX_NAMES} more" if count > MAX_NAMES else ""
    shown = ", ".join(" ".join(owner.split()) for owner in chosen.owners[:MAX_NAMES])
    return f"{kind if count == 1 else PLURALS[kind]} {shown}{more}"


def _size(size: float) -> str:
    for unit in ("bytes", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f} {unit}"
        size /= 1024
    return f"{size:,.1f} GB"
