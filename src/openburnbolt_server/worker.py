# SPDX-License-Identifier: GPL-3.0-or-later
"""Simple single-drive operation manager with mutex lock, crash recovery (indeterminate), and privacy redaction."""

from __future__ import annotations

import asyncio
import shutil
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from openburnbolt_server.backends.base import BackendError, MediaSnapshot, OpticalDriveBackend
from openburnbolt_server.config import ServerConfig
from openburnbolt_server.db import Database, utc_iso
from openburnbolt_server.storage import InsufficientStorageError, StorageGuard
from openburnbolt_server.uploads import StagingError, StagingManager
from openburnbolt_shared.schemas import (
    DriveState,
    DriveStatusResponse,
    EraseMode,
    OperationStatus,
    OperationType,
    OperationView,
    StartOperationRequest,
    StatusSummaryResponse,
)
from openburnbolt_shared.validation import (
    safe_resolve_under,
    supported_erase_modes_for,
    validate_volume_label,
)

PHYSICAL_ACTIVE_STATUSES = {
    OperationStatus.BURNING.value,
    OperationStatus.ERASING.value,
    OperationStatus.FORMATTING.value,
    OperationStatus.FINALIZING.value,
}

WRITE_OR_ERASE_OPS = {
    OperationType.BURN_FILES,
    OperationType.BURN_ISO,
    OperationType.ERASE_RW,
    OperationType.FORMAT_RW,
}


class ServiceError(RuntimeError):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        super().__init__(message)


def _generic_phase_for_other_client(status: str) -> str:
    mapping = {
        OperationStatus.PREPARING.value: "Preparando gravador",
        OperationStatus.ERASING.value: "Apagando mídia regravável",
        OperationStatus.FORMATTING.value: "Formatando mídia regravável",
        OperationStatus.BURNING.value: "Gravando disco",
        OperationStatus.FINALIZING.value: "Finalizando disco",
        OperationStatus.VERIFYING.value: "Verificando integridade",
        OperationStatus.EXTRACTING.value: "Lendo disco",
        OperationStatus.COMPLETED.value: "Operação concluída",
        OperationStatus.VERIFIED.value: "Concluída e verificada",
        OperationStatus.INDETERMINATE.value: "Interrompida — requer conferência",
        OperationStatus.FAILED.value: "Falhou",
        OperationStatus.CANCELLED.value: "Cancelada",
    }
    return mapping.get(status, "Operação em andamento")


def serialize_operation(row: Dict[str, Any], caller_client_id: str) -> OperationView:
    """Privacy redaction: other clients never see filenames, volume labels, or error paths (REV-05)."""
    is_mine = row["client_id"] == caller_client_id
    if is_mine:
        return OperationView(
            operation_id=row["operation_id"],
            operation_type=OperationType(row["operation_type"]),
            status=OperationStatus(row["status"]),
            progress_pct=float(row["progress_pct"]),
            phase_message=row["phase_message"] or "",
            is_mine=True,
            owner_label="Você",
            started_at=row["started_at"],
            updated_at=row["updated_at"],
            finished_at=row["finished_at"],
            volume_label=row["volume_label"],
            file_count=row["file_count"],
            total_bytes=row["total_bytes"],
            verify_after_burn=bool(row["verify_after_burn"]),
            verified_sha256=(None if row["verified_sha256"] is None else bool(row["verified_sha256"])),
            error_code=row["error_code"],
            error_detail=row["error_detail"],
            artifact_ready=bool(row["artifact_path"] and Path(row["artifact_path"]).exists()),
        )
    return OperationView(
        operation_id=row["operation_id"],
        operation_type=OperationType(row["operation_type"]),
        status=OperationStatus(row["status"]),
        progress_pct=float(row["progress_pct"]),
        phase_message=_generic_phase_for_other_client(row["status"]),
        is_mine=False,
        owner_label="Outro cliente",
        started_at=row["started_at"],
        updated_at=row["updated_at"],
        finished_at=row["finished_at"],
        volume_label=None,
        file_count=None,
        total_bytes=None,
        verify_after_burn=None,
        verified_sha256=None,
        error_code=None,
        error_detail=None,
        artifact_ready=False,
    )


