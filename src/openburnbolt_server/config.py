# SPDX-License-Identifier: GPL-3.0-or-later
"""Configuration loader for OpenBurnBolt Server (TOML + env overrides; no hardcoded LAN IPs)."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

GiB = 1024 * 1024 * 1024
MiB = 1024 * 1024


@dataclass
class ServerConfig:
    bind_host: str = "127.0.0.1"
    port: int = 8743
    data_dir: Path = field(default_factory=lambda: Path("/var/lib/openburnbolt"))
    tls_cert_path: Optional[Path] = None
    tls_key_path: Optional[Path] = None
    tls_hostname: str = "openburnbolt.local"
    backend_kind: str = "simulated"  # "simulated" | "xorriso"
    optical_device: str = "/dev/sr0"
    quota_bytes: int = 16 * GiB
    min_free_reserve_bytes: int = 15 * GiB
    warning_margin_bytes: int = 2 * GiB
    lease_ttl_seconds: int = 600
    upload_ttl_seconds: int = 14400
    artifact_ttl_seconds: int = 86400
    max_chunk_bytes: int = 8 * MiB
    storage_poll_interval_seconds: float = 5.0
    sim_step_delay_seconds: float = 0.05

    @property
    def db_path(self) -> Path:
        return self.data_dir / "openburnbolt.db"

    @property
    def staging_dir(self) -> Path:
        return self.data_dir / "staging"

    @property
    def artifacts_dir(self) -> Path:
        return self.data_dir / "artifacts"

    @property
    def resolved_tls_cert(self) -> Path:
        return self.tls_cert_path or (self.data_dir / "tls" / "server.crt")

    @property
    def resolved_tls_key(self) -> Path:
        return self.tls_key_path or (self.data_dir / "tls" / "server.key")

    @property
    def warning_threshold_bytes(self) -> int:
        return self.min_free_reserve_bytes + self.warning_margin_bytes


def load_config(config_path: Optional[Path] = None) -> ServerConfig:
    """Load config from TOML file (if present) and apply environment overrides."""
    cfg = ServerConfig()
    path = config_path
    if path is None:
        env_path = os.environ.get("OPENBURNBOLT_CONFIG")
        if env_path:
            path = Path(env_path)
        elif Path("/etc/openburnbolt/server.toml").exists():
            path = Path("/etc/openburnbolt/server.toml")

    if path and path.exists():
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        srv = raw.get("server", {})
        tls = raw.get("tls", {})
        sto = raw.get("storage", {})
        drv = raw.get("drive", {})

        if "bind_host" in srv:
            cfg.bind_host = str(srv["bind_host"])
        if "port" in srv:
            cfg.port = int(srv["port"])
        if "data_dir" in srv:
            cfg.data_dir = Path(str(srv["data_dir"]))
        if "lease_ttl_seconds" in srv:
            cfg.lease_ttl_seconds = int(srv["lease_ttl_seconds"])
        if "upload_ttl_seconds" in srv:
            cfg.upload_ttl_seconds = int(srv["upload_ttl_seconds"])
        if "artifact_ttl_seconds" in srv:
            cfg.artifact_ttl_seconds = int(srv["artifact_ttl_seconds"])

        if "cert_path" in tls:
            cfg.tls_cert_path = Path(str(tls["cert_path"]))
        if "key_path" in tls:
            cfg.tls_key_path = Path(str(tls["key_path"]))
        if "hostname" in tls:
            cfg.tls_hostname = str(tls["hostname"])

        if "quota_bytes" in sto:
            cfg.quota_bytes = int(sto["quota_bytes"])
        if "min_free_reserve_bytes" in sto:
            cfg.min_free_reserve_bytes = int(sto["min_free_reserve_bytes"])
        else:
            # Backward-compatible fallback for legacy *_reserve_bytes keys in existing configs
            for k, v in sto.items():
                if k.endswith("_reserve_bytes"):
                    cfg.min_free_reserve_bytes = int(v)
                    break
        if "warning_margin_bytes" in sto:
            cfg.warning_margin_bytes = int(sto["warning_margin_bytes"])
        if "storage_poll_interval_seconds" in sto:
            cfg.storage_poll_interval_seconds = float(sto["storage_poll_interval_seconds"])

        if "backend" in drv:
            cfg.backend_kind = str(drv["backend"])
        if "device" in drv:
            cfg.optical_device = str(drv["device"])
        if "sim_step_delay_seconds" in drv:
            cfg.sim_step_delay_seconds = float(drv["sim_step_delay_seconds"])

    # Environment variable overrides (useful for local dev/testing)
    if os.environ.get("OPENBURNBOLT_BIND_HOST"):
        cfg.bind_host = os.environ["OPENBURNBOLT_BIND_HOST"]
    if os.environ.get("OPENBURNBOLT_PORT"):
        cfg.port = int(os.environ["OPENBURNBOLT_PORT"])
    if os.environ.get("OPENBURNBOLT_DATA_DIR"):
        cfg.data_dir = Path(os.environ["OPENBURNBOLT_DATA_DIR"])
    if os.environ.get("OPENBURNBOLT_BACKEND"):
        cfg.backend_kind = os.environ["OPENBURNBOLT_BACKEND"]
    if os.environ.get("OPENBURNBOLT_DEVICE"):
        cfg.optical_device = os.environ["OPENBURNBOLT_DEVICE"]
    if os.environ.get("OPENBURNBOLT_TLS_CERT"):
        cfg.tls_cert_path = Path(os.environ["OPENBURNBOLT_TLS_CERT"])
    if os.environ.get("OPENBURNBOLT_TLS_KEY"):
        cfg.tls_key_path = Path(os.environ["OPENBURNBOLT_TLS_KEY"])
    if os.environ.get("OPENBURNBOLT_QUOTA_BYTES"):
        cfg.quota_bytes = int(os.environ["OPENBURNBOLT_QUOTA_BYTES"])
    if os.environ.get("OPENBURNBOLT_RESERVE_BYTES"):
        cfg.min_free_reserve_bytes = int(os.environ["OPENBURNBOLT_RESERVE_BYTES"])
    if os.environ.get("OPENBURNBOLT_SIM_STEP_DELAY"):
        cfg.sim_step_delay_seconds = float(os.environ["OPENBURNBOLT_SIM_STEP_DELAY"])

    return cfg
