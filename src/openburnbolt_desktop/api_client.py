# SPDX-License-Identifier: GPL-3.0-or-later
"""OpenBurnBolt Desktop HTTPS TLS 1.3 pinned API client and GNOME Keyring secret helper."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import httpx

from openburnbolt_shared.schemas import (
    CreateStagingRequest,
    CreateTokenRequest,
    CreateTokenResponse,
    DiscTreeResponse,
    DriveStatusResponse,
    EraseMode,
    MediaProfile,
    MediaStatus,
    OperationType,
    OperationView,
    Role,
    SimulateMediaRequest,
    StagingResponse,
    StartOperationRequest,
    StatusSummaryResponse,
    TokenSummary,
)
from openburnbolt_shared.tls_pinning import (
    PinnedSyncHTTPTransport,
    TLSPinMismatchError,
    format_fingerprint,
    load_pin_file,
    normalize_fingerprint,
    probe_server_fingerprint,
    save_pin_file,
)
from openburnbolt_shared.validation import sha256_file

KEYRING_ATTRS = {"application": "openburnbolt-desktop", "kind": "api-token"}


@dataclass
class ClientSettings:
    host: str = "127.0.0.1"
    port: int = 8743
    token: str = ""
    pin_sha256: str = ""
    keyring_used: bool = False


class ClientConfigStore:
    """Persists server host/port, TLS SHA-256 pin, and stores token in GNOME Keyring (fallback 0600)."""

    def __init__(self, config_dir: Optional[Path] = None) -> None:
        base = config_dir or (Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "openburnbolt")
        self.config_dir = base
        self.config_file = base / "client.json"
        self.pin_file = base / "server.pin"
        self.fallback_token_file = base / "token.secret"

    def _keyring_get(self) -> Optional[str]:
        try:
            import secretstorage

            bus = secretstorage.dbus_init()
            collection = secretstorage.get_default_collection(bus)
            if collection.is_locked():
                return None
            for item in collection.search_items(KEYRING_ATTRS):
                return item.get_secret().decode("utf-8")
        except Exception:
            return None
        return None

    def _keyring_set(self, token: str) -> bool:
        try:
            import secretstorage

            bus = secretstorage.dbus_init()
            collection = secretstorage.get_default_collection(bus)
            if collection.is_locked():
                collection.unlock()
            for item in collection.search_items(KEYRING_ATTRS):
                item.delete()
            collection.create_item(
                "OpenBurnBolt Server Token",
                KEYRING_ATTRS,
                token.encode("utf-8"),
                replace=True,
            )
            return True
        except Exception:
            return False

    def load(self) -> ClientSettings:
        settings = ClientSettings()
        if self.config_file.exists():
            try:
                data = json.loads(self.config_file.read_text(encoding="utf-8"))
                settings.host = str(data.get("host", "127.0.0.1"))
                settings.port = int(data.get("port", 8743))
            except Exception:
                pass
        pin = load_pin_file(self.pin_file)
        if pin:
            settings.pin_sha256 = pin

        # Local dev fallback file takes precedence if config_dir was overridden explicitly
        if self.fallback_token_file.exists():
            settings.token = self.fallback_token_file.read_text(encoding="utf-8").strip()
            settings.keyring_used = False
        else:
            kr = self._keyring_get()
            if kr:
                settings.token = kr
                settings.keyring_used = True
        return settings

    def save(self, settings: ClientSettings, allow_file_fallback: bool = True) -> bool:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text(
            json.dumps({"host": settings.host.strip(), "port": int(settings.port)}, indent=2),
            encoding="utf-8",
        )
        if settings.pin_sha256:
            save_pin_file(self.pin_file, settings.pin_sha256)
        if settings.token:
            saved_kr = self._keyring_set(settings.token)
            if saved_kr:
                self.fallback_token_file.unlink(missing_ok=True)
                return True
            if allow_file_fallback:
                self.fallback_token_file.write_text(settings.token.strip() + "\n", encoding="utf-8")
                self.fallback_token_file.chmod(0o600)
                return False
        return False


class APIError(RuntimeError):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        super().__init__(message)


class OpenBurnBoltAPIClient:
    """HTTPS TLS 1.3 pinned client (verifies SHA-256 pin BEFORE transmitting Authorization)."""

    def __init__(self, settings: ClientSettings) -> None:
        self.settings = settings
        self._client: Optional[httpx.Client] = None

    @property
    def base_url(self) -> str:
        return f"https://{self.settings.host}:{self.settings.port}"

    def _get_client(self) -> httpx.Client:
        if not self.settings.pin_sha256:
            raise APIError(0, "PIN_REQUIRED", "Pareie o certificado TLS do servidor nas Configurações antes de conectar.")
        if self._client is None:
            transport = PinnedSyncHTTPTransport(expected_pin=self.settings.pin_sha256)
            self._client = httpx.Client(
                base_url=self.base_url,
                transport=transport,
                headers={"Authorization": f"Bearer {self.settings.token}"},
                timeout=httpx.Timeout(connect=10.0, read=120.0, write=120.0, pool=10.0),
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def reconfigure(self, settings: ClientSettings) -> None:
        self.close()
        self.settings = settings

    @staticmethod
    def probe_certificate(host: str, port: int) -> Tuple[str, str]:
        fp_hex, tls_ver = probe_server_fingerprint(host, port)
        return format_fingerprint(fp_hex), tls_ver

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        client = self._get_client()
        try:
            resp = client.request(method, path, **kwargs)
        except TLSPinMismatchError:
            raise
        except httpx.HTTPError as exc:
            raise APIError(0, "NETWORK_ERROR", f"Erro de comunicação com o servidor: {exc}") from exc

        if resp.status_code >= 400:
            code = f"HTTP_{resp.status_code}"
            detail = resp.text
            try:
                body = resp.json()
                code = body.get("code", code)
                detail = body.get("detail", detail)
            except Exception:
                pass
            raise APIError(resp.status_code, code, str(detail))
        return resp

    def get_status(self) -> StatusSummaryResponse:
        resp = self._request("GET", "/api/v1/status")
        return StatusSummaryResponse.parse_obj(resp.json())

    def refresh_drive(self) -> DriveStatusResponse:
        resp = self._request("POST", "/api/v1/drive/refresh")
        return DriveStatusResponse.parse_obj(resp.json())

    def eject_drive(self) -> DriveStatusResponse:
        resp = self._request("POST", "/api/v1/drive/eject")
        return DriveStatusResponse.parse_obj(resp.json())

    def get_disc_tree(self) -> DiscTreeResponse:
        resp = self._request("GET", "/api/v1/disc/tree")
        return DiscTreeResponse.parse_obj(resp.json())

    def upload_files_for_burn(
        self,
        kind: str,
        volume_label: str,
        items: List[Tuple[Path, str, int, str]],
        progress_cb: Optional[Callable[[float, str], None]] = None,
    ) -> StagingResponse:
        total_bytes = sum(size for _p, _r, size, _h in items)
        req = CreateStagingRequest(
            kind=kind,
            volume_label=volume_label,
            total_bytes=total_bytes,
            file_count=len(items),
        )
        resp = self._request("POST", "/api/v1/staging", json=req.dict())
        staging = StagingResponse.parse_obj(resp.json())
        sent_total = 0

        try:
            for idx, (local_path, rel_path, fsize, fhash) in enumerate(items):
                if progress_cb:
                    pct = (100.0 * sent_total / total_bytes) if total_bytes > 0 else 0.0
                    progress_cb(pct, f"Enviando {rel_path} ({idx + 1}/{len(items)})...")

                def _file_chunks(p: Path = local_path):
                    nonlocal sent_total
                    with p.open("rb") as fh:
                        while True:
                            chunk = fh.read(512 * 1024)
                            if not chunk:
                                break
                            sent_total += len(chunk)
                            if progress_cb and total_bytes > 0:
                                progress_cb(min(99.0, 100.0 * sent_total / total_bytes), f"Enviando {rel_path}...")
                            yield chunk

                up_resp = self._request(
                    "PUT",
                    f"/api/v1/staging/{staging.staging_id}/file",
                    params={"relative_path": rel_path},
                    headers={"X-File-SHA256": fhash, "Content-Type": "application/octet-stream"},
                    content=_file_chunks(),
                )
                staging = StagingResponse.parse_obj(up_resp.json())
        except Exception:
            try:
                self._request("DELETE", f"/api/v1/staging/{staging.staging_id}")
            except Exception:
                pass
            raise

        if progress_cb:
            progress_cb(100.0, "Arquivos transferidos e conferidos (SHA-256).")
        return staging

    def start_operation(self, req: StartOperationRequest) -> OperationView:
        resp = self._request("POST", "/api/v1/operations", json=req.dict())
        return OperationView.parse_obj(resp.json())

    def cancel_operation(self, op_id: str, force_active: bool = False) -> OperationView:
        resp = self._request(
            "POST", f"/api/v1/operations/{op_id}/cancel", json={"force_active": force_active}
        )
        return OperationView.parse_obj(resp.json())

    def download_artifact(
        self, op_id: str, dest_path: Path, cleanup_after: bool = True
    ) -> Path:
        client = self._get_client()
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with client.stream("GET", f"/api/v1/operations/{op_id}/artifact") as resp:
            if resp.status_code >= 400:
                raise APIError(resp.status_code, "DOWNLOAD_FAILED", "Não foi possível baixar o arquivo extraído.")
            with dest_path.open("wb") as fh:
                for chunk in resp.iter_bytes(512 * 1024):
                    fh.write(chunk)
        if cleanup_after:
            try:
                self._request("DELETE", f"/api/v1/operations/{op_id}/artifact")
            except Exception:
                pass
        return dest_path

    def simulate_media(self, req: SimulateMediaRequest) -> DriveStatusResponse:
        resp = self._request("POST", "/api/v1/sim/media", json=req.dict())
        return DriveStatusResponse.parse_obj(resp.json())

    # --- Admin device/token management (requires admin role) ---

    def list_tokens(self) -> List[TokenSummary]:
        resp = self._request("GET", "/api/v1/admin/tokens")
        return [TokenSummary.parse_obj(item) for item in resp.json()]

    def create_token(self, client_name: str, role: Role = Role.OPERATOR) -> CreateTokenResponse:
        req = CreateTokenRequest(client_name=client_name.strip(), role=role)
        resp = self._request("POST", "/api/v1/admin/tokens", json=req.dict())
        return CreateTokenResponse.parse_obj(resp.json())

    def revoke_token(self, client_id: str) -> None:
        self._request("DELETE", f"/api/v1/admin/tokens/{client_id}")
