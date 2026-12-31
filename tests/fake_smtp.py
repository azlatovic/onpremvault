"""A small mail server with TLS. It accepts one user and remembers all mails."""

import base64
import ipaddress
import socket
import ssl
import threading
from datetime import UTC, datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


class FakeSmtp:
    """Speaks just enough SMTP. ``mode`` is what the server offers: starttls, tls or plain."""

    USER, PASSWORD = "reports@example.com", "smtp-secret-1"

    def __init__(self, folder: Path, mode: str = "starttls") -> None:
        self.mode = mode
        self.mails: list[EmailMessage] = []
        self.recipients: list[list[str]] = []
        self.plain: list[bytes] = []  # everything that was sent without encryption
        self.logins = 0
        self.refuse_all = self.needs_login = False
        self.refused: set[str] = set()
        self.certificate = folder / "smtp.pem"
        _write_certificate(self.certificate)
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(self.certificate)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]

    def context(self) -> ssl.SSLContext:
        """The checks of a client that trusts this server."""
        return ssl.create_default_context(cafile=str(self.certificate))

    def __enter__(self) -> "FakeSmtp":
        threading.Thread(target=self._serve, daemon=True).start()
        return self

    def __exit__(self, *_: object) -> None:
        self._listener.shutdown(socket.SHUT_RDWR)  # wakes up accept
        self._listener.close()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._quietly, args=(connection,), daemon=True).start()

    def _quietly(self, connection: socket.socket) -> None:
        connection.settimeout(10)
        try:
            self._talk(connection)
        except (OSError, ValueError):
            pass
        finally:
            connection.close()

    def _talk(self, connection: socket.socket) -> None:
        secure = self.mode == "tls"
        if secure:
            connection = self._context.wrap_socket(connection, server_side=True)
        reader = connection.makefile("rb")

        def say(text: str) -> None:
            connection.sendall(text.encode() + b"\r\n")

        say("220 fake")
        to: list[str] = []
        known = False
        while line := reader.readline():
            if not secure:
                self.plain.append(line)
            word, _, rest = line.decode().strip().partition(" ")
            match word.upper():
                case "EHLO":
                    if self.mode == "starttls" and not secure:
                        say("250-fake\r\n250 STARTTLS")
                    else:
                        say("250-fake\r\n250 AUTH PLAIN")
                case "STARTTLS":
                    say("220 go")
                    connection = self._context.wrap_socket(connection, server_side=True)
                    reader, secure = connection.makefile("rb"), True
                case "AUTH":
                    self.logins += 1
                    given = base64.b64decode(rest.partition(" ")[2]).split(b"\0")[1:]
                    known = given == [self.USER.encode(), self.PASSWORD.encode()]
                    say("235 ok" if known else f"535 no: {rest}")
                case "MAIL" if self.refuse_all or (self.needs_login and not known):
                    say("550 geheim: not from you")
                case "MAIL":
                    to = []
                    say("250 ok")
                case "RCPT":
                    address = rest.partition("<")[2].partition(">")[0]
                    if address in self.refused:
                        say("550 geheim: unknown")
                    else:
                        to.append(address)
                        say("250 ok")
                case "DATA":
                    say("354 go")
                    data = b""
                    while (line := reader.readline()) != b".\r\n":
                        data += line[1:] if line.startswith(b"..") else line
                    self.mails.append(message_from_bytes(data, policy=policy.default))  # type: ignore[arg-type]
                    self.recipients.append(to)
                    say("250 ok")
                case "QUIT":
                    say("221 bye")
                    return
                case _:
                    say("250 ok")


def _write_certificate(path: Path) -> None:
    """Create a certificate that signs itself, for 127.0.0.1 only."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fake smtp")])
    now = datetime.now(UTC)
    address = x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
    identifier = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    usage = dict.fromkeys(
        (
            *("content_commitment", "key_encipherment", "data_encipherment", "key_agreement"),
            *("crl_sign", "encipher_only", "decipher_only"),
        ),
        False,
    )
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([address]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(digital_signature=True, key_cert_sign=True, **usage), critical=True
        )
        .add_extension(identifier, critical=False)
        .sign(key, hashes.SHA256())
    )
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
