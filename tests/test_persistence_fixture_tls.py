"""The disposable login origin accepts modern TLS and refuses legacy handshakes."""

import shutil
import socket
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from benchmarks.managed_environments.persistence_fixture import fixture_tls_context


@pytest.fixture
def server_context(tmp_path: Path) -> tuple[ssl.SSLContext, Path]:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("The HTTPS benchmark fixture requires openssl")
    certificate, private_key = tmp_path / "certificate.pem", tmp_path / "private-key.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(private_key),
            "-out",
            str(certificate),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return fixture_tls_context(certificate, private_key), certificate


def client_context(certificate: Path) -> ssl.SSLContext:
    return ssl.create_default_context(cafile=certificate)


def serve(context: ssl.SSLContext, connection: socket.socket) -> str | None:
    try:
        with context.wrap_socket(connection, server_side=True) as secured:
            return secured.version()
    except ssl.SSLError as exc:
        return exc.reason


@pytest.mark.parametrize("version", [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3])
def test_fixture_negotiates_modern_tls(
    server_context: tuple[ssl.SSLContext, Path], version: ssl.TLSVersion
) -> None:
    if version == ssl.TLSVersion.TLSv1_3 and not ssl.HAS_TLSv1_3:
        pytest.skip("This OpenSSL has no TLS 1.3")
    server, certificate = server_context
    client = client_context(certificate)
    client.minimum_version = client.maximum_version = version
    left, right = socket.socketpair()
    with left, right, ThreadPoolExecutor(max_workers=1) as executor:
        left.settimeout(3)
        right.settimeout(3)
        result = executor.submit(serve, server, left)
        with client.wrap_socket(right, server_hostname="localhost") as secured:
            assert secured.version() == (
                "TLSv1.3" if version == ssl.TLSVersion.TLSv1_3 else "TLSv1.2"
            )
        assert result.result(timeout=3) in {"TLSv1.2", "TLSv1.3"}


@pytest.mark.parametrize("legacy", [ssl.TLSVersion.TLSv1, ssl.TLSVersion.TLSv1_1])
def test_fixture_rejects_legacy_tls_at_the_server(
    server_context: tuple[ssl.SSLContext, Path], legacy: ssl.TLSVersion
) -> None:
    server, certificate = server_context
    client = client_context(certificate)
    # Enable legacy ciphers only on the test client so the server, not local
    # OpenSSL client defaults, is what refuses the obsolete protocol.
    client.set_ciphers("DEFAULT:@SECLEVEL=0")
    with pytest.warns(DeprecationWarning):
        client.minimum_version = client.maximum_version = legacy
    left, right = socket.socketpair()
    with left, right, ThreadPoolExecutor(max_workers=1) as executor:
        left.settimeout(3)
        right.settimeout(3)
        result = executor.submit(serve, server, left)
        with pytest.raises(ssl.SSLError):
            client.wrap_socket(right, server_hostname="localhost")
        assert result.result(timeout=3) == "UNSUPPORTED_PROTOCOL"
