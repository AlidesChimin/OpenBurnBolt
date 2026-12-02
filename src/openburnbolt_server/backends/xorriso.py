# SPDX-License-Identifier: GPL-3.0-or-later
"""Xorriso optical drive backend (shell=False, -pkt_output, -osirrox, independent SHA-256).

NOTE (REV-09):
Running XorrisoBackend against `stdio:<file.iso>` targets validates ONLY ISO 9660
authoring, CLI argument construction, `-pkt_output` parsing, rootless `-osirrox`
extraction, and independent SHA-256 verification. It does NOT homologate physical
SCSI/MMC commands, laser behavior, RW blanking/formatting, or `CDROM_LOCKDOOR`.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import re
import signal
import tempfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from openburnbolt_server.backends.base import (
    BackendError,
    MediaSnapshot,
    OpticalDriveBackend,
    ProgressCallback,
)
from openburnbolt_shared.schemas import DiscTreeEntry, EraseMode, MediaProfile, MediaStatus
from openburnbolt_shared.validation import (
    DEFAULT_PROFILE_CAPACITY,
    safe_resolve_under,
    sha256_file,
    validate_relative_path,
    validate_volume_label,
)

# Linux CD-ROM ioctl constants (<linux/cdrom.h>)
CDROM_LOCKDOOR = 0x5329
CDROM_MEDIA_CHANGED = 0x5325
CDROM_DRIVE_STATUS = 0x5326
CDS_TRAY_OPEN = 2

LSDL_LINE_RE = re.compile(
    r"^(?P<mode>[dlcbps-][rwxstST-]{9})\s+\d+\s+\S+\s+\S+\s+(?P<size>\d+)\s+\S+\s+\S+\s+\S+\s+'(?P<path>.*)'$"
)


def resolve_sysfs_sg_for_sr(device_path: str) -> Tuple[str, Optional[str]]:
    """Resolve persistent /dev/disk/by-id/... -> /dev/srX and matching /dev/sgY via sysfs."""
    if device_path.startswith("stdio:"):
        return device_path, None
    real = os.path.realpath(device_path)
    sr_name = Path(real).name
    sg_root = Path("/sys/class/scsi_generic")
    if sg_root.exists():
        for entry in sorted(sg_root.iterdir()):
            blk_dir = entry / "device" / "block"
            if blk_dir.exists() and (blk_dir / sr_name).exists():
                return real, f"/dev/{entry.name}"
    return real, None


def parse_pkt_output(stdout: str) -> Tuple[List[str], List[str]]:
    """Parse `xorriso -pkt_output on` into (result_lines, info_lines)."""
    results: List[str] = []
    infos: List[str] = []
    for line in stdout.splitlines():
        if line.startswith("R:"):
            parts = line.split(":", 2)
            if len(parts) == 3:
                results.append(parts[2].lstrip())
        elif line.startswith("I:"):
            parts = line.split(":", 2)
            if len(parts) == 3:
                infos.append(parts[2].lstrip())
    return results, infos


def _map_media_profile(raw: str) -> MediaProfile:
    low = raw.lower()
    if "no media" in low or "empty" in low or "not recognizable" in low:
        return MediaProfile.NONE
    if "cd-rom" in low:
        return MediaProfile.CD_ROM
    if "cd-rw" in low:
        return MediaProfile.CD_RW
    if "cd-r" in low:
        return MediaProfile.CD_R
    if "dvd-rom" in low:
        return MediaProfile.DVD_ROM
    if "dvd-rw" in low and ("restricted" in low or "overwrite" in low):
        return MediaProfile.DVD_RW_RO
    if "dvd-rw" in low:
        return MediaProfile.DVD_RW_SEQ
    if "dvd+rw" in low:
        return MediaProfile.DVD_PLUS_RW
    if "dvd+r/dl" in low or "dvd+r dl" in low:
        return MediaProfile.DVD_PLUS_R_DL
    if "dvd-r/dl" in low or "dvd-r dl" in low:
        return MediaProfile.DVD_R_DL
    if "dvd+r" in low:
        return MediaProfile.DVD_PLUS_R
    if "dvd-r" in low:
        return MediaProfile.DVD_R
    if "stdio" in low:
        return MediaProfile.DVD_PLUS_RW
    return MediaProfile.UNKNOWN


import stat as stat_mod


def _detect_pure_udf_signature(raw_path: Path) -> bool:
    """Detect UDF BEA01/NSR02/NSR03 volume recognition descriptors without ISO 9660 CD001."""
    try:
        st = raw_path.stat()
    except OSError:
        return False
    if not stat_mod.S_ISBLK(st.st_mode) and st.st_size < 36864:
        return False
    try:
        with raw_path.open("rb") as fh:
            fh.seek(32768)
            header = fh.read(32768)
        has_iso = b"CD001" in header
        has_udf = b"BEA01" in header or b"NSR02" in header or b"NSR03" in header
        return has_udf and not has_iso
    except OSError:
        return False


def _read_sysfs_drive_identity(sr_dev_path: str) -> Tuple[Optional[str], Optional[str]]:
    """Read actual vendor/model/rev from Linux sysfs for /dev/srX without touching media."""
    sr_name = Path(sr_dev_path).name
    dev_dir = Path(f"/sys/block/{sr_name}/device")
    if not dev_dir.exists():
        return None, None
    try:
        vendor = (dev_dir / "vendor").read_text(encoding="utf-8", errors="ignore").strip()
        model = (dev_dir / "model").read_text(encoding="utf-8", errors="ignore").strip()
        rev = (dev_dir / "rev").read_text(encoding="utf-8", errors="ignore").strip()
        full_model = f"{vendor} {model}".strip() if vendor and vendor.lower() not in model.lower() else model
        return (full_model or None), (rev or None)
    except OSError:
        return None, None


class XorrisoBackend(OpticalDriveBackend):
    """Production & L3-stdio optical backend invoking GNU xorriso with shell=False."""

    def __init__(
        self,
        device: str,
        xorriso_bin: str = "/usr/bin/xorriso",
        fifo_size: str = "32m",
        drive_model: str = "Optical Drive",
        drive_revision: str = "1.00",
    ) -> None:
        self.device = device
        self.xorriso_bin = xorriso_bin
        self.fifo_size = fifo_size
        self.drive_model = drive_model
        self.drive_revision = drive_revision
        self._active_proc: Optional[asyncio.subprocess.Process] = None
        self._tray_locked: bool = False

    @property
    def backend_kind(self) -> str:
        return "xorriso"

    @property
    def is_stdio(self) -> bool:
        return self.device.startswith("stdio:")

    def _raw_file_path(self) -> Path:
        if self.is_stdio:
            return Path(self.device[len("stdio:") :])
        real, _sg = resolve_sysfs_sg_for_sr(self.device)
        return Path(real)

    def _effective_dev_arg(self) -> str:
        if self.is_stdio:
            return self.device
        real, _sg = resolve_sysfs_sg_for_sr(self.device)
        return real

    async def _run_xorriso(self, args: List[str]) -> Tuple[int, str, str]:
        """Run xorriso strictly with shell=False and capture stdout/stderr."""
        cmd = [self.xorriso_bin, "-pkt_output", "on", *args]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._active_proc = proc
        try:
            out_b, err_b = await proc.communicate()
        finally:
            self._active_proc = None
        return (
            proc.returncode if proc.returncode is not None else -1,
            out_b.decode("utf-8", errors="replace"),
            err_b.decode("utf-8", errors="replace"),
        )

    async def abort_active_process(self) -> None:
        proc = self._active_proc
        if proc is not None and proc.returncode is None:
            try:
                proc.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass

    async def lock_tray(self, locked: bool) -> bool:
        if self.is_stdio:
            self._tray_locked = locked
            return True
        dev = self._raw_file_path()
        try:
            fd = os.open(str(dev), os.O_RDONLY | os.O_NONBLOCK)
            try:
                fcntl.ioctl(fd, CDROM_LOCKDOOR, 1 if locked else 0)
                self._tray_locked = locked
                return True
            finally:
                os.close(fd)
        except OSError:
            return False

    async def check_media_changed(self) -> bool:
        if self.is_stdio:
            return False
        dev = self._raw_file_path()
        try:
            fd = os.open(str(dev), os.O_RDONLY | os.O_NONBLOCK)
            try:
                res = fcntl.ioctl(fd, CDROM_MEDIA_CHANGED, 0)
                return bool(res)
            finally:
                os.close(fd)
        except OSError:
            return False

    async def inspect_media(self) -> MediaSnapshot:
        dev_arg = self._effective_dev_arg()
        raw_path = self._raw_file_path()

        if self.is_stdio and (not raw_path.exists() or raw_path.stat().st_size == 0):
            cap = DEFAULT_PROFILE_CAPACITY[MediaProfile.DVD_PLUS_RW]
            return MediaSnapshot(
                backend_kind=self.backend_kind,
                drive_model=self.drive_model,
                drive_revision=self.drive_revision,
                device_id=dev_arg,
                tray_open=False,
                tray_locked=self._tray_locked,
                media_present=True,
                media_profile=MediaProfile.DVD_PLUS_RW,
                media_status=MediaStatus.BLANK,
                filesystem_type="none",
                capacity_bytes=cap,
                used_bytes=0,
                free_bytes=cap,
                has_data=False,
                toc_summary="stdio_blank",
            )

        # Use -abort_on NEVER so xorriso reports full drive/media status even on blank/empty trays
        rc, out, err = await self._run_xorriso(["-abort_on", "NEVER", "-indev", dev_arg, "-toc"])
        results, infos = parse_pkt_output(out)
        all_lines = results + infos + err.splitlines()
        joined = "\n".join(all_lines)
        joined_low = joined.lower()

        if "unsuitable for reading" in joined_low and not self.is_stdio:
            rc2, out2, err2 = await self._run_xorriso(["-abort_on", "NEVER", "-outdev", dev_arg, "-toc"])
            res2, inf2 = parse_pkt_output(out2)
            results = res2 or results
            infos = inf2 or infos
            all_lines = results + infos + err2.splitlines()
            joined = "\n".join(all_lines)
            joined_low = joined.lower()
            rc = rc2

        # Check kernel tray-open status via ioctl (non-blocking, read-only)
        tray_open = "tray is open" in joined_low
        if not self.is_stdio:
            try:
                fd_st = os.open(dev_arg, os.O_RDONLY | os.O_NONBLOCK)
                try:
                    drv_st = fcntl.ioctl(fd_st, CDROM_DRIVE_STATUS, 0)
                    if drv_st == CDS_TRAY_OPEN:
                        tray_open = True
                finally:
                    os.close(fd_st)
            except OSError:
                pass

        # Read live hardware model/rev from sysfs or xorriso output
        live_model = self.drive_model
        live_rev = self.drive_revision
        if not self.is_stdio:
            sys_m, sys_r = _read_sysfs_drive_identity(dev_arg)
            if sys_m:
                live_model = sys_m
            if sys_r:
                live_rev = sys_r
        for line in results + infos:
            if line.startswith("Drive type"):
                m_drv = re.search(r"vendor\s+'([^']*)'\s+product\s+'([^']*)'\s+revision\s+'([^']*)'", line)
                if m_drv and not self.is_stdio:
                    v, p, r = m_drv.group(1).strip(), m_drv.group(2).strip(), m_drv.group(3).strip()
                    if p:
                        live_model = f"{v} {p}".strip() if v and v.lower() not in p.lower() else p
                    if r:
                        live_rev = r

        if (
            tray_open
            or "no media" in joined_low
            or "is not present" in joined_low
            or "no medium found" in joined_low
            or "unsuitable for reading" in joined_low
        ):
            return MediaSnapshot(
                backend_kind=self.backend_kind,
                drive_model=live_model,
                drive_revision=live_rev,
                device_id=self.device,
                tray_open=tray_open,
                tray_locked=self._tray_locked,
                media_present=False,
                media_profile=MediaProfile.NONE,
                media_status=MediaStatus.EMPTY_TRAY,
            )

        profile = MediaProfile.UNKNOWN
        status = MediaStatus.UNKNOWN
        volume_id: Optional[str] = None
        used_bytes = 0
        free_bytes = 0
        has_iso = False
        toc_lines: List[str] = []

        for line in results + infos:
            if line.startswith("Media current:"):
                profile = _map_media_profile(line.split(":", 1)[1])
            elif line.startswith("Media status"):
                low = line.lower()
                if "is blank" in low:
                    status = MediaStatus.BLANK
                elif "is appendable" in low:
                    status = MediaStatus.APPENDABLE
                elif "is closed" in low or "is written" in low:
                    status = MediaStatus.CLOSED
            elif line.startswith("Volume id"):
                m = re.search(r"'([^']*)'", line)
                if m and m.group(1).strip():
                    volume_id = m.group(1).strip()
                    has_iso = True
            elif line.startswith("ISO offers") or line.startswith("ISO loaded") or line.startswith("ISO session"):
                has_iso = True
                toc_lines.append(line)
            elif line.startswith("Media blocks"):
                m = re.search(r"(\d+)\s+readable\s*,\s*(\d+)\s+writable\s*,\s*(\d+)\s+overall", line)
                if m:
                    used_bytes = int(m.group(1)) * 2048
                    free_bytes = int(m.group(2)) * 2048

        if self.is_stdio:
            cap = DEFAULT_PROFILE_CAPACITY[MediaProfile.DVD_PLUS_RW]
            used_bytes = raw_path.stat().st_size if raw_path.exists() else 0
            free_bytes = max(0, cap - used_bytes)
        else:
            cap = used_bytes + free_bytes if (used_bytes + free_bytes) > 0 else DEFAULT_PROFILE_CAPACITY.get(profile, 0)

        fs_type = "none"
        if status != MediaStatus.BLANK and _detect_pure_udf_signature(raw_path):
            fs_type = "pure_udf"
        elif has_iso:
            fs_type = "iso9660"
        elif status != MediaStatus.BLANK and used_bytes > 0:
            fs_type = "unknown"

        has_data = status not in (MediaStatus.BLANK, MediaStatus.EMPTY_TRAY) and (used_bytes > 0 or has_iso)
        if rc != 0 and fs_type == "pure_udf":
            status = MediaStatus.CLOSED
            has_data = True

        return MediaSnapshot(
            backend_kind=self.backend_kind,
            drive_model=live_model,
            drive_revision=live_rev,
            device_id=self.device,
            tray_open=False,
            tray_locked=self._tray_locked,
            media_present=True,
            media_profile=profile,
            media_status=status,
            filesystem_type=fs_type,
            volume_id=volume_id,
            capacity_bytes=cap,
            used_bytes=used_bytes,
            free_bytes=free_bytes,
            has_data=has_data,
            toc_summary=";".join(toc_lines[:4]),
        )

    async def eject(self) -> None:
        if self.is_stdio:
            return
        dev_arg = self._effective_dev_arg()
        rc, _out, err = await self._run_xorriso(["-outdev", dev_arg, "-eject", "all"])
        if rc != 0:
            raise BackendError("EJECT_FAILED", f"Falha ao ejetar bandeja: {err.strip()}")

    async def erase_or_format(
        self,
        mode: EraseMode,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> None:
        dev_arg = self._effective_dev_arg()
        if progress_cb:
            await progress_cb("erasing", 10.0, "Preparando apagamento/formatação da mídia regravável...")

        if self.is_stdio:
            # For stdio: pseudo-drive tests, invoke xorriso -blank as_needed so CLI path is exercised
            raw = self._raw_file_path()
            raw.parent.mkdir(parents=True, exist_ok=True)
            if not raw.exists():
                raw.write_bytes(b"")
            rc, _out, err = await self._run_xorriso(["-outdev", dev_arg, "-blank", "as_needed"])
            if rc != 0:
                raise BackendError("ERASE_FAILED", f"Falha ao apagar alvo stdio: {err.strip()}")
            if raw.exists():
                raw.write_bytes(b"")
            if progress_cb:
                await progress_cb("erasing", 100.0, "Mídia limpa com sucesso.")
            return

        if mode == EraseMode.FAST:
            args = ["-outdev", dev_arg, "-blank", "fast"]
        elif mode == EraseMode.FULL:
            args = ["-outdev", dev_arg, "-blank", "all"]
        elif mode == EraseMode.RESTRICTED_OVERWRITE:
            args = ["-outdev", dev_arg, "-format", "as_needed"]
        elif mode == EraseMode.DEFORMAT:
            args = ["-outdev", dev_arg, "-blank", "deformat"]
        else:
            raise BackendError("UNSUPPORTED_ERASE_MODE", f"Modo de apagamento não suportado: {mode}")

        rc, _out, err = await self._run_xorriso(args)
        if rc != 0:
            raise BackendError("ERASE_FAILED", f"Falha ao apagar/formatar mídia: {err.strip()}")
        if progress_cb:
            await progress_cb("erasing", 100.0, "Operação na mídia regravável concluída.")

    async def burn_files(
        self,
        staging_files_dir: Path,
        volume_label: str,
        progress_cb: Optional[ProgressCallback] = None,
        allow_overwrite: bool = False,
    ) -> None:
        clean_label = validate_volume_label(volume_label)
        dev_arg = self._effective_dev_arg()
        if progress_cb:
            await progress_cb("burning", 15.0, "Gravando arquivos diretamente do staging (ISO 9660 + Rock Ridge + Joliet)...")

        if self.is_stdio:
            raw = self._raw_file_path()
            raw.parent.mkdir(parents=True, exist_ok=True)
            if raw.exists():
                raw.unlink()

        args = ["-outdev", dev_arg]
        # NEVER auto-blank physical media unless explicit user confirmation was verified (Hard Constraint 5)
        if self.is_stdio or allow_overwrite:
            args.extend(["-blank", "as_needed"])
        args.extend(
            [
                "-volid",
                clean_label,
                "-joliet",
                "on",
                "-rockridge",
                "on",
                "-md5",
                "on",
                "-fs",
                self.fifo_size,
                "-map",
                str(staging_files_dir),
                "/",
                "-commit",
            ]
        )
        rc, out, err = await self._run_xorriso(args)
        if rc != 0:
            raise BackendError("BURN_FAILED", f"Falha na gravação via xorriso: {(err or out).strip()}")
        if progress_cb:
            await progress_cb("finalizing", 100.0, "Gravação finalizada.")

    async def burn_iso(
        self,
        iso_path: Path,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> None:
        dev_arg = self._effective_dev_arg()
        if progress_cb:
            await progress_cb("burning", 15.0, "Gravando imagem ISO...")

        if self.is_stdio:
            raw = self._raw_file_path()
            raw.parent.mkdir(parents=True, exist_ok=True)
            if raw.exists():
                raw.unlink()

        # Omit fixed -dao so libburn selects SAO/DAO or overwritable mode cleanly per real media profile
        args = [
            "-as",
            "cdrecord",
            "-v",
            f"fs={self.fifo_size}",
            f"dev={dev_arg}",
            str(iso_path),
        ]
        rc, out, err = await self._run_xorriso(args)
        if rc != 0:
            raise BackendError("BURN_ISO_FAILED", f"Falha na gravação da ISO via xorriso: {(err or out).strip()}")
        if progress_cb:
            await progress_cb("finalizing", 100.0, "Gravação da imagem ISO finalizada.")

    async def verify_files_sha256(
        self,
        manifest: Dict,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> bool:
        """Independent SHA-256 verification (REV-07): check_media + osirrox extract & SHA-256."""
        dev_arg = self._effective_dev_arg()
        if progress_cb:
            await progress_cb("verifying", 10.0, "Verificando setores físicos da mídia (-check_media)...")

        rc_cm, out_cm, err_cm = await self._run_xorriso(["-indev", dev_arg, "-check_media", "--"])
        if rc_cm != 0:
            raise BackendError("VERIFY_MEDIA_FAILED", f"Erro na leitura de setores da mídia: {(err_cm or out_cm).strip()}")
        results_cm, _infos = parse_pkt_output(out_cm)
        for line in results_cm:
            if line.startswith("Media region") and ("-" in line or "bad" in line.lower()):
                raise BackendError("BAD_SECTORS_DETECTED", f"Setores defeituosos detectados: {line}")

        files = manifest.get("files", [])
        total = max(1, len(files))
        with tempfile.TemporaryDirectory(prefix="openburnbolt_verify_") as tmp:
            tmp_dir = Path(tmp)
            for idx, entry in enumerate(files):
                rel = validate_relative_path(entry["relative_path"])
                expected_sha = entry["sha256"].lower()
                expected_size = int(entry["size_bytes"])
                out_file = tmp_dir / f"v_{idx}"
                rc_ex, out_ex, err_ex = await self._run_xorriso(
                    ["-osirrox", "on", "-indev", dev_arg, "-extract", f"/{rel}", str(out_file)]
                )
                if rc_ex != 0 or not out_file.exists():
                    raise BackendError(
                        "VERIFY_EXTRACT_FAILED",
                        f"Não foi possível reler '{rel}' da mídia gravada: {(err_ex or out_ex).strip()}",
                    )
                actual_size = out_file.stat().st_size
                actual_sha = sha256_file(out_file)
                out_file.unlink(missing_ok=True)
                if actual_size != expected_size or actual_sha != expected_sha:
                    raise BackendError(
                        "VERIFY_SHA256_MISMATCH",
                        f"Divergência SHA-256 no arquivo gravado '{rel}' (esperado {expected_sha[:12]}..., lido {actual_sha[:12]}...).",
                    )
                if progress_cb:
                    pct = 20.0 + (80.0 * (idx + 1) / total)
                    await progress_cb("verifying", pct, f"Verificado SHA-256 ({idx + 1}/{total})...")
        return True

    async def verify_iso_sha256(
        self,
        expected_sha256: str,
        expected_size: int,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> bool:
        """Read back exact ISO byte length from medium and compare full SHA-256 (REV-07)."""
        raw_path = self._raw_file_path()
        if progress_cb:
            await progress_cb("verifying", 10.0, "Relendo imagem ISO gravada para conferência SHA-256...")
        if not raw_path.exists():
            raise BackendError("VERIFY_DEVICE_MISSING", "Dispositivo/imagem não disponível para verificação.")

        h = hashlib.sha256()
        remaining = expected_size
        read_total = 0
        chunk_size = 1024 * 1024
        with raw_path.open("rb") as fh:
            while remaining > 0:
                chunk = fh.read(min(chunk_size, remaining))
                if not chunk:
                    raise BackendError(
                        "VERIFY_TRUNCATED_DISC",
                        f"Leitura encerrada antes do tamanho esperado ({read_total}/{expected_size} bytes).",
                    )
                h.update(chunk)
                read_total += len(chunk)
                remaining -= len(chunk)
                if progress_cb and expected_size > 0:
                    pct = 10.0 + (90.0 * read_total / expected_size)
                    await progress_cb("verifying", pct, "Conferindo integridade SHA-256 da ISO gravada...")

        actual = h.hexdigest()
        if actual != expected_sha256.lower():
            raise BackendError(
                "VERIFY_ISO_SHA256_MISMATCH",
                f"SHA-256 da ISO relida divergiu do original (esperado {expected_sha256[:12]}..., lido {actual[:12]}...).",
            )
        return True

    async def list_disc_tree(self) -> tuple[str, Optional[str], List[DiscTreeEntry]]:
        snap = await self.inspect_media()
        if not snap.media_present or not snap.has_data:
            return snap.filesystem_type, snap.volume_id, []
        if snap.filesystem_type == "pure_udf":
            raise BackendError(
                "UNSUPPORTED_FILESYSTEM_PURE_UDF",
                "Este disco utiliza UDF puro (sem ponte ISO 9660), formato não suportado no MVP v1.0.",
            )
        if snap.filesystem_type != "iso9660":
            raise BackendError(
                "UNSUPPORTED_FILESYSTEM",
                "Sistema de arquivos do disco não reconhecido como ISO 9660 / Rock Ridge / Joliet.",
            )

        dev_arg = self._effective_dev_arg()
        rc, out, err = await self._run_xorriso(["-indev", dev_arg, "-find", "/", "-exec", "lsdl"])
        if rc != 0:
            raise BackendError("LIST_TREE_FAILED", f"Falha ao listar arquivos do disco: {(err or out).strip()}")

        results, _infos = parse_pkt_output(out)
        entries: List[DiscTreeEntry] = []
        for line in results:
            m = LSDL_LINE_RE.match(line.strip())
            if not m:
                continue
            mode = m.group("mode")
            size = int(m.group("size"))
            raw_p = m.group("path")
            if raw_p in ("/", ""):
                continue
            # Ignore symlinks for safety (A2)
            if mode.startswith("l"):
                continue
            rel = validate_relative_path(raw_p.lstrip("/"))
            name = rel.rsplit("/", 1)[-1]
            entries.append(
                DiscTreeEntry(
                    path=rel,
                    name=name,
                    is_dir=mode.startswith("d"),
                    size_bytes=0 if mode.startswith("d") else size,
                )
            )
        return snap.filesystem_type, snap.volume_id, entries

    async def extract_files(
        self,
        disc_paths: List[str],
        dest_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        check_space_cb: Optional[Callable[[int], None]] = None,
    ) -> List[Path]:
        snap = await self.inspect_media()
        if snap.filesystem_type == "pure_udf":
            raise BackendError(
                "UNSUPPORTED_FILESYSTEM_PURE_UDF",
                "Disco UDF puro não é suportado no MVP v1.0.",
            )
        dev_arg = self._effective_dev_arg()
        dest_dir.mkdir(parents=True, exist_ok=True)
        extracted: List[Path] = []
        total = max(1, len(disc_paths))
        for idx, raw_rel in enumerate(disc_paths):
            rel = validate_relative_path(raw_rel)
            if check_space_cb:
                check_space_cb(4 * 1024 * 1024)
            target = safe_resolve_under(dest_dir, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            rc, out, err = await self._run_xorriso(
                ["-osirrox", "on", "-indev", dev_arg, "-extract", f"/{rel}", str(target)]
            )
            if rc != 0 or not target.exists():
                raise BackendError("EXTRACT_FAILED", f"Falha ao extrair '{rel}': {(err or out).strip()}")
            if target.is_symlink():
                target.unlink(missing_ok=True)
                raise BackendError("SYMLINK_BLOCKED", f"Link simbólico bloqueado na extração: '{rel}'.")
            extracted.append(target)
            if progress_cb:
                await progress_cb("extracting", 100.0 * (idx + 1) / total, f"Extraído {idx + 1}/{total}...")
        return extracted

    async def create_iso_from_disc(
        self,
        dest_iso_path: Path,
        progress_cb: Optional[ProgressCallback] = None,
        check_space_cb: Optional[Callable[[int], None]] = None,
    ) -> Path:
        snap = await self.inspect_media()
        if not snap.media_present or not snap.has_data:
            raise BackendError("EMPTY_DISC", "Não há disco de dados inserido para criar imagem ISO.")
        raw_path = self._raw_file_path()
        dest_iso_path.parent.mkdir(parents=True, exist_ok=True)
        total = snap.used_bytes if snap.used_bytes > 0 else (raw_path.stat().st_size if self.is_stdio else 0)
        copied = 0
        chunk_size = 1024 * 1024
        last_reported_pct = -5.0

        def _read_next(fh, limit: int) -> bytes:
            return fh.read(limit)

        with raw_path.open("rb") as src, dest_iso_path.open("wb") as dst:
            while True:
                if total > 0 and copied >= total:
                    break
                to_read = chunk_size if total == 0 else min(chunk_size, total - copied)
                if check_space_cb:
                    check_space_cb(to_read)
                data = await asyncio.to_thread(_read_next, src, to_read)
                if not data:
                    break
                await asyncio.to_thread(dst.write, data)
                copied += len(data)
                if progress_cb and total > 0:
                    pct = min(100.0, 100.0 * copied / total)
                    if pct - last_reported_pct >= 2.0 or pct >= 100.0:
                        last_reported_pct = pct
                        await progress_cb("extracting", pct, f"Lendo disco para imagem ISO ({copied // (1024*1024)} MiB)...")
            await asyncio.to_thread(dst.flush)
            await asyncio.to_thread(os.fsync, dst.fileno())
        return dest_iso_path
