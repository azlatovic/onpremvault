"""What a worker proves itself with, a certificate, and what it accepts, a token."""

import fcntl
import hashlib
import hmac
import os
import secrets
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from onpremvault.local import FOLDER_MODE, read_private, write_private

CERT_FILE = "worker-cert.pem"
KEY_FILE = "worker-key.pem"
TOKEN_FILE = "worker-token.json"
VALID = timedelta(days=3650)


def ensure_certificate(secrets_dir: Path) -> tuple[Path, Path]:
    """Return certificate and key of the API; create them the first time.

    The admin compares the fingerprint, so the name in it does not matter.
    """
    cert_file, key_file = secrets_dir / CERT_FILE, secrets_dir / KEY_FILE
    if cert_file.exists() and key_file.exists():
        return cert_file, key_file
    secrets_dir.mkdir(FOLDER_MODE, parents=True, exist_ok=True)
    # 'opv worker' and 'opv worker-token' may both be the first; they must get the same one.
    descriptor = os.open(secrets_dir / "worker-cert.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if not (cert_file.exists() and key_file.exists()):
            _create_certificate(cert_file, key_file)
    finally:
        os.close(descriptor)
    return cert_file, key_file


def _create_certificate(cert_file: Path, key_file: Path) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, socket.gethostname()[:64])])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + VALID)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    # The certificate comes last: until it exists, both are made again.
    cert_file.unlink(missing_ok=True)
    _write(
        key_file,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    _write(cert_file, certificate.public_bytes(serialization.Encoding.PEM))


def _write(path: Path, content: bytes) -> None:
    temporary = path.with_name(f"{path.name}.new")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as file:
        file.write(content)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


def fingerprint(cert_file: Path) -> str:
    """Return the SHA-256 fingerprint of a certificate, as 64 hexadecimal digits."""
    certificate = x509.load_pem_x509_certificate(cert_file.read_bytes())
    return certificate.fingerprint(hashes.SHA256()).hex()


def new_token(secrets_dir: Path) -> str:
    """Create a token; the old one is invalid at once. Only its hash is stored."""
    token = secrets.token_urlsafe(32)
    write_private(secrets_dir / TOKEN_FILE, {"sha256": _hash(token)})
    return token


def is_token(secrets_dir: Path, token: str) -> bool:
    """Compare a token with the stored hash, in a time that tells nothing about it."""
    try:
        data = read_private(secrets_dir / TOKEN_FILE) or {}
    except (OSError, ValueError):
        return False
    stored = str(data.get("sha256", ""))
    return hmac.compare_digest(_hash(token).encode(), stored.encode())


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
