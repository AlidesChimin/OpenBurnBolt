# SPDX-License-Identifier: GPL-3.0-or-later
"""Administrative CLI (`openburnbolt-ctl`) for local token & TLS management on the server."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from openburnbolt_server.config import load_config
from openburnbolt_server.db import Database
from openburnbolt_server.tls import ensure_self_signed_cert, formatted_cert_fingerprint
from openburnbolt_shared.schemas import Role


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="openburnbolt-ctl",
        description="Ferramenta administrativa local do OpenBurnBolt Server",
    )
    parser.add_argument("--config", type=Path, default=None, help="Caminho do server.toml")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-tls", help="Garante certificado TLS autoassinado e exibe impressão digital SHA-256")
    p_init.add_argument("--hostname", default=None, help="Hostname CN/SAN opcional")

    sub.add_parser("tls-fingerprint", help="Exibe a impressão digital SHA-256 do certificado TLS atual")

    p_tc = sub.add_parser("token-create", help="Cria token individual para um cliente Ubuntu")
    p_tc.add_argument("--name", required=True, help="Nome identificador do cliente (ex.: desktop-admin)")
    p_tc.add_argument("--role", choices=["admin", "operator"], default="operator")

    sub.add_parser("token-list", help="Lista clientes/tokens registrados (sem exibir segredos)")

    p_tr = sub.add_parser("token-revoke", help="Revoga um token pelo client_id")
    p_tr.add_argument("client_id")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)

    if args.cmd == "init-tls":
        host = args.hostname or cfg.tls_hostname
        ensure_self_signed_cert(cfg.resolved_tls_cert, cfg.resolved_tls_key, hostname=host)
        print(f"Certificado TLS: {cfg.resolved_tls_cert}")
        print(f"SHA-256 Pin:     {formatted_cert_fingerprint(cfg.resolved_tls_cert)}")
        return 0

    if args.cmd == "tls-fingerprint":
        if not cfg.resolved_tls_cert.exists():
            print("Certificado TLS ainda não foi gerado. Execute: openburnbolt-ctl init-tls", file=sys.stderr)
            return 1
        print(formatted_cert_fingerprint(cfg.resolved_tls_cert))
        return 0

    db = Database(cfg.db_path)
    try:
        if args.cmd == "token-create":
            created = db.create_token(args.name, Role(args.role))
            print(f"client_id:   {created['client_id']}")
            print(f"client_name: {created['client_name']}")
            print(f"role:        {created['role'].value}")
            print(f"token:       {created['token']}")
            print("AVISO: guarde o token no GNOME Keyring do cliente; ele não será exibido novamente.")
            return 0

        if args.cmd == "token-list":
            for row in db.list_tokens():
                st = "REVOGADO" if row["revoked_at"] else "ATIVO"
                print(
                    f"{row['client_id']}  {row['role']:8s}  {st:8s}  {row['client_name']}  (ultimo acesso: {row['last_seen_at'] or '-'})"
                )
            return 0

        if args.cmd == "token-revoke":
            ok = db.revoke_token(args.client_id)
            print("Token revogado." if ok else "Token não encontrado ou já revogado.")
            return 0 if ok else 1
    finally:
        db.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
