"""The PowerShell script that prepares a tenant, filled in for one worker. It has no secrets."""

import base64
import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from importlib.resources import files

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

from onpremvault.features import FEATURES

FILE_NAME = "opv-entra-setup.ps1"

_GUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


@dataclass(frozen=True)
class Script:
    """The finished file and its hash, for comparing it after the download."""

    content: bytes
    sha256: str


def make_script(
    tenant_id: str, certificate: str, features: Iterable[str], refused: Iterable[str] = ()
) -> Script:
    """Fill in the script. Raises ``ValueError``.

    The values come from a worker, which can be taken over: only an ID, Base64 of a certificate that
    was read here, and names of our own permissions get into the script. ``refused`` are features
    that also need their fallback.
    """
    if not _GUID.fullmatch(tenant_id):
        raise ValueError("the tenant ID is not an ID")
    found = x509.load_pem_x509_certificate(certificate.encode())
    encoded = base64.b64encode(found.public_bytes(Encoding.DER)).decode()
    wanted = set(features)
    chosen = [feature for name, feature in FEATURES.items() if name in wanted]
    names = [feature.permission for feature in chosen]
    names += [f.fallback for f in chosen if f.name in set(refused) and f.fallback]
    names = list(dict.fromkeys(names))  # SharePoint and OneDrive need the same one
    if not names:
        raise ValueError("no feature is enabled")
    text = files(__package__).joinpath("entra-setup.ps1").read_text("ascii")
    for name, value in (("TenantId", tenant_id), ("Certificate", encoded)):
        text = _replace(text, f'[string]${name} = ""', f'[string]${name} = "{value}"')
    listed = ", ".join(f'"{name}"' for name in names)
    default = re.search(r"\[string\[\]\]\$Permissions = @\([^)]*\)", text)
    assert default
    text = _replace(text, default[0], f"[string[]]$Permissions = @({listed})")
    content = text.replace("\n", "\r\n").encode("ascii")
    return Script(content, hashlib.sha256(content).hexdigest())


def _replace(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1
    return text.replace(old, new)
