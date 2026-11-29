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
    context = ssl.create_default_context(cafile=certificate)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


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
    client.maximum_version = version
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


@pytest.mark.parametrize("protocol", ["-tls1", "-tls1_1"])
def test_fixture_rejects_legacy_tls_at_the_server(
    server_context: tuple[ssl.SSLContext, Path], protocol: str
) -> None:
    server, certificate = server_context
    openssl = shutil.which("openssl")
    assert openssl is not None
    # An isolated legacy client probes the server policy without weakening
    # any Python SSLContext used by the fixture or the modern clients.
    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as executor:
        listener.settimeout(3)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)

        def accept() -> str | None:
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(3)
                return serve(server, connection)

        outcome = executor.submit(accept)
        result = subprocess.run(
            [
                openssl,
                "s_client",
                protocol,
                "-connect",
                "127.0.0.1:" + str(listener.getsockname()[1]),
                "-CAfile",
                str(certificate),
                "-cipher",
                "DEFAULT:@SECLEVEL=0",
            ],
            input=b"",
            capture_output=True,
            timeout=3,
            check=False,
        )
        assert result.returncode != 0
        assert b"alert protocol version" in result.stderr.lower()
        assert outcome.result(timeout=3) == "UNSUPPORTED_PROTOCOL"
