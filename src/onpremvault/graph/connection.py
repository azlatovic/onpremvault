"""Signing in with the settings of this computer."""

from collections.abc import Mapping

from onpremvault.config import load_connection_config
from onpremvault.graph.auth import CertificateTokenSource, load_certificate
from onpremvault.graph.client import GraphClient


def connect(env: Mapping[str, str]) -> GraphClient:
    """Return a client; ``env`` has the settings that apply now. Raises like a sign-in."""
    config = load_connection_config(env)
    certificate = load_certificate(config.cert_file)
    tokens = CertificateTokenSource(
        config.tenant_id, config.client_id, certificate, config.key_file
    )
    tokens.get_token()  # a refused sign-in is noticed here
    return GraphClient(tokens)
