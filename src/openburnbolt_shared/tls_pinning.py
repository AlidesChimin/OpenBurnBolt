# SPDX-License-Identifier: GPL-3.0-or-later
"""Pre-credential TLS 1.3 SHA-256 certificate pinning for OpenBurnBolt clients (REV-06).

Verifies BOTH:
1. Negotiated protocol is strictly TLSv1.3.
2. Peer certificate DER SHA-256 matches the pinned fingerprint IMMEDIATELY after
   the TLS handshake and BEFORE any HTTP bytes (including Authorization headers)
   are transmitted on the wire.
"""

from __future__ import annotations

import hashlib
import hmac
import socket
import ssl
from pathlib import Path
from typing import Any, Optional

try:
    import httpcore
    import httpx
except ImportError:  # Server does not require client HTTP libraries
    httpcore = None  # type: ignore[assignment]
    httpx = None  # type: ignore[assignment]


class TLSPinError(ssl.SSLError):
    """Base error raised when TLS 1.3 or certificate pin verification fails."""


class TLSPinMismatchError(TLSPinError):
    """Raised when server certificate fingerprint differs from pinned value (possible MitM)."""

    def __init__(self, expected_pin: str, observed_pin: str) -> None:
        self.expected_pin = expected_pin
        self.observed_pin = observed_pin
        super().__init__(
            f"Certificado TLS divergente do pin salvo (esperado={expected_pin[:16]}..., observado={observed_pin[:16]}...)."
        )


class TLSVersionError(TLSPinError):
    """Raised when negotiated TLS version is not TLSv1.3."""


def format_fingerprint(hex_digest: str) -> str:
    """Format a 64-char SHA-256 hex digest as AA:BB:CC:... for visual verification."""
    clean = normalize_fingerprint(hex_digest)
    return ":".join(clean[i : i + 2].upper() for i in range(0, len(clean), 2))


def normalize_fingerprint(fp: str) -> str:
    """Normalize colon-separated or uppercase SHA-256 fingerprints to 64 lowercase hex chars."""
    return fp.replace(":", "").replace(" ", "").strip().lower()


def cert_der_sha256(cert_der: bytes) -> str:
    return hashlib.sha256(cert_der).hexdigest()


