# SPDX-License-Identifier: GPL-3.0-or-later
"""Entry point for `openburnbolt-server` enforcing strict TLS 1.3 (workers=1)."""

from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from openburnbolt_server.app import create_app
from openburnbolt_server.config import load_config
from openburnbolt_server.tls import StrictTLS13Config, ensure_self_signed_cert, formatted_cert_fingerprint


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="openburnbolt-server", description="OpenBurnBolt Server (HTTPS TLS 1.3)")
    parser.add_argument("--config", type=Path, default=None, help="Caminho para server.toml")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    ensure_self_signed_cert(cfg.resolved_tls_cert, cfg.resolved_tls_key, hostname=cfg.tls_hostname)

    print(f"[OpenBurnBolt Server] Escutando em https://{cfg.bind_host}:{cfg.port} (backend={cfg.backend_kind})")
    print(f"[OpenBurnBolt Server] TLS 1.3 Pin SHA-256: {formatted_cert_fingerprint(cfg.resolved_tls_cert)}")

    app = create_app(cfg)
    uv_config = StrictTLS13Config(
        app=app,
        host=cfg.bind_host,
        port=cfg.port,
        workers=1,
        ssl_certfile=str(cfg.resolved_tls_cert),
        ssl_keyfile=str(cfg.resolved_tls_key),
        log_level="info",
    )
    server = uvicorn.Server(uv_config)
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
