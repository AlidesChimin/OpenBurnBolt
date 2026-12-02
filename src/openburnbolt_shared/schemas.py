# SPDX-License-Identifier: GPL-3.0-or-later
"""Lean Pydantic v1 schemas for OpenBurnBolt v1.0 (Ubuntu 24.04 APT parity)."""

from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, root_validator


class Role(str, Enum):
    ADMIN = "admin"
    OPERATOR = "operator"


class MediaProfile(str, Enum):
    NONE = "none"
    CD_ROM = "CD-ROM"
    CD_R = "CD-R"
    CD_RW = "CD-RW"
    DVD_ROM = "DVD-ROM"
    DVD_R = "DVD-R"
    DVD_RW_SEQ = "DVD-RW-sequential"
    DVD_RW_RO = "DVD-RW-restricted-overwrite"
    DVD_PLUS_R = "DVD+R"
    DVD_PLUS_RW = "DVD+RW"
    DVD_R_DL = "DVD-R-DL"
    DVD_PLUS_R_DL = "DVD+R-DL"
    UNKNOWN = "unknown"


class MediaStatus(str, Enum):
    EMPTY_TRAY = "empty_tray"
    BLANK = "blank"
    APPENDABLE = "appendable"
    CLOSED = "closed"
    UNREADABLE = "unreadable"
    UNKNOWN = "unknown"


class DriveState(str, Enum):
    IDLE = "idle"
    BUSY = "busy"
    NEEDS_REINSPECTION = "needs_reinspection"


class OperationType(str, Enum):
    BURN_FILES = "burn_files"
    BURN_ISO = "burn_iso"
    ERASE_RW = "erase_rw"
    FORMAT_RW = "format_rw"
    EXTRACT_FILES = "extract_files"
    CREATE_ISO = "create_iso"
    VERIFY_DISC = "verify_disc"


class EraseMode(str, Enum):
    FAST = "fast"
    FULL = "full"
    RESTRICTED_OVERWRITE = "restricted_overwrite"
    DEFORMAT = "deformat"


class OperationStatus(str, Enum):
    PREPARING = "preparing"
    ERASING = "erasing"
    FORMATTING = "formatting"
    BURNING = "burning"
    FINALIZING = "finalizing"
    VERIFYING = "verifying"
    EXTRACTING = "extracting"
    COMPLETED = "completed"
    VERIFIED = "verified"
    INDETERMINATE = "indeterminate"
    FAILED = "failed"
    CANCELLED = "cancelled"


class StorageLevel(str, Enum):
    OK = "ok"
    WARNING = "warning"
    CRITICAL = "critical"


class StorageStatusResponse(BaseModel):
    level: StorageLevel
    fs_total_bytes: int
    fs_free_bytes: int
    staging_used_bytes: int
    staging_quota_bytes: int
    min_free_reserve_bytes: int = 0

    @root_validator(pre=True)
    def _normalize_legacy_storage_keys(cls, values: Dict[str, Any]) -> Dict[str, Any]:
        if isinstance(values, dict):
            if "staging_used_bytes" not in values:
                for k, v in values.items():
                    if k.endswith("_used_bytes"):
                        values["staging_used_bytes"] = v
                        break
            if "staging_quota_bytes" not in values:
                for k, v in values.items():
                    if k.endswith("_quota_bytes"):
                        values["staging_quota_bytes"] = v
                        break
        return values


class DriveStatusResponse(BaseModel):
    backend_kind: str
    drive_model: str
    drive_revision: str
    device_id: str
    state: DriveState
    tray_open: bool
    tray_locked: bool
    tray_change_epoch: int
    media_state_token: str
    media_present: bool
    media_profile: MediaProfile
    media_status: MediaStatus
    filesystem_type: str = "none"
    volume_id: Optional[str] = None
    capacity_bytes: int = 0
    used_bytes: int = 0
    free_bytes: int = 0
    is_rewritable: bool = False
    has_data: bool = False
    supported_erase_modes: List[EraseMode] = Field(default_factory=list)
    active_operation_id: Optional[str] = None
    needs_reinspection_reason: Optional[str] = None


class OperationView(BaseModel):
    """Privacy-safe operation status (details redacted for non-owner clients — REV-05)."""

    operation_id: str
    operation_type: OperationType
    status: OperationStatus
    progress_pct: float = 0.0
    phase_message: str = ""
    is_mine: bool
    owner_label: str
    started_at: str
    updated_at: str
    finished_at: Optional[str] = None
    # Owner-only fields:
    volume_label: Optional[str] = None
    file_count: Optional[int] = None
    total_bytes: Optional[int] = None
    verify_after_burn: Optional[bool] = None
    verified_sha256: Optional[bool] = None
    error_code: Optional[str] = None
    error_detail: Optional[str] = None
    artifact_ready: bool = False


class StatusSummaryResponse(BaseModel):
    """Unified polling endpoint: drive + storage + current/recent operation + caller identity."""

    drive: DriveStatusResponse
    storage: StorageStatusResponse
    active_operation: Optional[OperationView] = None
    last_operation: Optional[OperationView] = None
    client_id: Optional[str] = None
    client_name: Optional[str] = None
    client_role: Optional[Role] = None


class HealthResponse(BaseModel):
    status: str
    version: str
    tls_version_enforced: str
    backend_kind: str
    storage: StorageStatusResponse


class CreateStagingRequest(BaseModel):
    kind: str = Field(..., regex="^(files|iso)$")
    volume_label: str = Field(default="OPENBURNBOLT", max_length=32)
    total_bytes: int = Field(..., ge=0)
    file_count: int = Field(..., ge=1)


class StagingResponse(BaseModel):
    staging_id: str
    kind: str
    volume_label: str
    total_bytes: int
    received_bytes: int
    received_files: int
    expected_files: int


class StartOperationRequest(BaseModel):
    operation_type: OperationType
    staging_id: Optional[str] = None
    volume_label: Optional[str] = Field(default=None, max_length=32)
    verify_after_burn: bool = True
    erase_mode: Optional[EraseMode] = None
    extract_paths: Optional[List[str]] = None
    expected_tray_change_epoch: Optional[int] = None
    expected_media_state_token: Optional[str] = None
    confirm_data_loss: bool = False


class CancelOperationRequest(BaseModel):
    force_active: bool = False


class DiscTreeEntry(BaseModel):
    path: str
    name: str
    is_dir: bool
    size_bytes: int = 0


class DiscTreeResponse(BaseModel):
    filesystem_type: str
    volume_id: Optional[str] = None
    entries: List[DiscTreeEntry]


class CreateTokenRequest(BaseModel):
    client_name: str = Field(..., min_length=2, max_length=64)
    role: Role = Role.OPERATOR


class CreateTokenResponse(BaseModel):
    client_id: str
    client_name: str
    role: Role
    token: str
    created_at: str


class TokenSummary(BaseModel):
    client_id: str
    client_name: str
    role: Role
    created_at: str
    last_seen_at: Optional[str] = None
    revoked_at: Optional[str] = None


class SimulateMediaRequest(BaseModel):
    """Available only when running with SimulatedDriveBackend (local dev/demo)."""

    action: str = Field(..., regex="^(insert|eject|swap|fault)$")
    media_profile: Optional[MediaProfile] = None
    media_status: Optional[MediaStatus] = None
    filesystem_type: Optional[str] = None
    volume_id: Optional[str] = None
    has_data: Optional[bool] = None
    capacity_bytes: Optional[int] = None
    used_bytes: Optional[int] = None
    inject_fault: Optional[str] = None
    sample_files: Optional[Dict[str, str]] = None
