#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Inicia o OpenBurnBolt Server local em modo gravador simulado (127.0.0.1:8743, TLS 1.3)
# e abre o OpenBurnBolt Desktop (GTK4 + Libadwaita) já pareado para testes gráficos locais.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DEV_DIR="${ROOT_DIR}/.local_dev"
SRV_DIR="${DEV_DIR}/server"
CLI_DIR="${DEV_DIR}/client_config"
PY="${ROOT_DIR}/.venv/bin/python3"
if [ ! -x "${PY}" ]; then
    PY="python3"
fi

export PYTHONPATH="${ROOT_DIR}/src"
export OPENBURNBOLT_BIND_HOST="127.0.0.1"
export OPENBURNBOLT_PORT="8743"
export OPENBURNBOLT_DATA_DIR="${SRV_DIR}"
export OPENBURNBOLT_BACKEND="simulated"
export OPENBURNBOLT_SIM_STEP_DELAY="0.25"

mkdir -p "${SRV_DIR}" "${CLI_DIR}"

# 1. Inicializar TLS 1.3 + token local de demonstração (somente na primeira execução)
if [ ! -f "${CLI_DIR}/token.secret" ] || [ ! -f "${SRV_DIR}/tls/server.crt" ]; then
    "${PY}" - <<PYEOF
import json
from pathlib import Path
from openburnbolt_server.config import load_config
from openburnbolt_server.db import Database
from openburnbolt_server.tls import ensure_self_signed_cert
from openburnbolt_shared.schemas import Role
from openburnbolt_shared.tls_pinning import save_pin_file

cfg = load_config()
pin = ensure_self_signed_cert(cfg.resolved_tls_cert, cfg.resolved_tls_key, hostname="localhost")
db = Database(cfg.db_path)
created = db.create_token("desktop-local-demo", Role.ADMIN)
db.close()

cli = Path("${CLI_DIR}")
cli.mkdir(parents=True, exist_ok=True)
(cli / "client.json").write_text(json.dumps({"host": "127.0.0.1", "port": 8743}, indent=2), encoding="utf-8")
save_pin_file(cli / "server.pin", pin)
tok_file = cli / "token.secret"
tok_file.write_text(created["token"] + "\n", encoding="utf-8")
tok_file.chmod(0o600)
print(f"[OpenBurnBolt Demo] Ambiente local inicializado em {cli}")
PYEOF
fi

# 2. Se --server-only for passado, executa apenas o servidor em primeiro plano
if [ "${1:-}" = "--server-only" ]; then
    exec "${PY}" -m openburnbolt_server
fi

# 3. Se o servidor local ainda não estiver escutando em 127.0.0.1:8743, inicia em background
SRV_PID=""
if ! ss -tln 2>/dev/null | grep -q '127.0.0.1:8743'; then
    "${PY}" -m openburnbolt_server > "${DEV_DIR}/server.log" 2>&1 &
    SRV_PID=$!
    for _ in $(seq 1 40); do
        if ss -tln 2>/dev/null | grep -q '127.0.0.1:8743'; then
            break
        fi
        sleep 0.15
    done
fi

cleanup() {
    if [ -n "${SRV_PID}" ]; then
        kill "${SRV_PID}" 2>/dev/null || true
    fi
}
trap cleanup EXIT

# 4. Abre o cliente gráfico GTK4 + Libadwaita
"${PY}" -m openburnbolt_desktop --config-dir "${CLI_DIR}"
