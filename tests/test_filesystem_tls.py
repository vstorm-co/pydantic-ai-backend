"""Mount admission verifies real TLS, and gives the exporter the same operator roots."""

from __future__ import annotations

import json
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import certifi
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from docker import DockerClient
from pydantic import SecretStr

from pydantic_ai_backends.remote._filesystem import (
    FilesystemMountBroker,
    FilesystemMountError,
    _Record,
)
from pydantic_ai_backends.remote._filesystem_tls import MAX_CA_BYTES, gateway_trust
from pydantic_ai_backends.remote.wire import FilesystemBinding


def authority() -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Disposable project CA")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return key, certificate


def server_certificate(
    directory: Path,
    ca_key: ec.EllipticCurvePrivateKey,
    ca: x509.Certificate,
    *,
    hostname: str = "localhost",
    expired: bool = False,
) -> ssl.SSLContext:
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)]))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=2))
        .not_valid_after(now + timedelta(days=-1 if expired else 1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    chain = directory / "server.pem"
    private_key = directory / "server-key.pem"
    chain.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    private_key.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(chain, private_key)
    return context


@contextmanager
def gateway(context: ssl.SSLContext, binding: FilesystemBinding) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps(
                {
                    "binding_id": str(binding.id),
                    "tenant": "tenant",
                    "session_name": "session",
                    "mount_path": "/project",
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://localhost:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        assert not thread.is_alive()


@pytest.mark.parametrize("failure", [None, "untrusted", "hostname", "expired"])
def test_mount_admission_verifies_operator_ca_hostname_and_expiry(
    tmp_path: Path, failure: str | None
) -> None:
    key, ca = authority()
    ca_file = tmp_path / "organization-ca.pem"
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    context = server_certificate(
        tmp_path,
        key,
        ca,
        hostname="wrong.invalid" if failure == "hostname" else "localhost",
        expired=failure == "expired",
    )
    binding = FilesystemBinding(id=uuid4(), token=SecretStr("synthetic-binding-token"))
    with gateway(context, binding) as url:
        broker = FilesystemMountBroker(
            gateway_url=url,
            image="trusted-export",
            workspace_root=str(tmp_path / "workspaces"),
            client=lambda: MagicMock(spec=DockerClient),
            ca_bundle=None if failure == "untrusted" else str(ca_file),
        )
        record = _Record(
            session_name="session",
            tenant="tenant",
            uid=1000,
            binding=binding,
            gateway_url=url,
            image="trusted-export",
        )
        assert broker.gateway_transport_ready() is (failure is None)
        if failure is None:
            broker._verify(record)
        else:
            with pytest.raises(FilesystemMountError, match="gateway refused"):
                broker._verify(record)


def test_configured_ca_extends_public_roots_without_ambient_tls_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ca = authority()
    path = tmp_path / "ca.pem"
    path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "unavailable-ambient.pem"))
    context, pem, fingerprint = gateway_trust(str(path))
    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    public = ssl.create_default_context(cafile=certifi.where()).get_ca_certs(binary_form=True)
    loaded = context.get_ca_certs(binary_form=True)
    assert set(public).issubset(loaded)
    assert ca.public_bytes(serialization.Encoding.DER) in loaded
    assert pem == path.read_text() and fingerprint is not None


@pytest.mark.parametrize("content", [b"", b"invalid", b"PRIVATE KEY", b"x" * (MAX_CA_BYTES + 1)])
def test_invalid_operator_ca_is_a_startup_error(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "ca.pem"
    path.write_bytes(content)
    with pytest.raises(ValueError, match="readable PEM CA bundle"):
        gateway_trust(str(path))


def test_readiness_is_service_authorized_and_does_not_provision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from pydantic_ai_backends.remote import server

    docker = MagicMock(spec=DockerClient)
    monkeypatch.setattr(server, "_default_docker_client", lambda: docker)
    app = server.create_app(
        server.SandboxdConfig(
            token="service",
            prewarm=False,
            workspace_root=str(tmp_path),
            persist_containers=True,
            filesystem_gateway_url="https://gateway",
            filesystem_export_image="trusted-export",
        )
    )
    probe = MagicMock(return_value=True)
    monkeypatch.setattr(FilesystemMountBroker, "gateway_transport_ready", probe)
    with TestClient(app) as client:
        assert client.get("/filesystem-readiness").status_code == 401
        assert (
            client.get(
                "/filesystem-readiness", headers={"X-Sandbox-Token": "session-token"}
            ).status_code
            == 401
        )
        probe.assert_not_called()
        response = client.get("/filesystem-readiness", headers={"X-Sandbox-Token": "service"})
        assert response.json() == {
            "configured": True,
            "gateway_transport_ready": True,
            "additional_ca": False,
        }
        probe.return_value = False
        assert not client.get(
            "/filesystem-readiness", headers={"X-Sandbox-Token": "service"}
        ).json()["gateway_transport_ready"]
    docker.containers.run.assert_not_called()
    docker.volumes.create.assert_not_called()
    docker.networks.create.assert_not_called()


def test_disabled_readiness_does_not_claim_live_mounts() -> None:
    from fastapi.testclient import TestClient

    from pydantic_ai_backends.remote.server import SandboxdConfig, create_app

    app = create_app(
        SandboxdConfig(token="service", prewarm=False), sandbox_builder=lambda *a: None
    )
    with TestClient(app) as client:
        response = client.get("/filesystem-readiness", headers={"X-Sandbox-Token": "service"})
    assert response.json() == {
        "configured": False,
        "gateway_transport_ready": False,
        "additional_ca": False,
    }


def test_ca_setting_requires_filesystem_configuration() -> None:
    from pydantic_ai_backends.remote.server import SandboxdConfig

    with pytest.raises(ValueError, match="filesystem"):
        SandboxdConfig(token="service", filesystem_ca_bundle="/operator/roots.pem")


def test_server_leaf_certificate_cannot_be_configured_as_a_ca(tmp_path: Path) -> None:
    key, ca = authority()
    server_certificate(tmp_path, key, ca)
    with pytest.raises(ValueError, match="readable PEM CA bundle"):
        gateway_trust(str(tmp_path / "server.pem"))


def test_bundle_larger_than_exec_safe_limit_is_refused_even_with_valid_certificates(
    tmp_path: Path,
) -> None:
    _, ca = authority()
    pem = ca.public_bytes(serialization.Encoding.PEM)
    path = tmp_path / "oversized-ca.pem"
    path.write_bytes(pem * (MAX_CA_BYTES // len(pem) + 1))
    with pytest.raises(ValueError, match="64 KiB"):
        gateway_trust(str(path))
