"""Sending one mail, always encrypted. Errors never quote what the server or we have sent."""

import smtplib
import socket
import ssl
from email.message import EmailMessage
from email.utils import format_datetime, localtime, make_msgid

from onpremvault.notify.settings import SmtpSettings

TIMEOUT = 20.0


class MailError(Exception):
    """The mail was not sent. The message is safe to show and to log."""


def tls_context() -> ssl.SSLContext:
    """Return the usual checks: a certificate that is trusted and fits the host name."""
    return ssl.create_default_context()


def send(settings: SmtpSettings, password: str | None, subject: str, text: str) -> str:
    """Send a mail. Raises ``MailError`` if nobody gets it; otherwise returns a warning or ""."""
    if settings.user and not password:
        raise MailError("the password for the mail server is missing; enter it in the settings")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings.sender
    message["To"] = ", ".join(settings.recipients)
    message["Date"] = format_datetime(localtime())
    message["Message-ID"] = make_msgid(domain=settings.sender.rpartition("@")[2])
    message["Auto-Submitted"] = "auto-generated"  # no out-of-office replies
    message.set_content(text)
    try:
        with _connect(settings) as server:
            if settings.user:
                server.login(settings.user, password or "")
            refused = server.send_message(message)
    except (OSError, smtplib.SMTPException, ValueError) as error:
        # Without the cause: with debug logging it could show the conversation.
        raise MailError(_describe(error, settings)) from None
    return f"the server refused {len(refused)} of the recipients" if refused else ""


def _connect(settings: SmtpSettings) -> smtplib.SMTP:
    name = socket.gethostname()  # the default would look up the full name in DNS
    if settings.tls == "tls":
        return smtplib.SMTP_SSL(
            settings.host, settings.port, name, timeout=TIMEOUT, context=tls_context()
        )
    server = smtplib.SMTP(settings.host, settings.port, name, timeout=TIMEOUT)
    try:
        server.starttls(context=tls_context())
    except BaseException:
        server.close()
        raise
    return server


def _describe(error: Exception, settings: SmtpSettings) -> str:
    where = f"{settings.host}:{settings.port}"
    match error:
        case smtplib.SMTPAuthenticationError():
            return f"{where} refused the user or the password (code {error.smtp_code})"
        case smtplib.SMTPNotSupportedError():
            if settings.tls == "starttls":
                return f"{where} does not offer STARTTLS or a login that opv supports"
            return f"{where} does not offer a login that opv supports"
        case smtplib.SMTPSenderRefused():
            return f"{where} refused the sender (code {error.smtp_code})"
        case smtplib.SMTPRecipientsRefused():
            return f"{where} refused all recipients"
        case smtplib.SMTPResponseException():
            return f"{where} refused the mail (code {error.smtp_code})"
        case ssl.SSLCertVerificationError():
            return f"the certificate of {where} is not trusted: {error.verify_message}"
        case ssl.SSLError():
            return f"no encrypted connection to {where}; is the encryption mode right?"
        case TimeoutError():
            return f"{where} does not answer"
        case socket.gaierror():
            return f"the name {settings.host} cannot be found"
        case ConnectionRefusedError():
            return f"{where} refused the connection"
        case smtplib.SMTPServerDisconnected():
            return f"{where} closed the connection; is the encryption mode right?"
        case smtplib.SMTPException():
            return f"{where} gave an unexpected answer"
        case OSError():
            return f"cannot connect to {where}: {error.strerror or type(error).__name__}"
    return f"{where}: {type(error).__name__}"
