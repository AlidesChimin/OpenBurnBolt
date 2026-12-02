# SPDX-License-Identifier: GPL-3.0-or-later
"""L1/L2 security tests: auth/RBAC, path/label validation, strict TLS 1.3, pre-credential pin, privacy."""

from __future__ import annotations

import asyncio
import socket
import ssl
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from openburnbolt_server.app import create_app
from openburnbolt_server.config import ServerConfig
from openburnbolt_server.tls import StrictTLS13Config, cert_fingerprint_from_file, ensure_self_signed_cert
from openburnbolt_shared.schemas import Role
from openburnbolt_shared.tls_pinning import (
    PinnedSyncHTTPTransport,
    TLSPinMismatchError,
    probe_server_fingerprint,
)
from openburnbolt_shared.validation import (
    ValidationError,
    sha256_bytes,
    validate_relative_path,
    validate_volume_label,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_validation_blocks_path_traversal_and_shell_labels() -> None:
    """T-SEC-03 & T-SEC-04: reject traversal, absolute paths, NUL bytes, and shell metacharacters."""
    for bad in ("../etc/passwd", "/etc/shadow", "a/../../b", "foo\x00bar", "a\\b.txt", "C:foo.txt", ""):
        with pytest.raises(ValidationError):
            validate_relative_path(bad)
    assert validate_relative_path("fotos/2026/verão.jpg") == "fotos/2026/verão.jpg"

    for bad_lbl in ("; rm -rf /", "$(whoami)", "`id`", "a" * 40, "bad/label"):
        with pytest.raises(ValidationError):
            validate_volume_label(bad_lbl)
    assert validate_volume_label("BACKUP_2026-01") == "BACKUP_2026-01"


@pytest.mark.asyncio
async def test_auth_rbac_and_inter_client_privacy(tmp_path: Path) -> None:
    """T-SEC-01, T-SEC-02, T-SEC-08: token auth, RBAC, and strict privacy redaction between 3 clients."""
    cfg = ServerConfig(data_dir=tmp_path / "data", sim_step_delay_seconds=0.15)
    app = create_app(cfg)
    state = app.state.openburnbolt
    await state.controller.startup()
    try:
        admin = state.db.create_token("desktop-admin", Role.ADMIN)
        op1 = state.db.create_token("notebook-1", Role.OPERATOR)
        op2 = state.db.create_token("notebook-2", Role.OPERATOR)

        async with httpx.AsyncClient(app=app, base_url="http://test") as client:
            # T-SEC-01: unauthenticated rejected
            r = await client.get("/api/v1/status")
            assert r.status_code == 401

            # T-SEC-02: operator forbidden on admin endpoint
            r = await client.get(
                "/api/v1/admin/tokens", headers={"Authorization": f"Bearer {op1['token']}"}
            )
            assert r.status_code == 403

            # Admin can list and revoke
            r = await client.get(
                "/api/v1/admin/tokens", headers={"Authorization": f"Bearer {admin['token']}"}
            )
            assert r.status_code == 200 and len(r.json()) == 3

            # T-SEC-08: Notebook 1 burns with private volume label; Notebook 2 MUST NOT see label/files
            h1 = {"Authorization": f"Bearer {op1['token']}"}
            h2 = {"Authorization": f"Bearer {op2['token']}"}

            payload = b"documento confidencial da usuaria 1"
            stg = (
                await client.post(
                    "/api/v1/staging",
                    headers=h1,
                    json={"kind": "files", "volume_label": "DIARIO_SECRETO", "total_bytes": len(payload), "file_count": 1},
                )
            ).json()
            r_up = await client.put(
                f"/api/v1/staging/{stg['staging_id']}/file",
                params={"relative_path": "segredo.txt"},
                headers={**h1, "X-File-SHA256": sha256_bytes(payload)},
                content=payload,
            )
            assert r_up.status_code == 200

            drv = (await client.get("/api/v1/drive/status", headers=h1)).json()
            op_resp = await client.post(
                "/api/v1/operations",
                headers=h1,
                json={
                    "operation_type": "burn_files",
                    "staging_id": stg["staging_id"],
                    "volume_label": "DIARIO_SECRETO",
                    "verify_after_burn": True,
                    "expected_tray_change_epoch": drv["tray_change_epoch"],
                    "expected_media_state_token": drv["media_state_token"],
                },
            )
            assert op_resp.status_code == 201
            op_id = op_resp.json()["operation_id"]

            # While active, Notebook 2 polls /api/v1/status -> sees generic status ONLY
            st2 = (await client.get("/api/v1/status", headers=h2)).json()
            act2 = st2["active_operation"]
            assert act2 is not None
            assert act2["is_mine"] is False
            assert act2["owner_label"] == "Outro cliente"
            assert act2["volume_label"] is None
            assert act2["file_count"] is None
            assert act2["total_bytes"] is None
            assert "DIARIO_SECRETO" not in str(act2)
            assert "segredo.txt" not in str(act2)

            # Wait for completion
            for _ in range(40):
                cur = (await client.get(f"/api/v1/operations/{op_id}", headers=h1)).json()
                if cur["finished_at"]:
                    break
                await asyncio.sleep(0.05)

            # After completion, Notebook 2 gets 403 trying to view Notebook 1's operation
            r_priv = await client.get(f"/api/v1/operations/{op_id}", headers=h2)
            assert r_priv.status_code == 403

            # Revoked token immediately loses access
            r_rev = await client.delete(
                f"/api/v1/admin/tokens/{op2['client_id']}",
                headers={"Authorization": f"Bearer {admin['token']}"},
            )
            assert r_rev.status_code == 200
            r_after = await client.get("/api/v1/status", headers=h2)
            assert r_after.status_code == 401
    finally:
        await state.controller.shutdown()
        state.db.close()


def test_strict_tls13_enforcement_on_uvicorn_027(tmp_path: Path) -> None:
    """T-SEC-05 & T-SEC-06 (REV-06): Uvicorn 0.27.1 rejects TLS 1.2 and negotiates TLSv1.3."""
    port = _free_port()
    cfg = ServerConfig(
        bind_host="127.0.0.1",
        port=port,
        data_dir=tmp_path / "tls_srv",
        sim_step_delay_seconds=0.0,
    )
    pin = ensure_self_signed_cert(cfg.resolved_tls_cert, cfg.resolved_tls_key, hostname="localhost")
    app = create_app(cfg)
    token = app.state.openburnbolt.db.create_token("tls-tester", Role.OPERATOR)["token"]

    uv_cfg = StrictTLS13Config(
        app=app,
        host="127.0.0.1",
        port=port,
        workers=1,
        ssl_certfile=str(cfg.resolved_tls_cert),
        ssl_keyfile=str(cfg.resolved_tls_key),
        log_level="error",
    )
    server = uvicorn.Server(uv_cfg)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()

    try:
        # Wait for listening socket
        deadline = time.time() + 8.0
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        assert server.started

        # T-SEC-06: TLS 1.2-only client MUST be rejected by OpenSSL handshake
        ctx12 = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx12.check_hostname = False
        ctx12.verify_mode = ssl.CERT_NONE
        ctx12.maximum_version = ssl.TLSVersion.TLSv1_2
        with pytest.raises(ssl.SSLError):
            with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
                with ctx12.wrap_socket(sock, server_hostname="localhost"):
                    pass

        # T-SEC-05: TLS 1.3 probe + pinned HTTPS client succeeds
        observed_pin, tls_ver = probe_server_fingerprint("127.0.0.1", port)
        assert tls_ver == "TLSv1.3"
        assert observed_pin == pin

        transport = PinnedSyncHTTPTransport(expected_pin=pin)
        with httpx.Client(
            base_url=f"https://127.0.0.1:{port}",
            transport=transport,
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            r = client.get("/api/v1/health")
            assert r.status_code == 200
            assert r.json()["tls_version_enforced"] == "TLSv1.3"
    finally:
        server.should_exit = True
        th.join(timeout=5.0)


def test_pin_mismatch_aborts_before_sending_authorization_header(tmp_path: Path) -> None:
    """T-SEC-07 (REV-06): client aborts on TLS handshake mismatch with ZERO HTTP bytes transmitted."""
    cert_a = tmp_path / "a.crt"
    key_a = tmp_path / "a.key"
    cert_b = tmp_path / "b.crt"
    key_b = tmp_path / "b.key"
    pin_a = ensure_self_signed_cert(cert_a, key_a, hostname="localhost")
    pin_b = ensure_self_signed_cert(cert_b, key_b, hostname="localhost")
    assert pin_a != pin_b

    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(cert_b), keyfile=str(key_b))
    srv_ctx.minimum_version = ssl.TLSVersion.TLSv1_3

    received_data: list[bytes] = []
    ready = threading.Event()
    port_box: list[int] = []

    def rogue_server():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as lsock:
            lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            lsock.bind(("127.0.0.1", 0))
            lsock.listen(1)
            port_box.append(lsock.getsockname()[1])
            ready.set()
            conn, _addr = lsock.accept()
            with conn:
                conn.settimeout(2.0)
                try:
                    with srv_ctx.wrap_socket(conn, server_side=True) as tls_conn:
                        data = tls_conn.recv(4096)
                        received_data.append(data)
                except OSError:
                    received_data.append(b"")

    th = threading.Thread(target=rogue_server, daemon=True)
    th.start()
    assert ready.wait(timeout=3.0)

    transport = PinnedSyncHTTPTransport(expected_pin=pin_a)
    with httpx.Client(
        base_url=f"https://127.0.0.1:{port_box[0]}",
        transport=transport,
        headers={"Authorization": "Bearer obb_live_SUPER_SECRET_TOKEN_NEVER_LEAK"},
    ) as client:
        with pytest.raises(TLSPinMismatchError):
            client.get("/api/v1/health")

    th.join(timeout=3.0)
    joined = b"".join(received_data)
    assert joined == b"", f"Credencial ou HTTP vazou antes da validação do pin: {joined!r}"


@pytest.mark.asyncio
async def test_admin_device_token_management_and_last_admin_guard(tmp_path: Path) -> None:
    """Admin can manage device tokens via API (create, list, revoke) with last-admin protection."""
    cfg = ServerConfig(data_dir=tmp_path / "data_adm", sim_step_delay_seconds=0.0)
    app = create_app(cfg)
    state = app.state.openburnbolt
    await state.controller.startup()
    try:
        admin1 = state.db.create_token("desktop-admin", Role.ADMIN)
        h_adm1 = {"Authorization": f"Bearer {admin1['token']}"}

        async with httpx.AsyncClient(app=app, base_url="http://test") as client:
            # 1. Status exposes caller identity and role for UI gating
            st = (await client.get("/api/v1/status", headers=h_adm1)).json()
            assert st["client_id"] == admin1["client_id"]
            assert st["client_name"] == "desktop-admin"
            assert st["client_role"] == "admin"

            # 2. Sole active admin cannot lock themselves out
            r_self = await client.delete(f"/api/v1/admin/tokens/{admin1['client_id']}", headers=h_adm1)
            assert r_self.status_code == 409
            assert r_self.json()["code"] == "LAST_ADMIN_PROTECTED"

            # 3. Admin creates a token for a notebook with a friendly nickname
            r_nb = await client.post(
                "/api/v1/admin/tokens",
                headers=h_adm1,
                json={"client_name": "Notebook da sala", "role": "operator"},
            )
            assert r_nb.status_code == 201
            nb_data = r_nb.json()
            assert nb_data["client_name"] == "Notebook da sala"
            assert nb_data["role"] == "operator"
            assert nb_data["token"].startswith("obb_live_")
            h_nb = {"Authorization": f"Bearer {nb_data['token']}"}

            # 4. Notebook authenticates cleanly and sees operator role (no admin access)
            st_nb = (await client.get("/api/v1/status", headers=h_nb)).json()
            assert st_nb["client_id"] == nb_data["client_id"]
            assert st_nb["client_name"] == "Notebook da sala"
            assert st_nb["client_role"] == "operator"
            assert (await client.get("/api/v1/admin/tokens", headers=h_nb)).status_code == 403

            # 5. Admin lists tokens and sees nickname + last_seen_at populated
            listed = (await client.get("/api/v1/admin/tokens", headers=h_adm1)).json()
            by_id = {item["client_id"]: item for item in listed}
            assert nb_data["client_id"] in by_id
            assert by_id[nb_data["client_id"]]["client_name"] == "Notebook da sala"
            assert by_id[nb_data["client_id"]]["revoked_at"] is None
            assert by_id[nb_data["client_id"]]["last_seen_at"] is not None

            # 6. Admin revokes notebook token -> immediate 401 and revoked_at stamped
            r_rev = await client.delete(f"/api/v1/admin/tokens/{nb_data['client_id']}", headers=h_adm1)
            assert r_rev.status_code == 200
            assert (await client.get("/api/v1/status", headers=h_nb)).status_code == 401
            listed2 = (await client.get("/api/v1/admin/tokens", headers=h_adm1)).json()
            by_id2 = {item["client_id"]: item for item in listed2}
            assert by_id2[nb_data["client_id"]]["revoked_at"] is not None

            # 7. Adding a second admin unlocks revoking the first admin
            r_adm2 = await client.post(
                "/api/v1/admin/tokens",
                headers=h_adm1,
                json={"client_name": "Notebook admin", "role": "admin"},
            )
            assert r_adm2.status_code == 201
            r_self_ok = await client.delete(f"/api/v1/admin/tokens/{admin1['client_id']}", headers=h_adm1)
            assert r_self_ok.status_code == 200
            assert (await client.get("/api/v1/status", headers=h_adm1)).status_code == 401
    finally:
        await state.controller.shutdown()
        state.db.close()
