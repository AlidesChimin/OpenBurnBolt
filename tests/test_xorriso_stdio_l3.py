# SPDX-License-Identifier: GPL-3.0-or-later
"""L3 real xorriso stdio: integration tests + GUI/i18n smoke tests.

NOTE (REV-09): These tests verify software-layer ISO 9660 authoring, -pkt_output parsing,
rootless -osirrox extraction, independent SHA-256 verification, and pure-UDF rejection.
They do NOT homologate physical SCSI/MMC hardware commands (Etapa 3).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from openburnbolt_server.backends.base import BackendError
from openburnbolt_server.backends.xorriso import XorrisoBackend
from openburnbolt_shared.i18n import _
from openburnbolt_shared.schemas import EraseMode
from openburnbolt_shared.validation import sha256_file


@pytest.mark.asyncio
async def test_xorriso_stdio_burn_verify_corrupt_extract_blank(tmp_path: Path) -> None:
    """T-XOR-01..04: real xorriso 1.5.6 against stdio: file with independent SHA-256 verification."""
    target_iso = tmp_path / "pseudo_disc.iso"
    backend = XorrisoBackend(device=f"stdio:{target_iso}")

    src_dir = tmp_path / "src"
    (src_dir / "pasta com espaço").mkdir(parents=True)
    f1 = src_dir / "ola_utf8.txt"
    f2 = src_dir / "pasta com espaço" / "relatório_ação.bin"
    f1.write_text("Conteúdo UTF-8 preservado: coração, edição, ação.\n", encoding="utf-8")
    f2.write_bytes(b"OPENBURNBOLT-BINARY-PAYLOAD-" * 200)

    manifest = {
        "files": [
            {"relative_path": "ola_utf8.txt", "size_bytes": f1.stat().st_size, "sha256": sha256_file(f1)},
            {
                "relative_path": "pasta com espaço/relatório_ação.bin",
                "size_bytes": f2.stat().st_size,
                "sha256": sha256_file(f2),
            },
        ]
    }

    # T-XOR-01: Author ISO via xorriso stdio: and inspect TOC
    await backend.burn_files(src_dir, "OPENBURNBOLT_L3")
    snap = await backend.inspect_media()
    assert snap.media_present is True
    assert snap.filesystem_type == "iso9660"
    assert snap.volume_id == "OPENBURNBOLT_L3"

    # T-XOR-02 (pass): Independent SHA-256 verification succeeds on intact image
    assert await backend.verify_files_sha256(manifest) is True

    # T-XOR-03: Rootless -osirrox extraction matches original SHA-256
    ext_dir = tmp_path / "extracted"
    paths = await backend.extract_files(
        ["ola_utf8.txt", "pasta com espaço/relatório_ação.bin"], ext_dir
    )
    assert len(paths) == 2
    assert sha256_file(ext_dir / "ola_utf8.txt") == sha256_file(f1)
    assert sha256_file(ext_dir / "pasta com espaço" / "relatório_ação.bin") == sha256_file(f2)

    # T-XOR-02 (fail on corruption): Flip 1 byte inside stored file payload in the ISO
    raw = bytearray(target_iso.read_bytes())
    idx = raw.find(b"OPENBURNBOLT-BINARY-PAYLOAD-")
    assert idx > 0
    raw[idx] ^= 0xFF
    target_iso.write_bytes(bytes(raw))

    with pytest.raises(BackendError) as exc_info:
        await backend.verify_files_sha256(manifest)
    assert exc_info.value.code == "VERIFY_SHA256_MISMATCH"

    # T-XOR-04: Blank stdio: target and verify blank state
    await backend.erase_or_format(EraseMode.FAST)
    snap_blank = await backend.inspect_media()
    assert snap_blank.has_data is False


@pytest.mark.asyncio
async def test_xorriso_pure_udf_graceful_rejection(tmp_path: Path) -> None:
    """T-XOR-05 (REV-01): pure-UDF image without ISO 9660 bridge is cleanly rejected without crash."""
    udf_iso = tmp_path / "pure_udf.iso"
    buf = bytearray(65536)
    buf[32768:32773] = b"BEA01"
    buf[34816:34821] = b"NSR02"
    udf_iso.write_bytes(bytes(buf))

    backend = XorrisoBackend(device=f"stdio:{udf_iso}")
    snap = await backend.inspect_media()
    assert snap.filesystem_type == "pure_udf"

    with pytest.raises(BackendError) as exc_info:
        await backend.list_disc_tree()
    assert exc_info.value.code == "UNSUPPORTED_FILESYSTEM_PURE_UDF"


def test_gui_and_i18n_imports() -> None:
    """Smoke test: verify GTK4/Libadwaita desktop app modules and pt_BR i18n load cleanly."""
    import openburnbolt_desktop.app as gui_app
    from openburnbolt_shared.schemas import Role

    assert _("Gravar Disco") == "Gravar Disco"
    assert gui_app.APP_ID == "io.github.openburnbolt.Desktop"
    assert gui_app.CSS_PATH.exists()
    assert gui_app.ICON_PATH.exists()
    assert hasattr(gui_app, "AuthorizedDevicesDialog")
    assert hasattr(gui_app, "ConnectionDialog")
    assert gui_app._role_label(Role.ADMIN) == "Administrador"
    assert gui_app._role_label(Role.OPERATOR) == "Usuário padrão"
    assert gui_app._format_iso_short(None) == "Nunca conectado"
