"""``opv notify``: send one mail for every new problem, and one when it is solved."""

import logging
import socket
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from onpremvault.admin.fleet import Fleet
from onpremvault.admin.pairing import Worker
from onpremvault.config import ConfigError, load_max_age, state_folder
from onpremvault.notify import exports
from onpremvault.notify.problems import find_problems, without_names
from onpremvault.notify.settings import MailStore, SmtpSettings
from onpremvault.notify.smtp import MailError, send
from onpremvault.notify.state import NotifyState, load_state, only_one, save_state

log = logging.getLogger(__name__)

MAX_LINES = 50
WAIT_SECONDS = 90.0  # for all workers together


def run_notify(
    env: Mapping[str, str], clock: Callable[[], datetime] = lambda: datetime.now(UTC)
) -> int:
    """Compare the problems with those already sent. Returns 1 if a mail could not be sent."""
    try:
        folder = state_folder(env)
        with only_one(folder) as alone:
            if not alone:
                print("Another 'opv notify' is running.")
                return 0
            return _notify(env, clock())
    except (ConfigError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


def _notify(env: Mapping[str, str], now: datetime) -> int:
    folder = state_folder(env)
    state = load_state(folder)
    state.checked = now.isoformat()
    state.since = state.since or state.checked
    max_age = load_max_age(env)
    fleet = Fleet(env, lambda: now)
    workers = fleet.workers()
    if not workers:
        save_state(folder, state)
        raise ConfigError("no worker is connected. Run: opv worker-token | opv pair")
    _adopt_older_state(state, workers)
    store = MailStore.from_env(env)
    settings = store.load()
    if settings is None:
        state.sent, state.error = {}, ""  # whoever turns mails on hears about everything
        save_state(folder, state)
        print("Mails are off. The settings are on the status page.")
        return 0

    fleet.refresh(workers, wait=WAIT_SECONDS)
    code, errors = 0, []
    for worker in workers:
        name = sender_name(settings)
        if len(workers) > 1:
            name = f"{name}, {worker.name}"

        def tell(subject: str, text: str) -> None:
            if warning := send(settings, store.password(settings), subject, text):
                log.warning("%s", warning)

        save_state(folder, state)  # as below: without it, the same mail would come every time
        try:
            count = exports.tell(
                worker,
                state,
                names=settings.names,
                name=name,
                send=tell,
                save=lambda: save_state(folder, state),
            )
        except MailError as error:
            errors.append(str(error))
            print(
                f"ERROR: {worker.name}: the mail about an export was not sent and will be tried "
                f"again: {error}",
                file=sys.stderr,
            )
            code, count = 1, 0
        if count:
            state.last_mail = now.isoformat()
            print(f"{worker.name}: sent {count} about exports.")
        since = datetime.fromisoformat(state.joined[worker.archive_id])
        sent = _sent_about(state, worker)
        found = find_problems(
            fleet.history(worker), fleet.contact(worker), max_age, now, since, sent
        )
        new = {key: text for key, text in found.problems.items() if key not in sent}
        solved = {key: text for key, text in sent.items() if found.is_solved(key)}
        # Before sending: without a place to remember it, the same mail would go out every time.
        save_state(folder, state)
        if not new and not solved:
            print(f"{worker.name}: nothing new. Open problems: {len(sent)}.")
            continue
        try:
            warning = send(
                settings, store.password(settings), *_mail(settings, name, new, solved, len(sent))
            )
        except MailError as error:
            errors.append(str(error))
            text = f"the mail was not sent and will be tried again: {error}"
            print(f"ERROR: {worker.name}: {text}", file=sys.stderr)
            code = 1
            continue
        if warning:
            log.warning("%s", warning)
            errors.append(warning)
        prefix = f"{worker.archive_id}/"
        state.sent = {
            key: text
            for key, text in state.sent.items()
            if not key.startswith(prefix) or key.removeprefix(prefix) not in solved
        } | {prefix + key: text for key, text in new.items()}
        state.last_mail = now.isoformat()
        save_state(folder, state)
        print(f"{worker.name}: sent {len(new)} new, {len(solved)} solved.")
    state.error = errors[0] if errors else ""
    save_state(folder, state)
    return code


def _adopt_older_state(state: NotifyState, workers: list[Worker]) -> None:
    """Assign what was sent before there were workers to the only one, and forget old workers."""
    ids = {worker.archive_id for worker in workers}
    if not state.joined and len(workers) == 1:
        (only,) = ids
        state.joined[only] = state.since
        state.sent = {
            key if key.partition("/")[0] == only else f"{only}/{key}": text
            for key, text in state.sent.items()
        }
    for worker in workers:
        state.joined.setdefault(worker.archive_id, state.checked)
    state.joined = {key: since for key, since in state.joined.items() if key in ids}
    state.sent = {key: text for key, text in state.sent.items() if key.partition("/")[0] in ids}
    state.exports = {key: t for key, t in state.exports.items() if key.partition("/")[0] in ids}


def _sent_about(state: NotifyState, worker: Worker) -> dict[str, str]:
    prefix = f"{worker.archive_id}/"
    return {
        key.removeprefix(prefix): text for key, text in state.sent.items() if key.startswith(prefix)
    }


def sender_name(settings: SmtpSettings) -> str:
    """Return what the mails call this installation."""
    return settings.label or socket.gethostname()


def _mail(
    settings: SmtpSettings,
    name: str,
    new: Mapping[str, str],
    solved: Mapping[str, str],
    known: int,
) -> tuple[str, str]:
    """Return subject and text."""
    counts = []
    if new:
        counts.append(f"{len(new)} new problem{'s' if len(new) > 1 else ''}")
    if solved:
        counts.append(f"{len(solved)} solved")
    lines = [f"OnPremVault: {name}", ""]
    for title, texts in (("New problems:", new), ("Solved:", solved)):
        if texts:
            shown = list(texts.values()) if settings.names else without_names(texts)
            lines += [title, *(f"- {text}" for text in shown[:MAX_LINES])]
            if len(shown) > MAX_LINES:
                lines.append(f"- and {len(shown) - MAX_LINES} more")
            lines.append("")
    if still := known - len(solved):
        lines += [f"Reported earlier and still open: {still}", ""]
    lines.append("Details are on the status page. You get one mail per problem, not one per run.")
    return f"[OnPremVault] {name}: {', '.join(counts)}", "\n".join(lines) + "\n"
