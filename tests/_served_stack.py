"""A disposable served stack: the released Vuoro service over a synthetic SQLite store.

Run as a program, it serves on a free loopback port until it is stopped.  The
state directory holds ``tokens.json``, read again on every request, so a test
revokes a credential the way a server does: between two calls.  Never imported
by product code.
"""

from __future__ import annotations

import json
from pathlib import Path
import socket
import sqlite3
import sys

REPO_ID = "onboarding-fixture"
ENVIRONMENT = "disposable-onboarding"


class _Store(sqlite3.Connection):
    """A local store that offers the operations of a current shared one."""

    remote_schema_version = 0


def write_certificate(directory: Path) -> tuple[Path, Path]:
    """Write a throwaway loopback certificate; a served profile must use https."""
    from datetime import datetime, timedelta, timezone
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "disposable")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1)).not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(
            [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    key_path, certificate_path = directory / "key.pem", directory / "certificate.pem"
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    return key_path, certificate_path


def main(state_dir: str, *missing_operations: str) -> None:
    import uvicorn
    from vuoro_service.app import ServiceSettings, create_app
    from vuoro_service.catalog import CatalogRegistry
    from vuoro_service.identity import Identity, IdentityResolutionError

    from sprintctl import db, vuoro_adapter
    from sprintctl.application import WorkApplication
    from sprintctl.pg_migrations import CURRENT_SCHEMA_VERSION

    root = Path(state_dir)
    _Store.remote_schema_version = CURRENT_SCHEMA_VERSION
    store = sqlite3.connect(root / "server.db", factory=_Store, check_same_thread=False)
    store.row_factory = sqlite3.Row
    db.init_db(store)

    class Revoked(IdentityResolutionError):
        # A gateway in front of the service may answer with this code.
        code = "identity-revoked"

    def resolve(request) -> Identity:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        entry = json.loads((root / "tokens.json").read_text()).get(token)
        if entry is None:
            raise IdentityResolutionError("a valid bearer identity is required")
        if entry.get("revoked"):
            raise Revoked("the bearer token is expired or revoked")
        return Identity(
            actor=entry["actor"], environment=ENVIRONMENT, repo_ids=frozenset(entry["repo_ids"]),
            authorities=frozenset(entry["authorities"]),
        )

    published = vuoro_adapter.catalog_operation_specs
    vuoro_adapter.catalog_operation_specs = lambda **kwargs: tuple(
        spec for spec in published(**kwargs) if spec["name"] not in missing_operations
    )
    registry = CatalogRegistry()
    vuoro_adapter.register_work_catalog(registry, WorkApplication(
        repo_id=REPO_ID, store=store, backend=db,
        ingest_records=lambda records: [], arbitrate_command=lambda *args: None,
        list_records=lambda after, limit: [], list_decisions=lambda after, limit: [],
    ))
    app = create_app(
        settings=ServiceSettings(
            environment_name=ENVIRONMENT, environment_class="development",
            compatibility_state="compatible",
        ),
        registry=registry, identity_resolver=resolve,
    )
    listener = socket.create_server(("127.0.0.1", 0))
    print(listener.getsockname()[1], flush=True)
    uvicorn.Server(uvicorn.Config(
        app, log_level="warning",
        ssl_keyfile=str(root / "key.pem"), ssl_certfile=str(root / "certificate.pem"),
    )).run(sockets=[listener])


if __name__ == "__main__":
    main(*sys.argv[1:])
