# SPDX-License-Identifier: GPL-3.0-or-later
"""Lean FastAPI application for OpenBurnBolt Server v1.0 (Ubuntu 24.04 FastAPI 0.101 / Pydantic v1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from openburnbolt_server.backends.base import BackendError, OpticalDriveBackend
from openburnbolt_server.backends.simulated import SimulatedDriveBackend
from openburnbolt_server.backends.xorriso import XorrisoBackend
from openburnbolt_server.config import ServerConfig
from openburnbolt_server.db import Database
from openburnbolt_server.storage import InsufficientStorageError, StorageGuard
from openburnbolt_server.uploads import StagingError, StagingManager
from openburnbolt_server.worker import DriveController, ServiceError, serialize_operation
from openburnbolt_shared import __version__
from openburnbolt_shared.schemas import (
    CancelOperationRequest,
    CreateStagingRequest,
    CreateTokenRequest,
    CreateTokenResponse,
    DiscTreeResponse,
    DriveStatusResponse,
    HealthResponse,
    MediaProfile,
    MediaStatus,
    OperationView,
    Role,
    SimulateMediaRequest,
    StagingResponse,
    StartOperationRequest,
    StatusSummaryResponse,
    TokenSummary,
)
from openburnbolt_shared.validation import ValidationError


class ServerState:
    def __init__(
        self,
        config: ServerConfig,
        backend: Optional[OpticalDriveBackend] = None,
        statvfs_fn: Optional[Callable[[str], Tuple[int, int]]] = None,
    ) -> None:
        self.config = config
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = Database(config.db_path)
        self.storage = StorageGuard(config, statvfs_fn=statvfs_fn)
        self.staging = StagingManager(config, self.storage)
        if backend is not None:
            self.backend = backend
        elif config.backend_kind == "xorriso":
            self.backend = XorrisoBackend(device=config.optical_device)
        else:
            self.backend = SimulatedDriveBackend(
                work_dir=config.data_dir / "sim_drive",
                step_delay_seconds=config.sim_step_delay_seconds,
            )
        self.controller = DriveController(config, self.db, self.storage, self.staging, self.backend)
        self.recovery_report: Dict[str, Any] = {}


def create_app(
    config: ServerConfig,
    backend: Optional[OpticalDriveBackend] = None,
    statvfs_fn: Optional[Callable[[str], Tuple[int, int]]] = None,
) -> FastAPI:
    state = ServerState(config, backend=backend, statvfs_fn=statvfs_fn)
    app = FastAPI(title="OpenBurnBolt Server", version=__version__)
    app.state.openburnbolt = state

    @app.on_event("startup")
    async def _on_startup() -> None:
        state.recovery_report = await state.controller.startup()

    @app.on_event("shutdown")
    async def _on_shutdown() -> None:
        await state.controller.shutdown()
        state.db.close()

    @app.exception_handler(ValidationError)
    async def _handle_validation(_req: Request, exc: ValidationError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"code": "VALIDATION_ERROR", "detail": str(exc)})

    @app.exception_handler(InsufficientStorageError)
    async def _handle_storage(_req: Request, exc: InsufficientStorageError) -> JSONResponse:
        return JSONResponse(status_code=507, content={"code": exc.code, "detail": str(exc)})

    @app.exception_handler(StagingError)
    async def _handle_staging(_req: Request, exc: StagingError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "detail": str(exc)})

    @app.exception_handler(ServiceError)
    async def _handle_service(_req: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "detail": str(exc)})

    @app.exception_handler(BackendError)
    async def _handle_backend(_req: Request, exc: BackendError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"code": exc.code, "detail": str(exc)})

    # --- Auth ---

    def get_current_client(authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Autenticação obrigatória (Bearer token).")
        client = state.db.authenticate_token(authorization[len("Bearer ") :].strip())
        if client is None:
            raise HTTPException(status_code=401, detail="Token inválido ou revogado.")
        return client

    def require_admin(client: Dict[str, Any] = Depends(get_current_client)) -> Dict[str, Any]:
        if client["role"] != Role.ADMIN.value:
            raise HTTPException(status_code=403, detail="Ação restrita a administradores.")
        return client

    # --- Health & Unified Status ---

    @app.get("/api/v1/health", response_model=HealthResponse)
    async def health(_client: Dict[str, Any] = Depends(get_current_client)) -> HealthResponse:
        return HealthResponse(
            status="ok",
            version=__version__,
            tls_version_enforced="TLSv1.3",
            backend_kind=state.backend.backend_kind,
            storage=state.storage.get_status(),
        )

    @app.get("/api/v1/status", response_model=StatusSummaryResponse)
    async def status_summary(client: Dict[str, Any] = Depends(get_current_client)) -> StatusSummaryResponse:
        return await state.controller.get_status_summary(
            client["client_id"],
            caller_name=client["client_name"],
            caller_role=client["role"],
        )

    # --- Drive & Disc ---

    @app.get("/api/v1/drive/status", response_model=DriveStatusResponse)
    async def drive_status(_client: Dict[str, Any] = Depends(get_current_client)) -> DriveStatusResponse:
        return await state.controller.get_drive_status(force_refresh=False)

    @app.post("/api/v1/drive/refresh", response_model=DriveStatusResponse)
    async def drive_refresh(_client: Dict[str, Any] = Depends(get_current_client)) -> DriveStatusResponse:
        return await state.controller.get_drive_status(force_refresh=True)

    @app.post("/api/v1/drive/eject", response_model=DriveStatusResponse)
    async def drive_eject(_client: Dict[str, Any] = Depends(get_current_client)) -> DriveStatusResponse:
        return await state.controller.eject_tray()

    @app.get("/api/v1/disc/tree", response_model=DiscTreeResponse)
    async def disc_tree(_client: Dict[str, Any] = Depends(get_current_client)) -> DiscTreeResponse:
        fs_type, vol_id, entries = await state.backend.list_disc_tree()
        return DiscTreeResponse(filesystem_type=fs_type, volume_id=vol_id, entries=entries)

    # --- Simple Streaming File Transfer (Staging) ---

    @app.post("/api/v1/staging", response_model=StagingResponse, status_code=201)
    async def create_staging(
        req: CreateStagingRequest,
        client: Dict[str, Any] = Depends(get_current_client),
    ) -> StagingResponse:
        return state.staging.create_session(client["client_id"], req)

    @app.put("/api/v1/staging/{staging_id}/file", response_model=StagingResponse)
    async def upload_staging_file(
        staging_id: str,
        request: Request,
        relative_path: str = Query(...),
        file_sha256: str = Header(..., alias="X-File-SHA256"),
        client: Dict[str, Any] = Depends(get_current_client),
    ) -> StagingResponse:
        return await state.staging.receive_file_stream(
            staging_id=staging_id,
            client_id=client["client_id"],
            relative_path=relative_path,
            expected_sha256=file_sha256,
            chunks=request.stream(),
        )

    @app.delete("/api/v1/staging/{staging_id}")
    async def delete_staging(
        staging_id: str,
        client: Dict[str, Any] = Depends(get_current_client),
    ) -> Dict[str, str]:
        state.staging.delete_session(
            staging_id, client["client_id"], is_admin=(client["role"] == Role.ADMIN.value)
        )
        return {"status": "deleted"}

    # --- Operations (Simple 1-at-a-time Lock) ---

    @app.post("/api/v1/operations", response_model=OperationView, status_code=201)
    async def start_operation(
        req: StartOperationRequest,
        client: Dict[str, Any] = Depends(get_current_client),
    ) -> OperationView:
        return await state.controller.start_operation(client["client_id"], req)

    @app.get("/api/v1/operations/{operation_id}", response_model=OperationView)
    async def get_operation(
        operation_id: str,
        client: Dict[str, Any] = Depends(get_current_client),
    ) -> OperationView:
        row = state.db.query_one("SELECT * FROM operations WHERE operation_id = ?", (operation_id,))
        if row is None:
            raise HTTPException(status_code=404, detail="Operação não encontrada.")
        if row["client_id"] != client["client_id"] and row["finished_at"] is not None:
            raise HTTPException(status_code=403, detail="Histórico privado de outro cliente.")
        return serialize_operation(row, client["client_id"])

    @app.post("/api/v1/operations/{operation_id}/cancel", response_model=OperationView)
    async def cancel_operation(
        operation_id: str,
        req: Optional[CancelOperationRequest] = None,
        client: Dict[str, Any] = Depends(get_current_client),
    ) -> OperationView:
        return await state.controller.cancel_operation(
            operation_id=operation_id,
            caller_client_id=client["client_id"],
            is_admin=(client["role"] == Role.ADMIN.value),
            force_active=(req.force_active if req else False),
        )

    @app.get("/api/v1/operations/{operation_id}/artifact")
    async def download_artifact(
        operation_id: str,
        client: Dict[str, Any] = Depends(get_current_client),
    ) -> FileResponse:
        row = state.db.query_one("SELECT * FROM operations WHERE operation_id = ?", (operation_id,))
        if row is None:
            raise HTTPException(status_code=404, detail="Operação não encontrada.")
        if row["client_id"] != client["client_id"]:
            raise HTTPException(status_code=403, detail="Apenas o solicitante pode baixar o artefato.")
        apath = row["artifact_path"]
        if not apath or not Path(apath).exists():
            raise HTTPException(status_code=404, detail="Arquivo extraído indisponível.")
        p = Path(apath)
        return FileResponse(path=str(p), filename=p.name, media_type="application/octet-stream")

    @app.delete("/api/v1/operations/{operation_id}/artifact")
    async def cleanup_artifact(
        operation_id: str,
        client: Dict[str, Any] = Depends(get_current_client),
    ) -> Dict[str, str]:
        row = state.db.query_one("SELECT * FROM operations WHERE operation_id = ?", (operation_id,))
        if row is None:
            raise HTTPException(status_code=404, detail="Operação não encontrada.")
        if row["client_id"] != client["client_id"] and client["role"] != Role.ADMIN.value:
            raise HTTPException(status_code=403, detail="Acesso negado.")
        state.storage.cleanup_directory(state.config.artifacts_dir / operation_id)
        with state.db.transaction() as cur:
            cur.execute("UPDATE operations SET artifact_path = NULL WHERE operation_id = ?", (operation_id,))
        return {"status": "cleaned"}

    # --- Admin Token Management ---

    @app.post("/api/v1/admin/tokens", response_model=CreateTokenResponse, status_code=201)
    async def admin_create_token(
        req: CreateTokenRequest,
        _admin: Dict[str, Any] = Depends(require_admin),
    ) -> CreateTokenResponse:
        return CreateTokenResponse(**state.db.create_token(req.client_name, req.role))

    @app.get("/api/v1/admin/tokens", response_model=List[TokenSummary])
    async def admin_list_tokens(
        _admin: Dict[str, Any] = Depends(require_admin),
    ) -> List[TokenSummary]:
        return [TokenSummary(**row) for row in state.db.list_tokens()]

    @app.delete("/api/v1/admin/tokens/{client_id}")
    async def admin_revoke_token(
        client_id: str,
        admin: Dict[str, Any] = Depends(require_admin),
    ) -> Dict[str, str]:
        # Guard against accidentally revoking the last active admin token (prevents SSH-only lockout)
        if client_id == admin["client_id"]:
            active_admins = state.db.query_one(
                "SELECT COUNT(*) AS c FROM clients WHERE role = 'admin' AND revoked_at IS NULL"
            )
            if active_admins is not None and int(active_admins["c"]) <= 1:
                raise ServiceError(
                    409,
                    "LAST_ADMIN_PROTECTED",
                    "Não é possível revogar o único token administrador ativo. Crie outro administrador primeiro.",
                )
        if not state.db.revoke_token(client_id):
            raise HTTPException(status_code=404, detail="Token não encontrado ou já revogado.")
        return {"status": "revoked"}

    # --- Simulated drive control endpoint (ONLY active in simulated mode) ---

    @app.post("/api/v1/sim/media", response_model=DriveStatusResponse)
    async def sim_control_media(
        req: SimulateMediaRequest,
        _client: Dict[str, Any] = Depends(get_current_client),
    ) -> DriveStatusResponse:
        if not isinstance(state.backend, SimulatedDriveBackend):
            raise HTTPException(status_code=404, detail="Disponível apenas no modo gravador simulado.")
        if state.controller._active_op_id is not None:
            raise ServiceError(409, "DRIVE_BUSY", "Aguarde a operação atual terminar antes de trocar a mídia.")
        if req.action == "eject":
            await state.backend.simulate_empty_tray(tray_open=True)
            await state.backend.check_media_changed()
            state.db.bump_tray_epoch()
        elif req.action == "fault":
            state.backend.inject_fault = req.inject_fault
        elif req.action in ("insert", "swap"):
            await state.backend.simulate_insert(
                profile=req.media_profile or MediaProfile.DVD_RW_SEQ,
                status=req.media_status or MediaStatus.BLANK,
                filesystem_type=req.filesystem_type or "none",
                volume_id=req.volume_id,
                has_data=bool(req.has_data),
                capacity_bytes=req.capacity_bytes,
                used_bytes=req.used_bytes or 0,
                sample_files=req.sample_files,
            )
            await state.backend.check_media_changed()
            state.db.bump_tray_epoch()
        state.controller._cached_snap = await state.backend.inspect_media()
        return await state.controller.get_drive_status(force_refresh=False)

    return app
