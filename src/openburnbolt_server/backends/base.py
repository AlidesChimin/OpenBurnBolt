# SPDX-License-Identifier: GPL-3.0-or-later
"""Abstract optical drive backend interface and shared value objects."""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional

from openburnbolt_shared.schemas import DiscTreeEntry, EraseMode, MediaProfile, MediaStatus
from openburnbolt_shared.validation import is_rewritable_profile, supported_erase_modes_for

ProgressCallback = Callable[[str, float, str], Awaitable[None]]


class BackendError(RuntimeError):
    """Structured error raised by optical drive backends."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass
class MediaSnapshot:
    backend_kind: str
    drive_model: str
    drive_revision: str
    device_id: str
    tray_open: bool = False
    tray_locked: bool = False
    media_present: bool = False
    media_profile: MediaProfile = MediaProfile.NONE
    media_status: MediaStatus = MediaStatus.EMPTY_TRAY
    filesystem_type: str = "none"  # "none" | "iso9660" | "pure_udf" | "unknown"
    volume_id: Optional[str] = None
    capacity_bytes: int = 0
    used_bytes: int = 0
    free_bytes: int = 0
    has_data: bool = False
    toc_summary: str = ""
    extra: Dict[str, str] = field(default_factory=dict)

    @property
    def is_rewritable(self) -> bool:
        return is_rewritable_profile(self.media_profile)

    @property
    def supported_erase_modes(self) -> List[EraseMode]:
        if not self.media_present:
            return []
        return supported_erase_modes_for(self.media_profile)

    def compute_state_token(self, tray_change_epoch: int) -> str:
        """Compute media_state_token bound to tray_change_epoch (NOT a physical blank-disc ID — REV-02)."""
        raw = "|".join(
            [
                str(tray_change_epoch),
                str(self.tray_open),
                str(self.media_present),
                self.media_profile.value,
                self.media_status.value,
                self.filesystem_type,
                self.volume_id or "",
                str(self.capacity_bytes),
                str(self.used_bytes),
                str(self.has_data),
                self.toc_summary,
            ]
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class OpticalDriveBackend(ABC):
    """Interface shared by SimulatedDriveBackend (Etapa 2) and XorrisoBackend (Etapa 2 stdio: / Etapa 3 real)."""

    @property
    @abstractmethod
    def backend_kind(self) -> str:
        """Identifier: 'simulated' or 'xorriso'."""

    @abstractmethod
    async def inspect_media(self) -> MediaSnapshot:
        """Inspect drive/tray/media state without modifying media."""

    @abstractmethod
    async def lock_tray(self, locked: bool) -> bool:
        """Attempt physical tray lock (CDROM_LOCKDOOR). Returns True if supported and applied."""

    @abstractmethod
    async def check_media_changed(self) -> bool:
        """Return True if hardware/kernel signals media changed since last inspection."""

    @abstractmethod
    async def eject(self) -> None:
        """Eject optical tray."""

    @abstractmethod
    async def erase_or_format(
        self,
        mode: EraseMode,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> None:
        """Erase or format rewritable media according to real profile."""

    @abstractmethod
    async def burn_files(
        self,
        staging_files_dir: Path,
        volume_label: str,
        progress_cb: Optional[ProgressCallback] = None,
        allow_overwrite: bool = False,
    ) -> None:
        """Author ISO 9660+RockRidge+Joliet directly from staging and write to media."""

    @abstractmethod
    async def burn_iso(
        self,
        iso_path: Path,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> None:
        """Write an existing ISO image to media."""

    @abstractmethod
    async def verify_files_sha256(
        self,
        manifest: Dict,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> bool:
        """Run physical sector scan + independent SHA-256 verification against original manifest (REV-07)."""

    @abstractmethod
    async def verify_iso_sha256(
        self,
        expected_sha256: str,
        expected_size: int,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> bool:
        """Read back exact ISO byte length from disc and verify full SHA-256 (REV-07)."""

    @abstractmethod
    async def list_disc_tree(self) -> tuple[str, Optional[str], List[DiscTreeEntry]]:
        """List files on an ISO 9660/RockRidge/Joliet data disc without mounting as root."""

    @abstractmethod
    async def extract_files(
        self,
        disc_paths: List[str],
        dest_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        check_space_cb: Optional[Callable[[int], None]] = None,
    ) -> List[Path]:
        """Extract selected files from disc into dest_dir without root mount."""

    @abstractmethod
    async def create_iso_from_disc(
        self,
        dest_iso_path: Path,
        progress_cb: Optional[ProgressCallback] = None,
        check_space_cb: Optional[Callable[[int], None]] = None,
    ) -> Path:
        """Read data disc into an .iso image file."""

    @abstractmethod
    async def abort_active_process(self) -> None:
        """Send controlled SIGTERM to an in-flight backend subprocess if running."""
