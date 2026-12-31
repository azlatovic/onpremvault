"""``opv notify``: send one mail for every new problem, and one when it is solved."""

import logging
import socket
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from onpremvault.config import ConfigError, state_folder
from onpremvault.notify.problems import find_problems, without_names
from onpremvault.notify.settings import MailStore, SmtpSettings
from onpremvault.notify.smtp import MailError, send
from onpremvault.notify.state import load_state, only_one, save_state

log = logging.getLogger(__name__)

MAX_LINES = 50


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
    store = MailStore.from_env(env)
    settings = store.load()
    if settings is None:
        state.sent, state.error = {}, ""  # whoever turns mails on hears about everything
        save_state(folder, state)
        print("Mails are off. The settings are on the status page.")
        return 0

    found = find_problems(env, now, datetime.fromisoformat(state.since), state.sent)
    new = {key: text for key, text in found.problems.items() if key not in state.sent}
    solved = {key: text for key, text in state.sent.items() if found.is_solved(key)}
    # Before sending: without a place to remember it, the same mail would go out every time.
    save_state(folder, state)
    if not new and not solved:
        state.error = ""
        save_state(folder, state)
        print(f"Nothing new. Open problems: {len(state.sent)}.")
        return 0
    try:
        warning = send(
            settings, store.password(settings), *_mail(settings, new, solved, len(state.sent))
        )
    except MailError as error:
        state.error = str(error)
        save_state(folder, state)
        print(f"ERROR: the mail was not sent and will be tried again: {error}", file=sys.stderr)
        return 1
    if warning:
        log.warning("%s", warning)
    state.sent = {key: text for key, text in state.sent.items() if key not in solved} | new
    state.last_mail, state.error = now.isoformat(), warning
    save_state(folder, state)
    print(f"Sent: {len(new)} new, {len(solved)} solved.")
    return 0


def sender_name(settings: SmtpSettings) -> str:
    """Return what the mails call this installation."""
    return settings.label or socket.gethostname()


def _mail(
    settings: SmtpSettings, new: Mapping[str, str], solved: Mapping[str, str], known: int
) -> tuple[str, str]:
    """Return subject and text."""
    name = sender_name(settings)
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
