# SPDX-License-Identifier: GPL-3.0-or-later
"""L2 concurrency tests (3 Ubuntu clients) and full MVP optical media lifecycle tests."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import httpx
import pytest

from openburnbolt_server.app import create_app
from openburnbolt_server.backends.xorriso import XorrisoBackend
from openburnbolt_server.config import ServerConfig
from openburnbolt_shared.schemas import MediaProfile, MediaStatus, OperationStatus, Role
from openburnbolt_shared.validation import sha256_bytes, sha256_file


async def _wait_op(client: httpx.AsyncClient, headers: dict, op_id: str) -> dict:
    for _ in range(100):
        r = await client.get(f"/api/v1/operations/{op_id}", headers=headers)
        assert r.status_code == 200
        body = r.json()
        if body["finished_at"] is not None:
            return body
        await asyncio.sleep(0.05)
    raise AssertionError(f"Timeout aguardando operação {op_id}")


@pytest.mark.asyncio
async def test_three_clients_simple_lock_concurrency(tmp_path: Path) -> None:
    """T-CON-01: 3 Ubuntu clients competing for 1 drive -> simple mutex blocks 2nd/3rd cleanly."""
    cfg = ServerConfig(data_dir=tmp_path / "data", sim_step_delay_seconds=0.12)
    app = create_app(cfg)
    state = app.state.openburnbolt
    await state.controller.startup()
    try:
        c1 = state.db.create_token("desktop", Role.ADMIN)["token"]
        c2 = state.db.create_token("notebook-1", Role.OPERATOR)["token"]
        c3 = state.db.create_token("notebook-2", Role.OPERATOR)["token"]
        h1, h2, h3 = (
            {"Authorization": f"Bearer {c1}"},
            {"Authorization": f"Bearer {c2}"},
            {"Authorization": f"Bearer {c3}"},
        )

        async with httpx.AsyncClient(app=app, base_url="http://test") as client:
            drv = (await client.get("/api/v1/drive/status", headers=h1)).json()

            # Client 1 starts erasing RW -> acquires simple mutex lock
            r1 = await client.post(
                "/api/v1/operations",
                headers=h1,
                json={
                    "operation_type": "erase_rw",
                    "erase_mode": "fast",
                    "expected_tray_change_epoch": drv["tray_change_epoch"],
                    "expected_media_state_token": drv["media_state_token"],
                    "confirm_data_loss": True,
                },
            )
            assert r1.status_code == 201
            op1_id = r1.json()["operation_id"]

            # Clients 2 and 3 simultaneously try to operate or eject -> 409 DRIVE_BUSY
            r2 = await client.post(
                "/api/v1/operations",
                headers=h2,
                json={"operation_type": "erase_rw", "erase_mode": "fast", "confirm_data_loss": True},
            )
            r3 = await client.post("/api/v1/drive/eject", headers=h3)
            assert r2.status_code == 409 and r2.json()["code"] == "DRIVE_BUSY"
            assert r3.status_code == 409 and r3.json()["code"] == "DRIVE_BUSY"

            # Wait for Client 1 to finish -> lock released -> Client 2 can now operate
            fin1 = await _wait_op(client, h1, op1_id)
            assert fin1["status"] == OperationStatus.COMPLETED.value

            drv2 = (await client.get("/api/v1/drive/status", headers=h2)).json()
            assert drv2["state"] == "idle"
            r2_ok = await client.post("/api/v1/drive/eject", headers=h2)
            assert r2_ok.status_code == 200
            assert r2_ok.json()["tray_open"] is True
    finally:
        await state.controller.shutdown()
        state.db.close()


@pytest.mark.asyncio
async def test_full_mvp_lifecycle_and_media_safety_rules(tmp_path: Path) -> None:
    """T-MED-01..06 & T-CON-02: burn, SHA-256 verify, read, extract, create ISO, RW guards, *-R block."""
    cfg = ServerConfig(data_dir=tmp_path / "data", sim_step_delay_seconds=0.01)
    app = create_app(cfg)
    state = app.state.openburnbolt
    await state.controller.startup()
    try:
        tok = state.db.create_token("desktop-admin", Role.ADMIN)["token"]
        h = {"Authorization": f"Bearer {tok}"}

        async with httpx.AsyncClient(app=app, base_url="http://test") as client:
            # 1. Insert DVD-R (write-once) -> erase MUST be forbidden (T-MED-01)
            await client.post(
                "/api/v1/sim/media",
                headers=h,
                json={"action": "insert", "media_profile": MediaProfile.DVD_R.value, "media_status": MediaStatus.BLANK.value},
            )
            drv = (await client.get("/api/v1/drive/status", headers=h)).json()
            assert drv["is_rewritable"] is False
            assert drv["supported_erase_modes"] == []
            r_no_erase = await client.post(
                "/api/v1/operations",
                headers=h,
                json={"operation_type": "erase_rw", "erase_mode": "fast", "confirm_data_loss": True},
            )
            assert r_no_erase.status_code == 400
            assert r_no_erase.json()["code"] == "MEDIA_NOT_REWRITABLE"

            # 2. Burn files onto DVD-R WITH SHA-256 verification -> status == VERIFIED
            f1 = b"Ola OpenBurnBolt - preservacao UTF-8!\n"
            f2 = b"\x00\x01\x02\x03" * 256
            stg = (
                await client.post(
                    "/api/v1/staging",
                    headers=h,
                    json={"kind": "files", "volume_label": "DADOS_MVP", "total_bytes": len(f1) + len(f2), "file_count": 2},
                )
            ).json()
            await client.put(
                f"/api/v1/staging/{stg['staging_id']}/file",
                params={"relative_path": "leia-me.txt"},
                headers={**h, "X-File-SHA256": sha256_bytes(f1)},
                content=f1,
            )
            await client.put(
                f"/api/v1/staging/{stg['staging_id']}/file",
                params={"relative_path": "sub/binario.dat"},
                headers={**h, "X-File-SHA256": sha256_bytes(f2)},
                content=f2,
            )

            r_burn = await client.post(
                "/api/v1/operations",
                headers=h,
                json={
                    "operation_type": "burn_files",
                    "staging_id": stg["staging_id"],
                    "volume_label": "DADOS_MVP",
                    "verify_after_burn": True,
                    "expected_tray_change_epoch": drv["tray_change_epoch"],
                    "expected_media_state_token": drv["media_state_token"],
                },
            )
            assert r_burn.status_code == 201
            fin = await _wait_op(client, h, r_burn.json()["operation_id"])
            assert fin["status"] == OperationStatus.VERIFIED.value
            assert fin["verified_sha256"] is True
            # Staging temp directory must have been cleaned automatically!
            assert not (cfg.staging_dir / stg["staging_id"]).exists()

            # 3. Read disc tree, extract single file, and create ISO from burned disc
            tree = (await client.get("/api/v1/disc/tree", headers=h)).json()
            names = {e["path"] for e in tree["entries"] if not e["is_dir"]}
            assert names == {"leia-me.txt", "sub/binario.dat"}

            r_ext = await client.post(
                "/api/v1/operations",
                headers=h,
                json={"operation_type": "extract_files", "extract_paths": ["leia-me.txt"]},
            )
            fin_ext = await _wait_op(client, h, r_ext.json()["operation_id"])
            assert fin_ext["artifact_ready"] is True
            r_dl = await client.get(f"/api/v1/operations/{fin_ext['operation_id']}/artifact", headers=h)
            assert r_dl.status_code == 200 and r_dl.content == f1

            r_iso = await client.post(
                "/api/v1/operations", headers=h, json={"operation_type": "create_iso"}
            )
            fin_iso = await _wait_op(client, h, r_iso.json()["operation_id"])
            assert fin_iso["artifact_ready"] is True
            iso_dl = await client.get(f"/api/v1/operations/{fin_iso['operation_id']}/artifact", headers=h)
            assert iso_dl.status_code == 200 and len(iso_dl.content) > 32768
            iso_bytes = iso_dl.content

            # 4. Insert DVD-RW with data -> MUST block erase without confirm_data_loss (T-MED-02)
            await client.post(
                "/api/v1/sim/media",
                headers=h,
                json={
                    "action": "insert",
                    "media_profile": MediaProfile.DVD_RW_SEQ.value,
                    "media_status": MediaStatus.CLOSED.value,
                    "volume_id": "ANTIGO",
                    "has_data": True,
                },
            )
            drv_rw = (await client.get("/api/v1/drive/status", headers=h)).json()
            r_unconf = await client.post(
                "/api/v1/operations",
                headers=h,
                json={
                    "operation_type": "erase_rw",
                    "erase_mode": "fast",
                    "expected_tray_change_epoch": drv_rw["tray_change_epoch"],
                    "expected_media_state_token": drv_rw["media_state_token"],
                    "confirm_data_loss": False,
                },
            )
            assert r_unconf.status_code == 409
            assert r_unconf.json()["code"] == "CONFIRM_DATA_LOSS_REQUIRED"

            # 5. Swap disc behind client's back -> stale tray_change_epoch rejected (T-CON-02 / REV-02)
            await client.post(
                "/api/v1/sim/media",
                headers=h,
                json={
                    "action": "swap",
                    "media_profile": MediaProfile.DVD_RW_SEQ.value,
                    "media_status": MediaStatus.BLANK.value,
                },
            )
            r_stale = await client.post(
                "/api/v1/operations",
                headers=h,
                json={
                    "operation_type": "erase_rw",
                    "erase_mode": "fast",
                    "expected_tray_change_epoch": drv_rw["tray_change_epoch"],
                    "expected_media_state_token": drv_rw["media_state_token"],
                    "confirm_data_loss": True,
                },
            )
            assert r_stale.status_code == 409
            assert r_stale.json()["code"] == "MEDIA_STATE_CHANGED"

            # 6. Burn existing ISO WITHOUT verify -> status == COMPLETED (distinct from VERIFIED!)
            drv_fresh = (await client.get("/api/v1/drive/status", headers=h)).json()
            stg_iso = (
                await client.post(
                    "/api/v1/staging",
                    headers=h,
                    json={"kind": "iso", "volume_label": "ISO_TEST", "total_bytes": len(iso_bytes), "file_count": 1},
                )
            ).json()
            await client.put(
                f"/api/v1/staging/{stg_iso['staging_id']}/file",
                params={"relative_path": "backup.iso"},
                headers={**h, "X-File-SHA256": sha256_bytes(iso_bytes)},
                content=iso_bytes,
            )
            r_biso = await client.post(
                "/api/v1/operations",
                headers=h,
                json={
                    "operation_type": "burn_iso",
                    "staging_id": stg_iso["staging_id"],
                    "verify_after_burn": False,
                    "expected_tray_change_epoch": drv_fresh["tray_change_epoch"],
                    "expected_media_state_token": drv_fresh["media_state_token"],
                },
            )
            fin_biso = await _wait_op(client, h, r_biso.json()["operation_id"])
            assert fin_biso["status"] == OperationStatus.COMPLETED.value
            assert fin_biso["verified_sha256"] is False

            # 7. Inject verification SHA-256 mismatch -> MUST fail explicitly (T-MED-06)
            await client.post(
                "/api/v1/sim/media",
                headers=h,
                json={"action": "insert", "media_profile": MediaProfile.DVD_PLUS_RW.value, "media_status": MediaStatus.BLANK.value},
            )
            await client.post(
                "/api/v1/sim/media",
                headers=h,
                json={"action": "fault", "inject_fault": "verify_mismatch"},
            )
            drv_f = (await client.get("/api/v1/drive/status", headers=h)).json()
            stg_f = (
                await client.post(
                    "/api/v1/staging",
                    headers=h,
                    json={"kind": "files", "volume_label": "FAIL_VER", "total_bytes": len(f1), "file_count": 1},
                )
            ).json()
            await client.put(
                f"/api/v1/staging/{stg_f['staging_id']}/file",
                params={"relative_path": "a.txt"},
                headers={**h, "X-File-SHA256": sha256_bytes(f1)},
                content=f1,
            )
            r_vf = await client.post(
                "/api/v1/operations",
                headers=h,
                json={
                    "operation_type": "burn_files",
                    "staging_id": stg_f["staging_id"],
                    "verify_after_burn": True,
                    "expected_tray_change_epoch": drv_f["tray_change_epoch"],
                    "expected_media_state_token": drv_f["media_state_token"],
                },
            )
            fin_vf = await _wait_op(client, h, r_vf.json()["operation_id"])
            assert fin_vf["status"] == OperationStatus.FAILED.value
            assert fin_vf["error_code"] == "VERIFY_SHA256_MISMATCH"
    finally:
        await state.controller.shutdown()
        state.db.close()
