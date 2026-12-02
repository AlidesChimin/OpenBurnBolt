# SPDX-License-Identifier: GPL-3.0-or-later
"""TLS 1.3 strict enforcement for Uvicorn 0.27.1 (Ubuntu 24.04) and ECDSA cert generation (REV-06)."""

from __future__ import annotations

import datetime
import ipaddress
import ssl
from pathlib import Path

import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from openburnbolt_shared.tls_utils import cert_der_sha256, format_fingerprint


def ensure_self_signed_cert(
    cert_path: Path,
    key_path: Path,
    hostname: str = "openburnbolt.local",
) -> str:
    """Create a self-signed ECDSA P-256 certificate if missing; return SHA-256 hex fingerprint."""
    if cert_path.exists() and key_path.exists():
        return cert_fingerprint_from_file(cert_path)

    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.mkdir(parents=True, exist_ok=True)

    private_key = ec.generate_private_key(ec.SECP256R1())
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, hostname),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "OpenBurnBolt Server"),
        ]
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    san_entries: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
        x509.IPAddress(ipaddress.IPv6Address("::1")),
    ]
    if hostname and hostname != "localhost":
        san_entries.append(x509.DNSName(hostname))

    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(private_key, hashes.SHA256())
    )

    key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)

    key_path.write_bytes(key_pem)
    key_path.chmod(0o600)
    cert_path.write_bytes(cert_pem)
    cert_path.chmod(0o644)

    return cert_der_sha256(cert.public_bytes(serialization.Encoding.DER))


def cert_fingerprint_from_file(cert_path: Path) -> str:
    """Compute SHA-256 hex fingerprint of the DER bytes of a PEM certificate file."""
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    return cert_der_sha256(cert.public_bytes(serialization.Encoding.DER))


def formatted_cert_fingerprint(cert_path: Path) -> str:
    return format_fingerprint(cert_fingerprint_from_file(cert_path))


class StrictTLS13Config(uvicorn.Config):
    """Uvicorn Config subclass enforcing TLS 1.3 on Ubuntu 24.04's Uvicorn 0.27.1 (workers=1).

    Uvicorn 0.27.1 does not expose `ssl_context_factory` (added in 0.47.0). Setting
    `config.ssl.minimum_version = ssl.TLSVersion.TLSv1_3` immediately after `super().load()`
    guarantees OpenSSL rejects TLS 1.0/1.1/1.2 fail-closed at the socket layer.
    """

    def load(self) -> None:
        super().load()
        if self.is_ssl:
            if self.ssl is None:
                raise RuntimeError("Fail-closed: contexto SSL não foi inicializado pelo Uvicorn.")
            if not getattr(ssl, "HAS_TLSv1_3", False):
                raise RuntimeError("Fail-closed: OpenSSL local não possui suporte a TLS 1.3.")
            self.ssl.minimum_version = ssl.TLSVersion.TLSv1_3
            self.ssl.maximum_version = ssl.TLSVersion.TLSv1_3
            self.ssl.options |= getattr(ssl, "OP_NO_RENEGOTIATION", 0)
            if self.ssl.minimum_version != ssl.TLSVersion.TLSv1_3:
                raise RuntimeError("Fail-closed: falha ao impor TLSv1.3 como versão mínima.")
