# SPDX-License-Identifier: GPL-3.0-or-later
"""Simulated optical drive backend for Etapa 2 local development, GUI demo, and automated tests.

Backed by a real local ISO file managed via XorrisoBackend (`stdio:`) whenever a data disc
is burned or pre-populated, so burning, listing, extracting, creating ISO, and SHA-256
verification all execute genuinely end-to-end without touching physical optical hardware.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path
from typing import Callable, Dict, List, Optional

from openburnbolt_server.backends.base import (
    BackendError,
    MediaSnapshot,
    OpticalDriveBackend,
    ProgressCallback,
)
from openburnbolt_server.backends.xorriso import XorrisoBackend
from openburnbolt_shared.schemas import DiscTreeEntry, EraseMode, MediaProfile, MediaStatus
from openburnbolt_shared.validation import (
    DEFAULT_PROFILE_CAPACITY,
    is_rewritable_profile,
    safe_resolve_under,
    sha256_file,
    validate_volume_label,
)


class SimulatedDriveBackend(OpticalDriveBackend):
    """Virtual optical drive with controllable media profiles and fault injection."""

    def __init__(
        self,
        work_dir: Path,
        step_delay_seconds: float = 0.05,
        xorriso_bin: str = "/usr/bin/xorriso",
    ) -> None:
        self.work_dir = work_dir
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.iso_backing_path = self.work_dir / "virtual_disc.iso"
        self.step_delay = step_delay_seconds
        self._xorriso = XorrisoBackend(
            device=f"stdio:{self.iso_backing_path}",
            xorriso_bin=xorriso_bin,
            drive_model="Gravador Óptico Simulado (DVD-RW)",
            drive_revision="1.00-sim",
        )
        self._media_changed_flag = False
        self._abort_requested = False
        self.inject_fault: Optional[str] = None  # "burn_error" | "verify_mismatch" | "eject_error" | "erase_error"

        # Default initial virtual disc: blank DVD-RW sequential ready for immediate local demo
        self._snap = MediaSnapshot(
            backend_kind="simulated",
            drive_model="Gravador Óptico Simulado (DVD-RW)",
            drive_revision="1.00-sim",
            device_id="sim://optical-drive-0",
            tray_open=False,
            tray_locked=False,
            media_present=True,
            media_profile=MediaProfile.DVD_RW_SEQ,
            media_status=MediaStatus.BLANK,
            filesystem_type="none",
            volume_id=None,
            capacity_bytes=DEFAULT_PROFILE_CAPACITY[MediaProfile.DVD_RW_SEQ],
            used_bytes=0,
            free_bytes=DEFAULT_PROFILE_CAPACITY[MediaProfile.DVD_RW_SEQ],
            has_data=False,
            toc_summary="sim_blank",
        )

    @property
    def backend_kind(self) -> str:
        return "simulated"

    # --- Simulation control methods (local tests & GUI demo switcher) ---

    async def simulate_insert(
        self,
        profile: MediaProfile,
        *,
        status: MediaStatus = MediaStatus.BLANK,
        filesystem_type: str = "none",
        volume_id: Optional[str] = None,
        has_data: bool = False,
        capacity_bytes: Optional[int] = None,
        used_bytes: int = 0,
        sample_files: Optional[Dict[str, str]] = None,
    ) -> MediaSnapshot:
        cap = capacity_bytes if capacity_bytes is not None else DEFAULT_PROFILE_CAPACITY.get(profile, 4_700_000_000)
        if self.iso_backing_path.exists():
            self.iso_backing_path.unlink()

        if sample_files:
            with tempfile.TemporaryDirectory(prefix="openburnbolt_sim_seed_") as td:
                seed = Path(td)
                for rel, text in sample_files.items():
                    fp = safe_resolve_under(seed, rel)
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(text, encoding="utf-8")
                await self._xorriso.burn_files(seed, volume_id or "DISCO_EXEMPLO")
            used_bytes = self.iso_backing_path.stat().st_size
            filesystem_type = "iso9660"
            has_data = True
            if status == MediaStatus.BLANK:
                status = MediaStatus.CLOSED
        elif filesystem_type == "pure_udf":
            # Create a synthetic pure-UDF descriptor image (BEA01 without CD001)
            buf = bytearray(65536)
            buf[32768:32773] = b"BEA01"
            buf[34816:34821] = b"NSR02"
            self.iso_backing_path.write_bytes(bytes(buf))
            used_bytes = len(buf)
            has_data = True
            status = MediaStatus.CLOSED

        self._snap = MediaSnapshot(
            backend_kind="simulated",
            drive_model="Gravador Óptico Simulado (DVD-RW)",
            drive_revision="1.00-sim",
            device_id="sim://optical-drive-0",
            tray_open=False,
            tray_locked=False,
            media_present=True,
            media_profile=profile,
            media_status=status,
            filesystem_type=filesystem_type,
            volume_id=volume_id,
            capacity_bytes=cap,
            used_bytes=used_bytes,
            free_bytes=max(0, cap - used_bytes),
            has_data=has_data,
            toc_summary=f"sim:{profile.value}:{volume_id or 'blank'}:{used_bytes}",
        )
        self._media_changed_flag = True
        return self._snap

    async def simulate_empty_tray(self, tray_open: bool = False) -> MediaSnapshot:
        if self.iso_backing_path.exists():
            self.iso_backing_path.unlink()
        self._snap = MediaSnapshot(
            backend_kind="simulated",
            drive_model="Gravador Óptico Simulado (DVD-RW)",
            drive_revision="1.00-sim",
            device_id="sim://optical-drive-0",
            tray_open=tray_open,
            tray_locked=False,
            media_present=False,
            media_profile=MediaProfile.NONE,
            media_status=MediaStatus.EMPTY_TRAY,
            filesystem_type="none",
            volume_id=None,
            capacity_bytes=0,
            used_bytes=0,
            free_bytes=0,
            has_data=False,
            toc_summary="empty",
        )
        self._media_changed_flag = True
        return self._snap

    # --- OpticalDriveBackend interface ---

    async def inspect_media(self) -> MediaSnapshot:
        return self._snap

    async def lock_tray(self, locked: bool) -> bool:
        self._snap.tray_locked = locked
        return True

    async def check_media_changed(self) -> bool:
        changed = self._media_changed_flag
        self._media_changed_flag = False
        return changed

    async def eject(self) -> None:
        if self.inject_fault == "eject_error":
            raise BackendError("EJECT_FAILED", "Falha simulada ao abrir bandeja.")
        await self.simulate_empty_tray(tray_open=True)

    async def abort_active_process(self) -> None:
        self._abort_requested = True
        await self._xorriso.abort_active_process()

    async def _sleep_progress(
        self,
        phase: str,
        steps: List[tuple[float, str]],
        progress_cb: Optional[ProgressCallback],
    ) -> None:
        self._abort_requested = False
        for pct, msg in steps:
            if self._abort_requested:
                raise BackendError("ABORTED_BY_USER", "Operação interrompida a pedido do usuário.")
            if progress_cb:
                await progress_cb(phase, pct, msg)
            if self.step_delay > 0:
                await asyncio.sleep(self.step_delay)

    async def erase_or_format(
        self,
        mode: EraseMode,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> None:
        if not self._snap.media_present:
            raise BackendError("NO_MEDIA", "Nenhuma mídia inserida no gravador.")
        if not is_rewritable_profile(self._snap.media_profile):
            raise BackendError(
                "MEDIA_NOT_REWRITABLE",
                f"A mídia {self._snap.media_profile.value} não pode ser apagada fisicamente.",
            )
        if self.inject_fault == "erase_error":
            raise BackendError("ERASE_FAILED", "Falha simulada durante apagamento da mídia RW.")

        phase = "formatting" if mode == EraseMode.RESTRICTED_OVERWRITE else "erasing"
        await self._sleep_progress(
            phase,
            [
                (15.0, "Iniciando operação na mídia regravável..."),
                (55.0, "Limpando área de dados..."),
                (90.0, "Atualizando tabela da mídia..."),
            ],
            progress_cb,
        )
        if self.iso_backing_path.exists():
            self.iso_backing_path.unlink()

        new_profile = self._snap.media_profile
        if self._snap.media_profile == MediaProfile.DVD_RW_SEQ and mode == EraseMode.RESTRICTED_OVERWRITE:
            new_profile = MediaProfile.DVD_RW_RO
        elif self._snap.media_profile == MediaProfile.DVD_RW_RO and mode == EraseMode.DEFORMAT:
            new_profile = MediaProfile.DVD_RW_SEQ

        cap = self._snap.capacity_bytes or DEFAULT_PROFILE_CAPACITY.get(new_profile, 4_700_000_000)
        self._snap = MediaSnapshot(
            backend_kind="simulated",
            drive_model=self._snap.drive_model,
            drive_revision=self._snap.drive_revision,
            device_id=self._snap.device_id,
            tray_open=False,
            tray_locked=self._snap.tray_locked,
            media_present=True,
            media_profile=new_profile,
            media_status=MediaStatus.BLANK,
            filesystem_type="none",
            volume_id=None,
            capacity_bytes=cap,
            used_bytes=0,
            free_bytes=cap,
            has_data=False,
            toc_summary=f"erased:{new_profile.value}",
        )
        if progress_cb:
            await progress_cb(phase, 100.0, "Mídia regravável pronta para nova gravação.")

    async def burn_files(
        self,
        staging_files_dir: Path,
        volume_label: str,
        progress_cb: Optional[ProgressCallback] = None,
        allow_overwrite: bool = False,
    ) -> None:
        if not self._snap.media_present:
            raise BackendError("NO_MEDIA", "Nenhuma mídia inserida no gravador.")
        if self._snap.has_data and not is_rewritable_profile(self._snap.media_profile):
            raise BackendError("MEDIA_NOT_BLANK", "Disco de gravação única já contém dados ou está fechado.")
        if self.inject_fault == "burn_error":
            raise BackendError("BURN_FAILED", "Erro simulado durante gravação óptica.")

        clean_label = validate_volume_label(volume_label)
        await self._sleep_progress(
            "burning",
            [
                (15.0, "Preparando sistema de arquivos ISO 9660 + Rock Ridge + Joliet..."),
                (45.0, "Gravando dados no disco (simulado)..."),
            ],
            progress_cb,
        )
        await self._xorriso.burn_files(staging_files_dir, clean_label)
        await self._sleep_progress(
            "finalizing",
            [(85.0, "Finalizando sessão do disco...")],
            progress_cb,
        )
        written_size = self.iso_backing_path.stat().st_size if self.iso_backing_path.exists() else 0
        cap = self._snap.capacity_bytes or DEFAULT_PROFILE_CAPACITY.get(self._snap.media_profile, 4_700_000_000)
        self._snap = MediaSnapshot(
            backend_kind="simulated",
            drive_model=self._snap.drive_model,
            drive_revision=self._snap.drive_revision,
            device_id=self._snap.device_id,
            tray_open=False,
            tray_locked=self._snap.tray_locked,
            media_present=True,
            media_profile=self._snap.media_profile,
            media_status=MediaStatus.CLOSED,
            filesystem_type="iso9660",
            volume_id=clean_label,
            capacity_bytes=cap,
            used_bytes=written_size,
            free_bytes=max(0, cap - written_size),
            has_data=True,
            toc_summary=f"burned:{clean_label}:{written_size}",
        )
        if progress_cb:
            await progress_cb("finalizing", 100.0, "Gravação finalizada.")

    async def burn_iso(
        self,
        iso_path: Path,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> None:
        if not self._snap.media_present:
            raise BackendError("NO_MEDIA", "Nenhuma mídia inserida no gravador.")
        if self._snap.has_data and not is_rewritable_profile(self._snap.media_profile):
            raise BackendError("MEDIA_NOT_BLANK", "Disco de gravação única já contém dados ou está fechado.")
        iso_size = iso_path.stat().st_size
        if self._snap.capacity_bytes > 0 and iso_size > self._snap.capacity_bytes:
            raise BackendError("MEDIA_CAPACITY_EXCEEDED", "Imagem ISO excede a capacidade da mídia inserida.")
        if self.inject_fault == "burn_error":
            raise BackendError("BURN_FAILED", "Erro simulado durante gravação da ISO.")

        await self._sleep_progress(
            "burning",
            [
                (20.0, "Gravando setores da imagem ISO (simulado)..."),
                (65.0, "Gravando imagem ISO..."),
            ],
            progress_cb,
        )
        shutil.copyfile(iso_path, self.iso_backing_path)
        await self._sleep_progress(
            "finalizing",
            [(90.0, "Fechando sessão...")],
            progress_cb,
        )
        # Inspect resulting ISO volume label if it's ISO9660
        sub_snap = await self._xorriso.inspect_media()
        cap = self._snap.capacity_bytes or DEFAULT_PROFILE_CAPACITY.get(self._snap.media_profile, 4_700_000_000)
        self._snap = MediaSnapshot(
            backend_kind="simulated",
            drive_model=self._snap.drive_model,
            drive_revision=self._snap.drive_revision,
            device_id=self._snap.device_id,
            tray_open=False,
            tray_locked=self._snap.tray_locked,
            media_present=True,
            media_profile=self._snap.media_profile,
            media_status=MediaStatus.CLOSED,
            filesystem_type=sub_snap.filesystem_type if sub_snap.filesystem_type != "none" else "iso9660",
            volume_id=sub_snap.volume_id or iso_path.stem[:32],
            capacity_bytes=cap,
            used_bytes=iso_size,
            free_bytes=max(0, cap - iso_size),
            has_data=True,
            toc_summary=f"burned_iso:{iso_size}",
        )
        if progress_cb:
            await progress_cb("finalizing", 100.0, "Gravação da imagem ISO finalizada.")

    async def verify_files_sha256(
        self,
        manifest: Dict,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> bool:
        if self.inject_fault == "verify_mismatch":
            raise BackendError("VERIFY_SHA256_MISMATCH", "Divergência SHA-256 simulada na verificação pós-gravação.")
        return await self._xorriso.verify_files_sha256(manifest, progress_cb=progress_cb)

    async def verify_iso_sha256(
        self,
        expected_sha256: str,
        expected_size: int,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> bool:
        if self.inject_fault == "verify_mismatch":
            raise BackendError("VERIFY_ISO_SHA256_MISMATCH", "Divergência SHA-256 simulada na verificação da ISO.")
        return await self._xorriso.verify_iso_sha256(expected_sha256, expected_size, progress_cb=progress_cb)

    async def list_disc_tree(self) -> tuple[str, Optional[str], List[DiscTreeEntry]]:
        if not self._snap.media_present or not self._snap.has_data:
            return self._snap.filesystem_type, self._snap.volume_id, []
        if self._snap.filesystem_type == "pure_udf":
            raise BackendError(
                "UNSUPPORTED_FILESYSTEM_PURE_UDF",
                "Este disco utiliza UDF puro (sem ponte ISO 9660), formato não suportado no MVP v1.0.",
            )
        if not self.iso_backing_path.exists():
            return self._snap.filesystem_type, self._snap.volume_id, []
        return await self._xorriso.list_disc_tree()

    async def extract_files(
        self,
        disc_paths: List[str],
        dest_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        check_space_cb: Optional[Callable[[int], None]] = None,
    ) -> List[Path]:
        if self._snap.filesystem_type == "pure_udf":
            raise BackendError("UNSUPPORTED_FILESYSTEM_PURE_UDF", "Disco UDF puro não é suportado no MVP v1.0.")
        if not self.iso_backing_path.exists():
            raise BackendError("EMPTY_DISC", "Nenhum conteúdo de disco disponível para extração.")
        return await self._xorriso.extract_files(
            disc_paths, dest_dir, progress_cb=progress_cb, check_space_cb=check_space_cb
        )

    async def create_iso_from_disc(
        self,
        dest_iso_path: Path,
        progress_cb: Optional[ProgressCallback] = None,
        check_space_cb: Optional[Callable[[int], None]] = None,
    ) -> Path:
        if not self._snap.media_present or not self._snap.has_data or not self.iso_backing_path.exists():
            raise BackendError("EMPTY_DISC", "Nenhum disco de dados disponível para criar imagem ISO.")
        return await self._xorriso.create_iso_from_disc(
            dest_iso_path, progress_cb=progress_cb, check_space_cb=check_space_cb
        )
