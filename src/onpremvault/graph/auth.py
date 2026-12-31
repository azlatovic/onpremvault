"""Certificate sign-in to Microsoft Graph (client credentials)."""

import base64
import binascii
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import msal
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from requests.adapters import HTTPAdapter

from onpremvault import __version__

USER_AGENT = f"OnPremVault/{__version__}"
AUTHORITY = "https://login.microsoftonline.com"
SCOPES = ["https://graph.microsoft.com/.default"]
SIGN_IN_TIMEOUT = (10.0, 60.0)
PAUSES = (10, 30, 60)

log = logging.getLogger(__name__)


class AuthError(Exception):
    """Sign-in is impossible: unusable certificate or key, or refused by Entra ID."""


class CertificateProblem(AuthError):
    """The certificate or its private key is missing, damaged or expired."""


class SignInUnavailable(AuthError):
    """Entra ID could not be reached or failed; trying again later may help."""


class TokenSource(Protocol):
    """Where the Graph client gets its access tokens."""

    def get_token(self) -> str:
        """Return a valid access token, from cache when possible."""
        ...

    def discard_token(self) -> None:
        """Forget the cached token, so the next call signs in again."""
        ...


@dataclass(frozen=True)
class Certificate:
    """The public certificate registered in Entra ID."""

    pem: str
    thumbprint: str
    expires: datetime

    def expires_within(self, period: timedelta, now: datetime) -> bool:
        """Tell whether the certificate is expired or will be after ``period``."""
        return self.expires - now <= period


def load_certificate(path: Path) -> Certificate:
    """Read the public certificate (PEM) and compute its SHA-256 thumbprint."""
    try:
        pem = path.read_text(encoding="utf-8")
        cert = x509.load_pem_x509_certificate(pem.encode())
    except (OSError, ValueError) as error:
        raise CertificateProblem(f"Cannot read a PEM certificate from {path}") from error
    return Certificate(
        pem=pem,
        thumbprint=cert.fingerprint(hashes.SHA256()).hex().upper(),
        expires=cert.not_valid_after_utc,
    )


class CertificateTokenSource:
    """Access tokens from Entra ID, cached by msal. Safe to share between threads."""

    def __init__(
        self, tenant_id: str, client_id: str, certificate: Certificate, key_file: Path
    ) -> None:
        self._lock = threading.Lock()
        self._expires = certificate.expires
        try:
            private_key = key_file.read_text(encoding="utf-8")
        except (OSError, ValueError) as error:
            raise CertificateProblem(f"Cannot read the private key {key_file}") from error
        try:
            self._app = msal.ConfidentialClientApplication(
                client_id,
                authority=f"{AUTHORITY}/{tenant_id}",
                # Without an explicit thumbprint msal uses the certificate's SHA-256.
                client_credential={
                    "private_key": private_key,
                    "public_certificate": certificate.pem,
                },
                http_client=_SignInSession(),
            )
        except requests.RequestException as error:
            raise SignInUnavailable(f"Cannot reach {AUTHORITY}: {type(error).__name__}") from error
        except (ValueError, TypeError):
            # The cause is dropped on purpose: it could quote key material.
            raise AuthError(
                "msal rejected the sign-in settings; check OPV_TENANT_ID and that "
                f"{key_file} is an unencrypted PEM private key matching the certificate"
            ) from None

    def get_token(self) -> str:
        """Return a valid access token, signing in when the cached one has expired."""
        try:
            with self._lock:
                result: dict[str, Any] = self._app.acquire_token_for_client(scopes=SCOPES)
        except requests.RequestException as error:
            raise SignInUnavailable(f"Cannot reach {AUTHORITY}: {type(error).__name__}") from error
        token = result.get("access_token")
        if not token:
            text = f"Sign-in failed: {result.get('error')}: {result.get('error_description')}"
            # Entra ID says so only in its text.
            expired = self._expires <= datetime.now(UTC)
            raise CertificateProblem(text) if expired else AuthError(text)
        return token

    def discard_token(self) -> None:
        """Forget the cached token, so the next call signs in again."""
        with self._lock:
            self._app.remove_tokens_for_client()


class _SignInSession(requests.Session):
    """HTTP session for msal: our User-Agent, a timeout and one connection retry."""

    def __init__(self) -> None:
        super().__init__()
        self.headers["User-Agent"] = USER_AGENT
        self.mount("https://", HTTPAdapter(max_retries=1))

    def request(self, *args: Any, **kwargs: Any) -> requests.Response:  # noqa: ANN401
        kwargs.setdefault("timeout", SIGN_IN_TIMEOUT)
        return super().request(*args, **kwargs)


def with_patience[T](sign_in: Callable[[], T], sleep: Callable[[float], object] = time.sleep) -> T:
    """Sign in, and try again after a while if Entra ID cannot be reached.

    A short interruption at night should not cost a whole backup, or cause a mail.
    """
    for pause in PAUSES:
        try:
            return sign_in()
        except SignInUnavailable as error:
            log.warning("%s; trying again in %d s", error, pause)
            sleep(pause)
    return sign_in()


def token_roles(token: str) -> frozenset[str]:
    """Return the application permissions in a token's ``roles`` claim.

    The signature is not verified: the result is only shown to the user, Graph itself
    decides what the token may do.
    """
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return frozenset(claims.get("roles", []))
    except (IndexError, ValueError, binascii.Error, AttributeError, TypeError):
        raise AuthError("The access token has an unexpected format") from None