def build_tls13_client_context() -> ssl.SSLContext:
    """Build a TLS 1.3-only client SSLContext for TOFU pinned connections.

    CA verification is intentionally replaced by strict SHA-256 DER pinning
    immediately after handshake (before any HTTP data is written).
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def probe_server_fingerprint(host: str, port: int, timeout: float = 5.0) -> tuple[str, str]:
    """Perform a TLS 1.3 handshake (sending 0 HTTP bytes) and return (sha256_hex, tls_version)."""
    ctx = build_tls13_client_context()
    with socket.create_connection((host, port), timeout=timeout) as raw_sock:
        with ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
            tls_version = tls_sock.version() or ""
            if tls_version != "TLSv1.3":
                raise TLSVersionError(f"Versão TLS negociada insegura: {tls_version!r} (exigido TLSv1.3).")
            cert_der = tls_sock.getpeercert(binary_form=True)
            if not cert_der:
                raise TLSPinError("Servidor não apresentou certificado TLS.")
            return cert_der_sha256(cert_der), tls_version


def _verify_ssl_object_pin(ssl_obj: Any, expected_pin: str) -> None:
    if ssl_obj is None:
        raise TLSPinError("Conexão TLS sem ssl_object disponível.")
    tls_ver = ssl_obj.version() or ""
    if tls_ver != "TLSv1.3":
        raise TLSVersionError(f"Versão TLS negociada rejeitada: {tls_ver!r} (exigido TLSv1.3).")
    cert_der = ssl_obj.getpeercert(True)
    if not cert_der:
        raise TLSPinError("Servidor não apresentou certificado no handshake TLS.")
    observed = cert_der_sha256(cert_der)
    expected = normalize_fingerprint(expected_pin)
    if not hmac.compare_digest(observed, expected):
        raise TLSPinMismatchError(expected_pin=expected, observed_pin=observed)


class _PinnedSyncStream(httpcore.NetworkStream):
    def __init__(self, inner: httpcore.NetworkStream, expected_pin: str) -> None:
        self._inner = inner
        self._expected_pin = expected_pin

    def read(self, max_bytes: int, timeout: Optional[float] = None) -> bytes:
        return self._inner.read(max_bytes, timeout=timeout)

    def write(self, buffer: bytes, timeout: Optional[float] = None) -> None:
        self._inner.write(buffer, timeout=timeout)

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> httpcore.NetworkStream:
        tls_stream = self._inner.start_tls(
            ssl_context=ssl_context,
            server_hostname=server_hostname,
            timeout=timeout,
        )
        try:
            ssl_obj = tls_stream.get_extra_info("ssl_object")
            _verify_ssl_object_pin(ssl_obj, self._expected_pin)
        except Exception:
            tls_stream.close()
            raise
        return tls_stream

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class _PinnedSyncBackend(httpcore.SyncBackend):
    def __init__(self, expected_pin: str) -> None:
        super().__init__()
        self._expected_pin = expected_pin

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        raw = super().connect_tcp(
            host=host,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        return _PinnedSyncStream(raw, self._expected_pin)


class _PinnedAsyncStream(httpcore.AsyncNetworkStream):
    def __init__(self, inner: httpcore.AsyncNetworkStream, expected_pin: str) -> None:
        self._inner = inner
        self._expected_pin = expected_pin

    async def read(self, max_bytes: int, timeout: Optional[float] = None) -> bytes:
        return await self._inner.read(max_bytes, timeout=timeout)

    async def write(self, buffer: bytes, timeout: Optional[float] = None) -> None:
        await self._inner.write(buffer, timeout=timeout)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> httpcore.AsyncNetworkStream:
        tls_stream = await self._inner.start_tls(
            ssl_context=ssl_context,
            server_hostname=server_hostname,
            timeout=timeout,
        )
        try:
            ssl_obj = tls_stream.get_extra_info("ssl_object")
            _verify_ssl_object_pin(ssl_obj, self._expected_pin)
        except Exception:
            await tls_stream.aclose()
            raise
        return tls_stream

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class _PinnedAsyncBackend(httpcore.AnyIOBackend):
    def __init__(self, expected_pin: str) -> None:
        super().__init__()
        self._expected_pin = expected_pin

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raw = await super().connect_tcp(
            host=host,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        return _PinnedAsyncStream(raw, self._expected_pin)


class PinnedSyncHTTPTransport(httpx.BaseTransport):
    """Synchronous httpx transport enforcing TLS 1.3 + pre-credential SHA-256 pin."""

    def __init__(self, expected_pin: str, retries: int = 0) -> None:
        self._pool = httpcore.ConnectionPool(
            ssl_context=build_tls13_client_context(),
            network_backend=_PinnedSyncBackend(expected_pin),
            retries=retries,
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        resp = self._pool.handle_request(req)
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_SyncResponseStream(resp.stream),
            extensions=resp.extensions,
        )

    def close(self) -> None:
        self._pool.close()


class _SyncResponseStream(httpx.SyncByteStream):
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __iter__(self):
        yield from self._inner

    def close(self) -> None:
        self._inner.close()


class PinnedAsyncHTTPTransport(httpx.AsyncBaseTransport):
    """Asynchronous httpx transport enforcing TLS 1.3 + pre-credential SHA-256 pin."""

    def __init__(self, expected_pin: str, retries: int = 0) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=build_tls13_client_context(),
            network_backend=_PinnedAsyncBackend(expected_pin),
            retries=retries,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        resp = await self._pool.handle_async_request(req)
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_AsyncResponseStream(resp.stream),
            extensions=resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


class _AsyncResponseStream(httpx.AsyncByteStream):
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def __aiter__(self):
        async for chunk in self._inner:
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


def load_pin_file(path: Path) -> Optional[str]:
    if not path.exists():
        return None
    val = normalize_fingerprint(path.read_text(encoding="utf-8"))
    return val if len(val) == 64 else None


def save_pin_file(path: Path, fingerprint: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(normalize_fingerprint(fingerprint) + "\n", encoding="utf-8")
    path.chmod(0o600)
