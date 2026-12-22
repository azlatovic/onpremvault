"""Certificate handling and sign-in, with Entra ID replaced by a stub."""

import base64
import hashlib
import json
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import requests
from certs import write_certificate

from onpremvault.graph.auth import (
    USER_AGENT,
    AuthError,
    CertificateTokenSource,
    SignInUnavailable,
    load_certificate,
    token_roles,
)

EXPIRES = datetime(2027, 6, 30, 12, 0, tzinfo=UTC)


def make_token(claims: dict[str, Any]) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


class FakeEntra:
    """Answers the HTTP requests msal makes, and records them."""

    def __init__(self) -> None:
        self.requests: list[requests.PreparedRequest] = []
        self.timeouts: list[Any] = []
        self.token_response: dict[str, Any] = {
            "access_token": "token-1",
            "expires_in": 3600,
            "token_type": "Bearer",
        }
        self.status = 200

    def send(
        self,
        session: requests.Session,
        request: requests.PreparedRequest,
        **kwargs: Any,  # noqa: ANN401
    ) -> requests.Response:
        self.requests.append(request)
        self.timeouts.append(kwargs["timeout"])
        base = "https://login.microsoftonline.com/tenant"
        body: dict[str, Any] = {
            "issuer": f"{base}/v2.0",
            "authorization_endpoint": f"{base}/oauth2/v2.0/authorize",
            "token_endpoint": f"{base}/oauth2/v2.0/token",
            "metadata": [],
        }
        response = requests.Response()
        response.status_code = 200
        if request.method == "POST":
            body, response.status_code = self.token_response, self.status
        response._content = json.dumps(body).encode()
        response.url = str(request.url)
        response.request = request
        return response

    @property
    def sign_ins(self) -> list[requests.PreparedRequest]:
        return [request for request in self.requests if request.method == "POST"]


@pytest.fixture
def entra(monkeypatch: pytest.MonkeyPatch) -> FakeEntra:
    fake = FakeEntra()
    monkeypatch.setattr(requests.Session, "send", lambda s, r, **kw: fake.send(s, r, **kw))
    return fake


@pytest.fixture
def source(entra: FakeEntra, tmp_path: Path) -> CertificateTokenSource:
    cert_file, key_file = write_certificate(tmp_path, EXPIRES)
    return CertificateTokenSource("tenant", "client", load_certificate(cert_file), key_file)


def test_certificate_thumbprint_and_expiry(tmp_path: Path) -> None:
    cert_file, _ = write_certificate(tmp_path, EXPIRES)
    der = ssl.PEM_cert_to_DER_cert(cert_file.read_text())

    certificate = load_certificate(cert_file)

    assert certificate.thumbprint == hashlib.sha256(der).hexdigest().upper()
    assert certificate.expires == EXPIRES


@pytest.mark.parametrize(("days_left", "expected"), [(31, False), (30, True), (-1, True)])
def test_expires_within(tmp_path: Path, days_left: int, expected: bool) -> None:
    certificate = load_certificate(write_certificate(tmp_path, EXPIRES)[0])

    now = EXPIRES - timedelta(days=days_left)

    assert certificate.expires_within(timedelta(days=30), now) is expected


def test_invalid_certificate(tmp_path: Path) -> None:
    path = tmp_path / "cert.pem"
    path.write_text("not a certificate")

    with pytest.raises(AuthError, match=r"cert\.pem"):
        load_certificate(path)


def test_invalid_key_is_not_quoted(entra: FakeEntra, tmp_path: Path) -> None:
    cert_file, key_file = write_certificate(tmp_path, EXPIRES)
    key_file.write_text("SECRET-KEY-MATERIAL")

    with pytest.raises(AuthError) as exc_info:
        CertificateTokenSource(
            "tenant", "client", load_certificate(cert_file), key_file
        ).get_token()

    assert "key.pem" in str(exc_info.value)
    assert "SECRET-KEY-MATERIAL" not in str(exc_info.value)


def test_sign_in_uses_certificate_thumbprint(
    entra: FakeEntra, source: CertificateTokenSource, tmp_path: Path
) -> None:
    assert source.get_token() == "token-1"

    form = dict(part.split("=", 1) for part in str(entra.sign_ins[0].body).split("&"))
    header = json.loads(base64.urlsafe_b64decode(form["client_assertion"].split(".")[0] + "=="))
    thumbprint = base64.urlsafe_b64decode(header["x5t#S256"] + "==").hex().upper()
    assert thumbprint == load_certificate(tmp_path / "cert.pem").thumbprint


def test_every_sign_in_request_has_user_agent_and_timeout(
    entra: FakeEntra, source: CertificateTokenSource
) -> None:
    source.get_token()

    assert {request.headers["User-Agent"] for request in entra.requests} == {USER_AGENT}
    assert None not in entra.timeouts


def test_token_is_cached_until_discarded(entra: FakeEntra, source: CertificateTokenSource) -> None:
    source.get_token()
    source.get_token()
    assert len(entra.sign_ins) == 1

    entra.token_response = {**entra.token_response, "access_token": "token-2"}
    source.discard_token()

    assert source.get_token() == "token-2"


def test_refused_sign_in(entra: FakeEntra, source: CertificateTokenSource) -> None:
    entra.status = 401
    entra.token_response = {"error": "invalid_client", "error_description": "AADSTS700027"}

    with pytest.raises(AuthError, match="invalid_client: AADSTS700027"):
        source.get_token()


def test_unreachable_entra_is_a_separate_error(
    monkeypatch: pytest.MonkeyPatch, source: CertificateTokenSource
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        raise requests.ConnectionError

    monkeypatch.setattr(requests.Session, "send", fail)

    with pytest.raises(SignInUnavailable):
        source.get_token()


def test_token_roles() -> None:
    assert token_roles(make_token({"roles": ["Mail.Read", "Sites.Read.All"]})) == {
        "Mail.Read",
        "Sites.Read.All",
    }
    assert token_roles(make_token({})) == frozenset()


def test_unreadable_token_is_not_quoted() -> None:
    with pytest.raises(AuthError) as exc_info:
        token_roles("opaque-secret-token")

    assert "opaque-secret-token" not in str(exc_info.value)
