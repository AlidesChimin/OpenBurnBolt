# SPDX-License-Identifier: GPL-3.0-or-later
"""Zero-dependency TLS SHA-256 fingerprint utilities shared by server and client."""

from __future__ import annotations

import hashlib


def normalize_fingerprint(fp: str) -> str:
    """Normalize colon-separated or uppercase SHA-256 fingerprints to 64 lowercase hex chars."""
    return fp.replace(":", "").replace(" ", "").strip().lower()


def format_fingerprint(hex_digest: str) -> str:
    """Format a 64-char SHA-256 hex digest as AA:BB:CC:... for visual verification."""
    clean = normalize_fingerprint(hex_digest)
    return ":".join(clean[i : i + 2].upper() for i in range(0, len(clean), 2))


def cert_der_sha256(cert_der: bytes) -> str:
    return hashlib.sha256(cert_der).hexdigest()