class DriveController:
    """Simple, rock-solid single-drive controller (1 operation at a time via mutex)."""

    def __init__(
        self,
        config: ServerConfig,
        db: Database,
        storage: StorageGuard,
        staging: StagingManager,
        backend: OpticalDriveBackend,
    ) -> None:
        self.config = config
        self.db = db
        self.storage = storage
        self.staging = staging
        self.backend = backend
        self._lock = asyncio.Lock()
        self._active_task: Optional[asyncio.Task] = None
        self._active_op_id: Optional[str] = None
        self._active_op_type: Optional[OperationType] = None
        self._cancel_requested: bool = False
        self._cached_snap: Optional[MediaSnapshot] = None

    async def startup(self) -> Dict[str, Any]:
        """Safe startup recovery: NEVER auto-restart an interrupted physical burn/erase (REV-04)."""
        now_iso = utc_iso()
        self.db.bump_tray_epoch()
        orphans_cleaned = self.staging.cleanup_orphans_on_startup()

        indeterminate_ids: List[str] = []
        interrupted_phys = self.db.query_all(
            "SELECT * FROM operations WHERE status IN ('burning','erasing','formatting','finalizing')"
        )
        if interrupted_phys:
            for row in interrupted_phys:
                with self.db.transaction() as cur:
                    cur.execute(
                        """
                        UPDATE operations
                        SET status = ?, error_code = ?, error_detail = ?, phase_message = ?,
                            updated_at = ?, finished_at = ?
                        WHERE operation_id = ?
                        """,
                        (
                            OperationStatus.INDETERMINATE.value,
                            "INTERRUPTED_PHYSICAL_OP",
                            "Operação física interrompida por falha ou reinicialização do servidor. Confira o disco na bandeja.",
                            "Resultado indeterminado — confira o disco",
                            now_iso,
                            now_iso,
                            row["operation_id"],
                        ),
                    )
                indeterminate_ids.append(row["operation_id"])
            self.db.set_needs_reinspection(
                True,
                "Uma gravação ou apagamento foi interrompido por reinicialização. Clique em Atualizar mídia após conferir o disco.",
            )
            try:
                await self.backend.lock_tray(False)
            except Exception:
                pass

        # Mark interrupted non-physical operations as failed
        non_phys = self.db.query_all(
            "SELECT * FROM operations WHERE status IN ('preparing','verifying','extracting')"
        )
        for row in non_phys:
            with self.db.transaction() as cur:
                cur.execute(
                    """
                    UPDATE operations
                    SET status = ?, error_code = ?, error_detail = ?, updated_at = ?, finished_at = ?
                    WHERE operation_id = ?
                    """,
                    (
                        OperationStatus.FAILED.value,
                        "INTERRUPTED_BY_RESTART",
                        "Operação interrompida pela reinicialização do servidor.",
                        now_iso,
                        now_iso,
                        row["operation_id"],
                    ),
                )

        self._cached_snap = await self.backend.inspect_media()
        return {
            "indeterminate_operations": indeterminate_ids,
            "staging_orphans_cleaned": orphans_cleaned,
        }

    async def shutdown(self) -> None:
        if self._active_task is not None and not self._active_task.done():
            await self.backend.abort_active_process()
            self._active_task.cancel()
            try:
                await self._active_task
            except (asyncio.CancelledError, Exception):
                pass

    async def get_drive_status(self, force_refresh: bool = False) -> DriveStatusResponse:
        meta = self.db.get_drive_meta()
        if force_refresh and self._lock.locked():
            raise ServiceError(409, "DRIVE_BUSY", "O gravador está ocupado no momento.")
        if not self._lock.locked():
            if await self.backend.check_media_changed():
                self.db.bump_tray_epoch()
                self._cached_snap = await self.backend.inspect_media()
                meta = self.db.get_drive_meta()
            elif force_refresh or self._cached_snap is None:
                self._cached_snap = await self.backend.inspect_media()
            if force_refresh and meta["needs_reinspection"]:
                self.db.set_needs_reinspection(False)
                meta = self.db.get_drive_meta()
        snap = self._cached_snap
        assert snap is not None
        epoch = int(meta["tray_change_epoch"])
        token = snap.compute_state_token(epoch)
        if self._active_op_id is not None:
            dstate = DriveState.BUSY
        elif meta["needs_reinspection"]:
            dstate = DriveState.NEEDS_REINSPECTION
        else:
            dstate = DriveState.IDLE

        return DriveStatusResponse(
            backend_kind=snap.backend_kind,
            drive_model=snap.drive_model,
            drive_revision=snap.drive_revision,
            device_id=snap.device_id,
            state=dstate,
            tray_open=snap.tray_open,
            tray_locked=snap.tray_locked,
            tray_change_epoch=epoch,
            media_state_token=token,
            media_present=snap.media_present,
            media_profile=snap.media_profile,
            media_status=snap.media_status,
            filesystem_type=snap.filesystem_type,
            volume_id=snap.volume_id,
            capacity_bytes=snap.capacity_bytes,
            used_bytes=snap.used_bytes,
            free_bytes=snap.free_bytes,
            is_rewritable=snap.is_rewritable,
            has_data=snap.has_data,
            supported_erase_modes=snap.supported_erase_modes,
            active_operation_id=self._active_op_id,
            needs_reinspection_reason=meta["reinspection_reason"],
        )

    async def get_status_summary(
        self,
        caller_client_id: str,
        caller_name: Optional[str] = None,
        caller_role: Optional[str] = None,
    ) -> StatusSummaryResponse:
        drive = await self.get_drive_status(force_refresh=False)
        storage = self.storage.get_status()
        active_view: Optional[OperationView] = None
        if self._active_op_id:
            row = self.db.query_one("SELECT * FROM operations WHERE operation_id = ?", (self._active_op_id,))
            if row:
                active_view = serialize_operation(row, caller_client_id)

        # Last finished operation belonging to THIS client (preserves privacy between the 3 clients)
        last_row = self.db.query_one(
            "SELECT * FROM operations WHERE client_id = ? AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1",
            (caller_client_id,),
        )
        last_view = serialize_operation(last_row, caller_client_id) if last_row else None
        from openburnbolt_shared.schemas import Role

        return StatusSummaryResponse(
            drive=drive,
            storage=storage,
            active_operation=active_view,
            last_operation=last_view,
            client_id=caller_client_id,
            client_name=caller_name,
            client_role=Role(caller_role) if caller_role else None,
        )

    async def eject_tray(self) -> DriveStatusResponse:
        if self._active_op_id is not None or self._lock.locked():
            raise ServiceError(409, "DRIVE_BUSY", "Não é possível abrir a bandeja durante uma operação em andamento.")
        async with self._lock:
            await self.backend.lock_tray(False)
            await self.backend.eject()
            self.db.bump_tray_epoch()
            self._cached_snap = await self.backend.inspect_media()
        return await self.get_drive_status(force_refresh=False)

    async def start_operation(self, caller_client_id: str, req: StartOperationRequest) -> OperationView:
        # 1. Simple busy check (1 operation at a time — no complex multi-tenant queue)
        if self._active_op_id is not None or self._lock.locked():
            raise ServiceError(
                409,
                "DRIVE_BUSY",
                "O gravador está ocupado com outra operação. Aguarde a conclusão e tente novamente.",
            )

        is_write_or_erase = req.operation_type in WRITE_OR_ERASE_OPS
        meta = self.db.get_drive_meta()
        if is_write_or_erase and meta["needs_reinspection"]:
            raise ServiceError(
                409,
                "DRIVE_NEEDS_REINSPECTION",
                "O gravador precisa ser atualizado e conferido após uma operação interrompida.",
            )

        # Refresh media state before validating destructive rules
        if await self.backend.check_media_changed():
            self.db.bump_tray_epoch()
            self._cached_snap = await self.backend.inspect_media()
        drive = await self.get_drive_status(force_refresh=False)

        if is_write_or_erase:
            if (
                req.expected_tray_change_epoch is not None
                and req.expected_tray_change_epoch != drive.tray_change_epoch
            ) or (
                req.expected_media_state_token is not None
                and req.expected_media_state_token != drive.media_state_token
            ):
                raise ServiceError(
                    409,
                    "MEDIA_STATE_CHANGED",
                    "O disco na bandeja mudou desde a última consulta. Atualize e confirme a mídia atual.",
                )
            if not drive.media_present:
                raise ServiceError(400, "NO_MEDIA", "Nenhuma mídia inserida no gravador.")

        # Validate erase/format rules
        if req.operation_type in (OperationType.ERASE_RW, OperationType.FORMAT_RW):
            if not drive.is_rewritable:
                raise ServiceError(
                    400,
                    "MEDIA_NOT_REWRITABLE",
                    f"Mídias {drive.media_profile.value} não podem ser apagadas.",
                )
            mode = req.erase_mode or (
                EraseMode.RESTRICTED_OVERWRITE if req.operation_type == OperationType.FORMAT_RW else EraseMode.FAST
            )
            if mode not in supported_erase_modes_for(drive.media_profile):
                raise ServiceError(400, "UNSUPPORTED_ERASE_MODE", f"Modo '{mode.value}' não suportado nesta mídia.")
            if drive.has_data and not req.confirm_data_loss:
                raise ServiceError(
                    409,
                    "CONFIRM_DATA_LOSS_REQUIRED",
                    "A mídia regravável contém dados. É obrigatória confirmação explícita de perda de dados.",
                )

        # Validate burn rules & staging
        sess = None
        volume_label: Optional[str] = None
        file_count: Optional[int] = None
        total_bytes: Optional[int] = None
        if req.operation_type in (OperationType.BURN_FILES, OperationType.BURN_ISO):
            if drive.has_data:
                if not drive.is_rewritable:
                    raise ServiceError(400, "MEDIA_NOT_BLANK", "Disco não regravável já contém dados.")
                if not req.confirm_data_loss:
                    raise ServiceError(
                        409,
                        "CONFIRM_DATA_LOSS_REQUIRED",
                        "A mídia regravável contém dados. Confirme explicitamente a sobrescrita.",
                    )
            if not req.staging_id:
                raise ServiceError(400, "STAGING_REQUIRED", "Envie os arquivos antes de iniciar a gravação.")
            sess = self.staging.get_session(req.staging_id, caller_client_id)
            if len(sess.files) == 0:
                raise ServiceError(400, "STAGING_EMPTY", "Nenhum arquivo foi recebido nesta sessão de envio.")
            if req.operation_type == OperationType.BURN_ISO and sess.kind != "iso":
                raise ServiceError(400, "STAGING_KIND_MISMATCH", "Sessão de envio não é de imagem ISO.")
            if drive.capacity_bytes > 0 and sess.received_bytes > drive.capacity_bytes:
                raise ServiceError(400, "MEDIA_CAPACITY_EXCEEDED", "Arquivos excedem a capacidade da mídia inserida.")
            volume_label = validate_volume_label(req.volume_label or sess.volume_label)
            file_count = len(sess.files)
            total_bytes = sess.received_bytes
            sess.in_use = True

        if req.operation_type == OperationType.EXTRACT_FILES:
            if not req.extract_paths:
                raise ServiceError(400, "EXTRACT_PATHS_REQUIRED", "Selecione ao menos um arquivo para copiar.")
            self.storage.ensure_space_for(max(1024 * 1024, drive.used_bytes))
        elif req.operation_type == OperationType.CREATE_ISO:
            if not drive.media_present or not drive.has_data:
                raise ServiceError(400, "EMPTY_DISC", "Nenhum disco de dados inserido.")
            self.storage.ensure_space_for(max(1024 * 1024, drive.used_bytes))

        # Acquire lock synchronously before launching background task (eliminates 3-client race!)
        await self._lock.acquire()
        op_id = f"op_{uuid.uuid4().hex[:12]}"
        now_iso = utc_iso()
        self._active_op_id = op_id
        self._active_op_type = req.operation_type
        self._cancel_requested = False

        with self.db.transaction() as cur:
            cur.execute(
                """
                INSERT INTO operations (
                    operation_id, client_id, operation_type, status, progress_pct, phase_message,
                    volume_label, file_count, total_bytes, verify_after_burn, started_at, updated_at
                ) VALUES (?, ?, ?, ?, 0.0, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    op_id,
                    caller_client_id,
                    req.operation_type.value,
                    OperationStatus.PREPARING.value,
                    "Iniciando operação...",
                    volume_label,
                    file_count,
                    total_bytes,
                    1 if req.verify_after_burn else 0,
                    now_iso,
                    now_iso,
                ),
            )

        self._active_task = asyncio.create_task(
            self._run_operation(op_id, caller_client_id, req, sess, volume_label)
        )
        row = self.db.query_one("SELECT * FROM operations WHERE operation_id = ?", (op_id,))
        assert row is not None
        return serialize_operation(row, caller_client_id)

    async def cancel_operation(
        self, operation_id: str, caller_client_id: str, is_admin: bool, force_active: bool = False
    ) -> OperationView:
        row = self.db.query_one("SELECT * FROM operations WHERE operation_id = ?", (operation_id,))
        if row is None:
            raise ServiceError(404, "OPERATION_NOT_FOUND", "Operação não encontrada.")
        if row["client_id"] != caller_client_id and not is_admin:
            raise ServiceError(403, "FORBIDDEN", "Apenas o solicitante ou um administrador pode cancelar.")
        if row["finished_at"] is not None:
            raise ServiceError(409, "ALREADY_FINISHED", "A operação já foi finalizada.")
        if row["status"] in PHYSICAL_ACTIVE_STATUSES and not force_active:
            raise ServiceError(
                409,
                "CONFIRM_ACTIVE_CANCEL",
                "Interromper uma gravação ou apagamento em andamento pode inutilizar o disco. Confirme para interromper.",
            )
        self._cancel_requested = True
        await self.backend.abort_active_process()
        updated = self.db.query_one("SELECT * FROM operations WHERE operation_id = ?", (operation_id,))
        assert updated is not None
        return serialize_operation(updated, caller_client_id)

    def _update_op(
        self,
        op_id: str,
        *,
        status: Optional[OperationStatus] = None,
        progress_pct: Optional[float] = None,
        phase_message: Optional[str] = None,
        verified_sha256: Optional[bool] = None,
        error_code: Optional[str] = None,
        error_detail: Optional[str] = None,
        artifact_path: Optional[str] = None,
        finished: bool = False,
    ) -> None:
        now_iso = utc_iso()
        sets = ["updated_at = ?"]
        params: List[Any] = [now_iso]
        if status is not None:
            sets.append("status = ?")
            params.append(status.value)
        if progress_pct is not None:
            sets.append("progress_pct = ?")
            params.append(round(float(progress_pct), 2))
        if phase_message is not None:
            sets.append("phase_message = ?")
            params.append(phase_message)
        if verified_sha256 is not None:
            sets.append("verified_sha256 = ?")
            params.append(1 if verified_sha256 else 0)
        if error_code is not None:
            sets.append("error_code = ?")
            params.append(error_code)
        if error_detail is not None:
            sets.append("error_detail = ?")
            params.append(error_detail)
        if artifact_path is not None:
            sets.append("artifact_path = ?")
            params.append(artifact_path)
        if finished:
            sets.append("finished_at = ?")
            params.append(now_iso)
        params.append(op_id)
        with self.db.transaction() as cur:
            cur.execute(f"UPDATE operations SET {', '.join(sets)} WHERE operation_id = ?", tuple(params))

    async def _run_operation(
        self,
        op_id: str,
        caller_client_id: str,
        req: StartOperationRequest,
        sess: Any,
        volume_label: Optional[str],
    ) -> None:
        locked_tray = False
        op = req.operation_type

        async def progress_cb(phase: str, pct: float, msg: str) -> None:
            st_map = {
                "preparing": OperationStatus.PREPARING,
                "erasing": OperationStatus.ERASING,
                "formatting": OperationStatus.FORMATTING,
                "burning": OperationStatus.BURNING,
                "finalizing": OperationStatus.FINALIZING,
                "verifying": OperationStatus.VERIFYING,
                "extracting": OperationStatus.EXTRACTING,
            }
            self._update_op(op_id, status=st_map.get(phase), progress_pct=pct, phase_message=msg)

        try:
            locked_tray = await self.backend.lock_tray(True)

            if op in (OperationType.ERASE_RW, OperationType.FORMAT_RW):
                mode = req.erase_mode or (
                    EraseMode.RESTRICTED_OVERWRITE if op == OperationType.FORMAT_RW else EraseMode.FAST
                )
                await self.backend.erase_or_format(mode, progress_cb=progress_cb)
                self.db.bump_tray_epoch()
                self._update_op(
                    op_id,
                    status=OperationStatus.COMPLETED,
                    progress_pct=100.0,
                    phase_message="Mídia regravável pronta para uso.",
                    finished=True,
                )

            elif op == OperationType.BURN_FILES:
                assert sess is not None
                manifest = self.staging.load_manifest(sess)
                allow_ow = bool(
                    req.confirm_data_loss
                    and self._cached_snap is not None
                    and self._cached_snap.is_rewritable
                    and self._cached_snap.has_data
                )
                await self.backend.burn_files(
                    sess.staging_dir / "files",
                    volume_label or "OPENBURNBOLT",
                    progress_cb=progress_cb,
                    allow_overwrite=allow_ow,
                )
                self.db.bump_tray_epoch()
                if req.verify_after_burn:
                    await self.backend.verify_files_sha256(manifest, progress_cb=progress_cb)
                    self._update_op(
                        op_id,
                        status=OperationStatus.VERIFIED,
                        progress_pct=100.0,
                        phase_message="Gravação concluída e verificada (SHA-256).",
                        verified_sha256=True,
                        finished=True,
                    )
                else:
                    self._update_op(
                        op_id,
                        status=OperationStatus.COMPLETED,
                        progress_pct=100.0,
                        phase_message="Gravação finalizada (não verificada).",
                        verified_sha256=False,
                        finished=True,
                    )

            elif op == OperationType.BURN_ISO:
                assert sess is not None
                manifest = self.staging.load_manifest(sess)
                entry = manifest["files"][0]
                iso_path = safe_resolve_under(sess.staging_dir / "files", entry["relative_path"])
                await self.backend.burn_iso(iso_path, progress_cb=progress_cb)
                self.db.bump_tray_epoch()
                if req.verify_after_burn:
                    await self.backend.verify_iso_sha256(
                        entry["sha256"], int(entry["size_bytes"]), progress_cb=progress_cb
                    )
                    self._update_op(
                        op_id,
                        status=OperationStatus.VERIFIED,
                        progress_pct=100.0,
                        phase_message="Imagem ISO gravada e verificada (SHA-256).",
                        verified_sha256=True,
                        finished=True,
                    )
                else:
                    self._update_op(
                        op_id,
                        status=OperationStatus.COMPLETED,
                        progress_pct=100.0,
                        phase_message="Imagem ISO gravada (não verificada).",
                        verified_sha256=False,
                        finished=True,
                    )

            elif op == OperationType.EXTRACT_FILES:
                dest_dir = self.config.artifacts_dir / op_id / "raw"
                extracted = await self.backend.extract_files(
                    req.extract_paths or [],
                    dest_dir,
                    progress_cb=progress_cb,
                    check_space_cb=self.storage.ensure_space_for,
                )
                if len(extracted) == 1 and extracted[0].is_file():
                    art_path = extracted[0]
                else:
                    art_path = self.config.artifacts_dir / op_id / f"{op_id}_arquivos.zip"
                    with zipfile.ZipFile(art_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                        for fp in extracted:
                            if fp.is_file():
                                zf.write(fp, arcname=fp.relative_to(dest_dir).as_posix())
                    shutil.rmtree(dest_dir, ignore_errors=True)
                self._update_op(
                    op_id,
                    status=OperationStatus.COMPLETED,
                    progress_pct=100.0,
                    phase_message="Arquivos prontos para salvar.",
                    artifact_path=str(art_path),
                    finished=True,
                )

            elif op == OperationType.CREATE_ISO:
                iso_out = self.config.artifacts_dir / op_id / f"{op_id}.iso"
                await self.backend.create_iso_from_disc(
                    iso_out,
                    progress_cb=progress_cb,
                    check_space_cb=self.storage.ensure_space_for,
                )
                self._update_op(
                    op_id,
                    status=OperationStatus.COMPLETED,
                    progress_pct=100.0,
                    phase_message="Imagem ISO pronta para salvar.",
                    artifact_path=str(iso_out),
                    finished=True,
                )

            elif op == OperationType.VERIFY_DISC:
                await self.backend.list_disc_tree()
                self._update_op(
                    op_id,
                    status=OperationStatus.VERIFIED,
                    progress_pct=100.0,
                    phase_message="Leitura do disco verificada com sucesso.",
                    verified_sha256=True,
                    finished=True,
                )

        except (BackendError, InsufficientStorageError, StagingError, Exception) as exc:
            code = getattr(exc, "code", "INTERNAL_ERROR")
            final_status = OperationStatus.CANCELLED if self._cancel_requested else OperationStatus.FAILED
            if op in (OperationType.EXTRACT_FILES, OperationType.CREATE_ISO):
                self.storage.cleanup_directory(self.config.artifacts_dir / op_id)
            self._update_op(
                op_id,
                status=final_status,
                phase_message="Operação cancelada." if final_status == OperationStatus.CANCELLED else f"Falha: {exc}",
                error_code=code,
                error_detail=str(exc),
                finished=True,
            )
        finally:
            if locked_tray:
                try:
                    await self.backend.lock_tray(False)
                except Exception:
                    pass
            # Always clean up temporary burn staging files immediately after completion/failure
            if sess is not None:
                self.staging.release_session(sess.staging_id)
            self._active_op_id = None
            self._active_op_type = None
            self._cancel_requested = False
            self._cached_snap = await self.backend.inspect_media()
            if self._lock.locked():
                self._lock.release()
