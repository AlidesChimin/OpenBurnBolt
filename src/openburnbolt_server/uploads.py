# SPDX-License-Identifier: GPL-3.0-or-later
"""Simple streaming staging manager with per-file SHA-256 verification and automatic cleanup."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Dict, List

from openburnbolt_server.config import ServerConfig
from openburnbolt_server.storage import StorageGuard
from openburnbolt_shared.schemas import CreateStagingRequest, StagingResponse
from openburnbolt_shared.validation import (
    safe_resolve_under,
    validate_relative_path,
    validate_sha256_hex,
    validate_volume_label,
)


class StagingError(RuntimeError):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        super().__init__(message)


@dataclass
class StagingSession:
    staging_id: str
    client_id: str
    kind: str
    volume_label: str
    declared_total_bytes: int
    expected_files: int
    staging_dir: Path
    received_bytes: int = 0
    files: List[Dict] = field(default_factory=list)
    in_use: bool = False


class StagingManager:
    """Receives files by streaming straight to disk, checks SHA-256 and live statvfs, and cleans up."""

    def __init__(self, config: ServerConfig, storage: StorageGuard) -> None:
        self.config = config
        self.storage = storage
        self._lock = threading.RLock()
        self._sessions: Dict[str, StagingSession] = {}

    def total_reserved_bytes(self) -> int:
        with self._lock:
            return sum(s.declared_total_bytes for s in self._sessions.values())

    def cleanup_orphans_on_startup(self) -> int:
        """Remove stale temporary staging folders left behind by a previous run."""
        removed = 0
        if self.config.staging_dir.exists():
            for child in self.config.staging_dir.iterdir():
                if child.is_dir():
                    self.storage.cleanup_directory(child)
                    removed += 1
        return removed

    def create_session(self, client_id: str, req: CreateStagingRequest) -> StagingResponse:
        volume_label = validate_volume_label(req.volume_label)
        if req.kind == "iso" and req.file_count != 1:
            raise StagingError(400, "ISO_SINGLE_FILE", "Envio de imagem ISO deve conter exatamente um arquivo.")

        with self._lock:
            self.storage.ensure_space_for(req.total_bytes, reserved_bytes=self.total_reserved_bytes())
            staging_id = f"stg_{uuid.uuid4().hex[:12]}"
            sdir = self.config.staging_dir / staging_id
            (sdir / "files").mkdir(parents=True, exist_ok=True)
            sess = StagingSession(
                staging_id=staging_id,
                client_id=client_id,
                kind=req.kind,
                volume_label=volume_label,
                declared_total_bytes=req.total_bytes,
                expected_files=req.file_count,
                staging_dir=sdir,
            )
            self._sessions[staging_id] = sess
            return self._to_response(sess)

    def get_session(self, staging_id: str, client_id: str) -> StagingSession:
        with self._lock:
            sess = self._sessions.get(staging_id)
            if sess is None:
                raise StagingError(404, "STAGING_NOT_FOUND", "Área temporária de envio não encontrada.")
            if sess.client_id != client_id:
                raise StagingError(403, "FORBIDDEN", "Acesso negado ao envio de outro cliente.")
            return sess

    async def receive_file_stream(
        self,
        staging_id: str,
        client_id: str,
        relative_path: str,
        expected_sha256: str,
        chunks: AsyncIterator[bytes],
    ) -> StagingResponse:
        """Stream file bytes directly to disk, checking SHA-256 and live statvfs continuously."""
        sess = self.get_session(staging_id, client_id)
        if sess.in_use:
            raise StagingError(409, "STAGING_IN_USE", "Envio já está em uso por uma gravação.")

        clean_rel = validate_relative_path(relative_path)
        expected_hash = validate_sha256_hex(expected_sha256)
        dest = safe_resolve_under(sess.staging_dir / "files", clean_rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_part = dest.with_name(f".{dest.name}.part")

        hasher = hashlib.sha256()
        written = 0
        try:
            with tmp_part.open("wb") as fh:
                async for chunk in chunks:
                    if not chunk:
                        continue
                    # Live statvfs check on every chunk (preserves configured host free-space reserve)
                    self.storage.ensure_space_for(len(chunk))
                    fh.write(chunk)
                    hasher.update(chunk)
                    written += len(chunk)
                    if sess.received_bytes + written > self.config.quota_bytes:
                        raise StagingError(507, "OPENBURNBOLT_QUOTA_EXCEEDED", "Quota do OpenBurnBolt excedida durante envio.")
                fh.flush()
                os.fsync(fh.fileno())

            actual_hash = hasher.hexdigest()
            if actual_hash != expected_hash:
                tmp_part.unlink(missing_ok=True)
                raise StagingError(
                    422,
                    "FILE_SHA256_MISMATCH",
                    f"Integridade SHA-256 falhou para '{clean_rel}'. Envie o arquivo novamente.",
                )

            os.replace(tmp_part, dest)
            with self._lock:
                sess.received_bytes += written
                sess.files.append(
                    {"relative_path": clean_rel, "size_bytes": written, "sha256": actual_hash}
                )
                self._write_manifest(sess)
                return self._to_response(sess)
        except Exception:
            tmp_part.unlink(missing_ok=True)
            raise

    def _write_manifest(self, sess: StagingSession) -> None:
        manifest = {
            "staging_id": sess.staging_id,
            "kind": sess.kind,
            "volume_label": sess.volume_label,
            "total_bytes": sess.received_bytes,
            "files": sess.files,
        }
        (sess.staging_dir / "manifest.sha256.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def load_manifest(self, sess: StagingSession) -> Dict:
        return json.loads((sess.staging_dir / "manifest.sha256.json").read_text(encoding="utf-8"))

    def release_session(self, staging_id: str) -> None:
        with self._lock:
            sess = self._sessions.pop(staging_id, None)
        if sess is not None:
            self.storage.cleanup_directory(sess.staging_dir)

    def delete_session(self, staging_id: str, client_id: str, is_admin: bool = False) -> None:
        with self._lock:
            sess = self._sessions.get(staging_id)
            if sess is None:
                raise StagingError(404, "STAGING_NOT_FOUND", "Envio temporário não encontrado.")
            if sess.client_id != client_id and not is_admin:
                raise StagingError(403, "FORBIDDEN", "Acesso negado.")
            if sess.in_use:
                raise StagingError(409, "STAGING_IN_USE", "Não é possível remover arquivos durante a gravação.")
            self._sessions.pop(staging_id, None)
        self.storage.cleanup_directory(sess.staging_dir)

    @staticmethod
    def _to_response(sess: StagingSession) -> StagingResponse:
        return StagingResponse(
            staging_id=sess.staging_id,
            kind=sess.kind,
            volume_label=sess.volume_label,
            total_bytes=sess.declared_total_bytes,
            received_bytes=sess.received_bytes,
            received_files=len(sess.files),
            expected_files=sess.expected_files,
        )
