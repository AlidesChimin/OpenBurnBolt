# SPDX-License-Identifier: GPL-3.0-or-later
"""Simple, live statvfs storage guard protecting OpenBurnBolt quota and minimum host free-space reserve."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Callable, Optional, Tuple

from openburnbolt_server.config import ServerConfig
from openburnbolt_shared.schemas import StorageLevel, StorageStatusResponse


class InsufficientStorageError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for fname in files:
            fpath = Path(root) / fname
            try:
                if not fpath.is_symlink():
                    total += fpath.stat().st_size
            except OSError:
                pass
    return total


class StorageGuard:
    """Checks both OpenBurnBolt quota (16 GiB) and live statvfs reserve (>= 15 GiB) on every transfer."""

    def __init__(
        self,
        config: ServerConfig,
        statvfs_fn: Optional[Callable[[str], Tuple[int, int]]] = None,
    ) -> None:
        self.config = config
        self._statvfs_fn = statvfs_fn or self._default_statvfs
        self.config.staging_dir.mkdir(parents=True, exist_ok=True)
        self.config.artifacts_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _default_statvfs(path: str) -> Tuple[int, int]:
        st = os.statvfs(path)
        return st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize

    def get_fs_space(self) -> Tuple[int, int]:
        return self._statvfs_fn(str(self.config.data_dir))

    def get_used_bytes(self) -> int:
        return dir_size_bytes(self.config.staging_dir) + dir_size_bytes(self.config.artifacts_dir)

    def get_status(self) -> StorageStatusResponse:
        fs_total, fs_free = self.get_fs_space()
        used = self.get_used_bytes()
        if fs_free < self.config.min_free_reserve_bytes:
            level = StorageLevel.CRITICAL
        elif fs_free < self.config.warning_threshold_bytes:
            level = StorageLevel.WARNING
        else:
            level = StorageLevel.OK
        return StorageStatusResponse(
            level=level,
            fs_total_bytes=fs_total,
            fs_free_bytes=fs_free,
            staging_used_bytes=used,
            staging_quota_bytes=self.config.quota_bytes,
            min_free_reserve_bytes=self.config.min_free_reserve_bytes,
        )

    def ensure_space_for(self, requested_bytes: int, reserved_bytes: int = 0) -> None:
        """Admission & live-stream guard: fails with 507 if quota or host free-space reserve would be breached."""
        _fs_total, fs_free = self.get_fs_space()
        used = self.get_used_bytes()
        projected_used = max(used, reserved_bytes) + requested_bytes
        if projected_used > self.config.quota_bytes:
            raise InsufficientStorageError(
                "OPENBURNBOLT_QUOTA_EXCEEDED",
                "Espaço solicitado excede a quota de armazenamento configurada para o OpenBurnBolt.",
            )
        if fs_free - requested_bytes < self.config.min_free_reserve_bytes:
            raise InsufficientStorageError(
                "HOST_RESERVE_PROTECTED",
                "Operação recusada ou interrompida para preservar o espaço livre mínimo configurado no servidor.",
            )

    def cleanup_directory(self, path: Path) -> None:
        """Delete ONLY a temporary directory strictly inside staging_dir or artifacts_dir."""
        resolved = path.resolve()
        allowed_roots = (self.config.staging_dir.resolve(), self.config.artifacts_dir.resolve())
        for root in allowed_roots:
            try:
                resolved.relative_to(root)
                if resolved != root and resolved.exists():
                    if resolved.is_dir():
                        shutil.rmtree(resolved, ignore_errors=True)
                    else:
                        resolved.unlink(missing_ok=True)
                return
            except ValueError:
                continue
