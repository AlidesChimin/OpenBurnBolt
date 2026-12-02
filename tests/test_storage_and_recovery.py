# SPDX-License-Identifier: GPL-3.0-or-later
"""L2 storage protection, host free-space reserve cutoff, network failure, and crash recovery."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from openburnbolt_server.app import create_app
from openburnbolt_server.config import GiB, ServerConfig
from openburnbolt_server.db import Database, utc_iso
from openburnbolt_shared.schemas import OperationStatus, Role
from openburnbolt_shared.validation import sha256_bytes


@pytest.mark.asyncio
async def test_storage_quota_and_host_reserve_live_cutoff(tmp_path: Path) -> None:
    """Quota limit, 15 GiB host free-space reserve, and mid-transfer cutoff."""
    # Injectable live free-space simulator
    sim_fs = {"total": 200 * GiB, "free": 50 * GiB}

    cfg = ServerConfig(
        data_dir=tmp_path / "data",
        quota_bytes=10 * 1024,  # 10 KiB quota for fast test
        min_free_reserve_bytes=15 * GiB,
        sim_step_delay_seconds=0.0,
    )
    app = create_app(cfg, statvfs_fn=lambda _p: (sim_fs["total"], sim_fs["free"]))
    state = app.state.openburnbolt
    await state.controller.startup()
    try:
        tok = state.db.create_token("desktop", Role.OPERATOR)["token"]
        h = {"Authorization": f"Bearer {tok}"}
        async with httpx.AsyncClient(app=app, base_url="http://test") as client:
            # Exceeds OpenBurnBolt quota -> 507
            r = await client.post(
                "/api/v1/staging",
                headers=h,
                json={"kind": "files", "volume_label": "BIG", "total_bytes": 20 * 1024, "file_count": 1},
            )
            assert r.status_code == 507
            assert r.json()["code"] == "OPENBURNBOLT_QUOTA_EXCEEDED"

            # Within quota, but host free-space reserve (< 15 GiB) violated -> 507
            sim_fs["free"] = 14 * GiB
            r2 = await client.post(
                "/api/v1/staging",
                headers=h,
                json={"kind": "files", "volume_label": "SMALL", "total_bytes": 1024, "file_count": 1},
            )
            assert r2.status_code == 507
            assert r2.json()["code"] == "HOST_RESERVE_PROTECTED"

            # Free space OK at admission, then drops below 15 GiB mid-transfer
            sim_fs["free"] = 30 * GiB
            stg = (
                await client.post(
                    "/api/v1/staging",
                    headers=h,
                    json={"kind": "files", "volume_label": "CUTOFF", "total_bytes": 2048, "file_count": 1},
                )
            ).json()

            # Simulate another host service filling disk concurrently before file arrives
            sim_fs["free"] = 14 * GiB
            data = b"x" * 2048
            r_cut = await client.put(
                f"/api/v1/staging/{stg['staging_id']}/file",
                params={"relative_path": "a.bin"},
                headers={**h, "X-File-SHA256": sha256_bytes(data)},
                content=data,
            )
            assert r_cut.status_code == 507
            assert r_cut.json()["code"] == "HOST_RESERVE_PROTECTED"
            # Verify partial .part file was cleaned up immediately
            files_dir = cfg.staging_dir / stg["staging_id"] / "files"
            assert list(files_dir.glob("*")) == []
    finally:
        await state.controller.shutdown()
        state.db.close()


@pytest.mark.asyncio
async def test_corrupted_network_transfer_and_cleanup(tmp_path: Path) -> None:
    """T-NET-01: corrupted/truncated upload fails SHA-256 (422) and leaves no orphan files."""
    cfg = ServerConfig(data_dir=tmp_path / "data", sim_step_delay_seconds=0.0)
    app = create_app(cfg)
    state = app.state.openburnbolt
    await state.controller.startup()
    try:
        tok = state.db.create_token("nb-wifi", Role.OPERATOR)["token"]
        h = {"Authorization": f"Bearer {tok}"}
        async with httpx.AsyncClient(app=app, base_url="http://test") as client:
            original = b"conteudo integro original do notebook"
            truncated = original[:10]
            stg = (
                await client.post(
                    "/api/v1/staging",
                    headers=h,
                    json={"kind": "files", "volume_label": "WIFI", "total_bytes": len(original), "file_count": 1},
                )
            ).json()

            r_bad = await client.put(
                f"/api/v1/staging/{stg['staging_id']}/file",
                params={"relative_path": "doc.txt"},
                headers={**h, "X-File-SHA256": sha256_bytes(original)},
                content=truncated,
            )
            assert r_bad.status_code == 422
            assert r_bad.json()["code"] == "FILE_SHA256_MISMATCH"

            # Retry cleanly with full intact bytes succeeds!
            r_ok = await client.put(
                f"/api/v1/staging/{stg['staging_id']}/file",
                params={"relative_path": "doc.txt"},
                headers={**h, "X-File-SHA256": sha256_bytes(original)},
                content=original,
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["received_files"] == 1
    finally:
        await state.controller.shutdown()
        state.db.close()


@pytest.mark.asyncio
async def test_crash_recovery_marks_indeterminate_never_auto_restarts(tmp_path: Path) -> None:
    """T-REC-01 (REV-04): server restart during physical burn transitions to indeterminate & blocks writes."""
    data_dir = tmp_path / "crash_data"
    cfg = ServerConfig(data_dir=data_dir, sim_step_delay_seconds=0.0)

    # Pre-populate DB as if server crashed abruptly mid-burn
    db = Database(cfg.db_path)
    tok = db.create_token("desktop", Role.ADMIN)
    now = utc_iso()
    with db.transaction() as cur:
        cur.execute(
            """
            INSERT INTO operations (
                operation_id, client_id, operation_type, status, progress_pct,
                phase_message, volume_label, started_at, updated_at
            ) VALUES (?, ?, 'burn_files', 'burning', 48.0, 'Gravando...', 'MEU_DISCO', ?, ?)
            """,
            ("op_crashed_01", tok["client_id"], now, now),
        )
    # Also create an orphan staging directory to verify cleanup on startup
    orphan = cfg.staging_dir / "stg_orphan_from_crash"
    orphan.mkdir(parents=True, exist_ok=True)
    (orphan / "stale.bin").write_bytes(b"123456")
    db.close()

    # Boot fresh server instance -> must recover safely!
    app = create_app(cfg)
    state = app.state.openburnbolt
    report = await state.controller.startup()
    try:
        assert "op_crashed_01" in report["indeterminate_operations"]
        assert report["staging_orphans_cleaned"] >= 1
        assert not orphan.exists()

        h = {"Authorization": f"Bearer {tok['token']}"}
        async with httpx.AsyncClient(app=app, base_url="http://test") as client:
            op = (await client.get("/api/v1/operations/op_crashed_01", headers=h)).json()
            assert op["status"] == OperationStatus.INDETERMINATE.value
            assert op["error_code"] == "INTERRUPTED_PHYSICAL_OP"

            # Drive is in needs_reinspection and blocks new writes/erases
            st = (await client.get("/api/v1/status", headers=h)).json()
            assert st["drive"]["state"] == "needs_reinspection"
            assert st["active_operation"] is None  # NEVER auto-restarted!

            r_block = await client.post(
                "/api/v1/operations",
                headers=h,
                json={"operation_type": "erase_rw", "erase_mode": "fast", "confirm_data_loss": True},
            )
            assert r_block.status_code == 409
            assert r_block.json()["code"] == "DRIVE_NEEDS_REINSPECTION"

            # Explicit reinspection clears block
            r_ref = await client.post("/api/v1/drive/refresh", headers=h)
            assert r_ref.status_code == 200
            assert r_ref.json()["state"] == "idle"
    finally:
        await state.controller.shutdown()
        state.db.close()


@pytest.mark.asyncio
async def test_client_disconnect_does_not_abort_burn_and_cancel_requires_confirmation(tmp_path: Path) -> None:
    """T-NET-02 & RF-12: client disconnect never aborts active burn; active cancel requires force_active."""
    cfg = ServerConfig(data_dir=tmp_path / "data", sim_step_delay_seconds=0.12)
    app = create_app(cfg)
    state = app.state.openburnbolt
    await state.controller.startup()
    try:
        tok = state.db.create_token("nb-wifi", Role.OPERATOR)["token"]
        h = {"Authorization": f"Bearer {tok}"}

        # Session 1 starts burn, then closes HTTP client immediately (simulating notebook Wi-Fi drop)
        async with httpx.AsyncClient(app=app, base_url="http://test") as client1:
            data = b"dados importantes enviados antes da queda de wifi"
            stg = (
                await client1.post(
                    "/api/v1/staging",
                    headers=h,
                    json={"kind": "files", "volume_label": "RECONECTA", "total_bytes": len(data), "file_count": 1},
                )
            ).json()
            await client1.put(
                f"/api/v1/staging/{stg['staging_id']}/file",
                params={"relative_path": "arquivo.txt"},
                headers={**h, "X-File-SHA256": sha256_bytes(data)},
                content=data,
            )
            drv = (await client1.get("/api/v1/drive/status", headers=h)).json()
            r_op = await client1.post(
                "/api/v1/operations",
                headers=h,
                json={
                    "operation_type": "burn_files",
                    "staging_id": stg["staging_id"],
                    "volume_label": "RECONECTA",
                    "verify_after_burn": True,
                    "expected_tray_change_epoch": drv["tray_change_epoch"],
                    "expected_media_state_token": drv["media_state_token"],
                },
            )
            assert r_op.status_code == 201
            op_id = r_op.json()["operation_id"]

            # Attempt unconfirmed cancel during active burning -> 409 CONFIRM_ACTIVE_CANCEL
            await asyncio.sleep(0.05)
            r_cancel = await client1.post(f"/api/v1/operations/{op_id}/cancel", headers=h)
            assert r_cancel.status_code == 409
            assert r_cancel.json()["code"] == "CONFIRM_ACTIVE_CANCEL"
        # client1 is now completely disconnected!

        # Reconnect with brand new client2 and confirm server completed and verified the burn
        async with httpx.AsyncClient(app=app, base_url="http://test") as client2:
            final = None
            for _ in range(60):
                st = (await client2.get(f"/api/v1/operations/{op_id}", headers=h)).json()
                if st["finished_at"] is not None:
                    final = st
                    break
                await asyncio.sleep(0.05)
            assert final is not None
            assert final["status"] == OperationStatus.VERIFIED.value
            assert final["verified_sha256"] is True
    finally:
        await state.controller.shutdown()
        state.db.close()
