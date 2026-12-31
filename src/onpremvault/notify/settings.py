"""The mail server. The password is kept apart from the rest and never leaves its folder."""

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from ipaddress import ip_address
from pathlib import Path

from onpremvault.local import config_folder, read_private, secrets_folder, write_private

SETTINGS_FILE = "smtp.json"
PASSWORD_FILE = "smtp-password.json"
TLS_MODES = ("starttls", "tls")
MAX_RECIPIENTS = 20
MAX_LABEL = 60

_LABEL = r"[A-Za-z0-9][A-Za-z0-9-]{0,62}"
_HOST = re.compile(rf"(?=.{{1,253}}$){_LABEL}(\.{_LABEL})*")
_ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")


@dataclass(frozen=True)
class SmtpSettings:
    """Where mails go and what they say. Nothing here is secret."""

    host: str
    port: int
    tls: str
    user: str
    sender: str
    recipients: tuple[str, ...]
    label: str = ""  # what the mails call this tenant; empty: the name of the computer
    names: bool = True  # whether mails name mailboxes and sites

    @property
    def connection(self) -> str:
        """Name what a password was entered for. For anything else it must be entered again."""
        return "\n".join((self.host.lower(), str(self.port), self.tls, self.user))


def parse_settings(form: Mapping[str, str]) -> tuple[SmtpSettings | None, list[str]]:
    """Read the settings from a form; return them, or None and every problem."""
    problems = []
    host = form.get("host", "").strip()
    if not _is_host(host):
        problems.append("Mail server: enter a host name or an IP address, without a port.")
    port = form.get("port", "").strip()
    if not (port.isascii() and port.isdigit() and 1 <= int(port[:6]) <= 65535):
        problems.append("Port: enter a number from 1 to 65535.")
    tls = form.get("tls", "")
    if tls not in TLS_MODES:
        problems.append("Encryption: choose STARTTLS or TLS.")
    user = form.get("user", "").strip()
    if len(user) > 320 or not user.isprintable():
        problems.append("User: remove line breaks and special characters.")
    sender = form.get("sender", "").strip()
    if not _ADDRESS.fullmatch(sender):
        problems.append("Sender: enter one mail address.")
    recipients = tuple(dict.fromkeys(re.split(r"[\s,;]+", form.get("recipients", "").strip())))
    if wrong := [address for address in recipients if not _ADDRESS.fullmatch(address)]:
        problems.append(
            f"Recipients: not a mail address: {', '.join(wrong)[:200]}"
            if any(wrong)
            else "Recipients: enter at least one mail address."
        )
    elif len(recipients) > MAX_RECIPIENTS:
        problems.append(f"Recipients: at most {MAX_RECIPIENTS} addresses.")
    label = form.get("label", "").strip()
    if len(label) > MAX_LABEL or not label.isprintable():
        problems.append(f"Tenant label: at most {MAX_LABEL} characters, without line breaks.")
    if problems:
        return None, problems
    names = bool(form.get("names"))
    return SmtpSettings(host, int(port), tls, user, sender, recipients, label, names), []


def _is_host(text: str) -> bool:
    try:
        return bool(ip_address(text))
    except ValueError:
        return bool(_HOST.fullmatch(text))


class MailStore:
    """The files with the settings and the password."""

    def __init__(self, config: Path, secrets: Path) -> None:
        self._settings = config / SETTINGS_FILE
        self._password = secrets / PASSWORD_FILE

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "MailStore":
        return cls(config_folder(env), secrets_folder(env))

    def load(self) -> SmtpSettings | None:
        """Return the settings, or None if there are none. Raises ``ValueError`` if damaged."""
        data = read_private(self._settings)
        if data is None:
            return None
        form = {name: str(value) for name, value in data.items() if name != "recipients"}
        recipients = data.get("recipients")
        form["recipients"] = " ".join(map(str, recipients)) if isinstance(recipients, list) else ""
        form["names"] = "yes" if data.get("names", True) else ""  # older files do not have it
        settings, problems = parse_settings(form)
        if settings is None:
            raise ValueError(f"{self._settings} is damaged: {problems[0]}")
        return settings

    def password(self, settings: SmtpSettings) -> str | None:
        """Return the password that was entered for exactly this server and user."""
        data = read_private(self._password)
        if data is None or data.get("connection") != settings.connection:
            return None
        return str(data.get("password", "")) or None

    def save(self, settings: SmtpSettings, password: str) -> None:
        """Save the settings. An empty password means the one that is stored already."""
        if password:
            # The password names its connection, so whatever happens between these two steps,
            # it is never sent to another server.
            write_private(self._password, {"connection": settings.connection, "password": password})
        elif not settings.user:
            self._password.unlink(missing_ok=True)
        write_private(self._settings, asdict(settings))

    def remove(self) -> None:
        """Turn the mails off and forget the password."""
        self._settings.unlink(missing_ok=True)
        self._password.unlink(missing_ok=True)
