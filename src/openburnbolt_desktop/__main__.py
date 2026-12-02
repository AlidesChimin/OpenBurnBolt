# SPDX-License-Identifier: GPL-3.0-or-later
"""Entry point for `openburnbolt-desktop`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from openburnbolt_desktop.app import OpenBurnBoltDesktopApp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="openburnbolt-desktop", description="OpenBurnBolt Desktop (GTK4 + Libadwaita)")
    parser.add_argument("--config-dir", type=Path, default=None, help="Diretório alternativo de configuração local")
    args, remaining = parser.parse_known_args(argv)

    app = OpenBurnBoltDesktopApp(config_dir=args.config_dir)
    return app.run([sys.argv[0], *remaining])


if __name__ == "__main__":
    raise SystemExit(main())
