"""Operator-owned extra CA roots, shared by mount admission and the export helper."""

import hashlib
import ssl
from pathlib import Path

import certifi
from cryptography import x509

# Linux limits each execve environment string to 128 KiB. This leaves room
# for the variable name and avoids admitting a bundle the exporter cannot receive.
MAX_CA_BYTES = 65_536


def gateway_trust(bundle: str | None) -> tuple[ssl.SSLContext | bool, str | None, str | None]:
    """Add configured CA certificates to public roots; refuse invalid configuration at startup."""
    if bundle is None:
        return True, None, None
    try:
        with Path(bundle).open("rb") as stream:
            raw = stream.read(MAX_CA_BYTES + 1)
        if not raw or len(raw) > MAX_CA_BYTES or b"PRIVATE KEY" in raw:
            raise ValueError("Invalid CA bundle")
        certificates = x509.load_pem_x509_certificates(raw)
        if not certificates or not all(
            certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
            for certificate in certificates
        ):
            raise ValueError("Expected CA certificates")
        pem = raw.decode("ascii")
        context = ssl.create_default_context(cafile=certifi.where())
        context.load_verify_locations(cadata=pem)
    except (OSError, ValueError, x509.ExtensionNotFound):
        raise ValueError(
            "filesystem_ca_bundle must name a readable PEM CA bundle without private keys "
            "and no larger than 64 KiB"
        ) from None
    return context, pem, hashlib.sha256(raw).hexdigest()
