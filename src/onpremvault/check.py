"""``opv check``: could a backup run now? Checks Microsoft 365 and the archive's disk."""

import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from onpremvault.causes import PERMISSION, cause_of
from onpremvault.config import ConfigError, load_connection_config, load_storage_config
from onpremvault.graph.auth import (
    AuthError,
    Certificate,
    CertificateTokenSource,
    load_certificate,
    token_roles,
    with_patience,
)
from onpremvault.graph.permissions import check_permissions, is_read_only
from onpremvault.history import Recorder
from onpremvault.managed import WAITING_TEXT, describe_sources, effective_env, is_waiting
from onpremvault.storage import Archive, ArchiveError, describe_error
from onpremvault.storage.guard import size_text

EXPIRY_WARNING = timedelta(days=30)

EXIT_OK = 0
EXIT_PROBLEM = 1  # permission missing, certificate about to expire, or little free space
EXIT_CANNOT_CHECK = 2  # configuration or sign-in error, or the archive cannot be written


def run_check(env: Mapping[str, str], *, connection_only: bool = False) -> int:
    """Print the state of both sides and return the worse exit code.

    ``connection_only`` is for the regular check without anybody waiting: it does not touch the
    disk, and tries again for a while if Microsoft 365 cannot be reached.
    """
    if connection_only and is_waiting(env):
        print(WAITING_TEXT)
        return EXIT_OK
    recorder = Recorder.from_env(env)
    try:
        print("Microsoft 365")
        if connection_only:
            return check_connection(env, recorder, patient=True)
        connection = check_connection(env, recorder)
        print("\nStorage")
        return max(connection, _check_storage(env, recorder))
    finally:
        recorder.close()


def _check_storage(env: Mapping[str, str], recorder: Recorder) -> int:
    try:
        config = load_storage_config(env)
        with Archive.open(config.data_dir, config.index_dir, guard=config.guard) as archive:
            state = archive.check()
    except (ConfigError, ArchiveError, OSError) as error:
        print(f"ERROR: {describe_error(error)}", file=sys.stderr)
        return EXIT_CANNOT_CHECK
    recorder.sample("check", disk=state)
    print(f"  Archive     {config.guard.archive_id} in {config.data_dir}")
    print(f"  Disk        {state.mount.filesystem} mounted at {state.mount.path}")
    print(f"  Free space  {size_text(state.free)}")
    print("  Write test  OK")
    print(f"  Hardlinks   {'supported' if state.hardlinks else 'not supported'}")
    for warning in state.warnings:
        print(f"WARNING: {warning}")
    return EXIT_PROBLEM if state.low_space else EXIT_OK


def check_connection(env: Mapping[str, str], recorder: Recorder, *, patient: bool = False) -> int:
    def sign_in() -> frozenset[str]:
        tokens = CertificateTokenSource(
            config.tenant_id, config.client_id, certificate, config.key_file
        )
        return token_roles(tokens.get_token())

    try:
        env = effective_env(env)
        config = load_connection_config(env)
        certificate = load_certificate(config.cert_file)
        recorder.sample("check", certificate_expires=certificate.expires)
        certificate_ok = _print_certificate(certificate)
        roles = with_patience(sign_in) if patient else sign_in()
    except (ConfigError, AuthError) as error:
        if isinstance(error, AuthError):  # wrong settings say nothing about Microsoft 365
            recorder.sign_in("check", cause_of(error))
        print(f"ERROR: {error}", file=sys.stderr)
        return EXIT_CANNOT_CHECK

    print("Sign-in: OK")
    if sources := describe_sources(env):
        print(f"Changed with the status page or 'opv settings': {sources}")
    print()
    report = check_permissions(config.features, roles)
    recorder.sample("check", permissions=report)
    recorder.sign_in("check", PERMISSION if report.missing else None)
    for feature in config.features:
        state = "granted" if feature in report.granted else "MISSING"
        print(f"  {feature.name:<11} {feature.permission:<15} {state:<8} {feature.description}")
    print(f"\n{len(report.granted)} of {len(config.features)} permissions granted.")

    if report.missing:
        names = ", ".join(feature.name for feature in report.missing)
        print(f"WARNING: these features will be skipped: {names}")
    for permission in report.unneeded:
        if is_read_only(permission):
            print(f"WARNING: {permission} is granted but no enabled feature needs it")
        else:
            print(f"WARNING: {permission} is not a read-only permission; remove it from the app")
    return EXIT_OK if certificate_ok and not report.missing else EXIT_PROBLEM


def _print_certificate(certificate: Certificate) -> bool:
    """Print the certificate's details; return False if it must be replaced now."""
    now = datetime.now(UTC)
    print(f"Certificate: expires {certificate.expires:%Y-%m-%d}")
    print(f"  SHA-256 thumbprint {certificate.thumbprint}")
    if certificate.expires <= now:
        print("WARNING: the certificate has expired")
        return False
    if certificate.expires_within(EXPIRY_WARNING, now):
        print(f"WARNING: the certificate expires in {(certificate.expires - now).days} days")
        return False
    return True
