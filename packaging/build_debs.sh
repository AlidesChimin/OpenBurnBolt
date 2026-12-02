#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Builds native Debian (.deb) packages for openburnbolt-server and openburnbolt-desktop
# using native Ubuntu 24.04 APT dependencies.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="0.1.1"
OUT_DIR="${ROOT_DIR}/dist"
BUILD_TMP="$(mktemp -d /tmp/openburnbolt_deb_build.XXXXXX)"
trap 'rm -rf "${BUILD_TMP}"' EXIT

mkdir -p "${OUT_DIR}"

copy_pkg_src() {
    local src_pkg="$1"
    local dst_dir="$2"
    mkdir -p "${dst_dir}"
    cp -r "${ROOT_DIR}/src/${src_pkg}" "${dst_dir}/"
    find "${dst_dir}" -name "__pycache__" -type d -exec rm -rf {} +
    find "${dst_dir}" -name "*.pyc" -delete
}

# ==============================================================================
# 1. openburnbolt-server_${VERSION}_all.deb
# ==============================================================================
SRV="${BUILD_TMP}/openburnbolt-server"
mkdir -p \
    "${SRV}/DEBIAN" \
    "${SRV}/usr/lib/openburnbolt" \
    "${SRV}/usr/bin" \
    "${SRV}/etc/openburnbolt" \
    "${SRV}/lib/systemd/system" \
    "${SRV}/usr/lib/sysusers.d" \
    "${SRV}/usr/lib/tmpfiles.d" \
    "${SRV}/usr/share/doc/openburnbolt-server"

copy_pkg_src "openburnbolt_shared" "${SRV}/usr/lib/openburnbolt"
copy_pkg_src "openburnbolt_server" "${SRV}/usr/lib/openburnbolt"

cat <<'EOF' > "${SRV}/usr/bin/openburnbolt-server"
#!/usr/bin/env python3
import sys
sys.path.insert(0, "/usr/lib/openburnbolt")
from openburnbolt_server.__main__ import main
raise SystemExit(main())
EOF
chmod 0755 "${SRV}/usr/bin/openburnbolt-server"

cat <<'EOF' > "${SRV}/usr/bin/openburnbolt-ctl"
#!/usr/bin/env python3
import sys
sys.path.insert(0, "/usr/lib/openburnbolt")
from openburnbolt_server.cli import main
raise SystemExit(main())
EOF
chmod 0755 "${SRV}/usr/bin/openburnbolt-ctl"

cp "${ROOT_DIR}/packaging/server/server.toml.example" "${SRV}/etc/openburnbolt/server.toml"
chmod 0640 "${SRV}/etc/openburnbolt/server.toml"
cp "${ROOT_DIR}/packaging/server/openburnbolt-server.service" "${SRV}/lib/systemd/system/openburnbolt-server.service"
cp "${ROOT_DIR}/README.md" "${SRV}/usr/share/doc/openburnbolt-server/README.md"
[ -f "${ROOT_DIR}/README.pt-BR.md" ] && cp "${ROOT_DIR}/README.pt-BR.md" "${SRV}/usr/share/doc/openburnbolt-server/README.pt-BR.md"
[ -f "${ROOT_DIR}/CHANGELOG.md" ] && cp "${ROOT_DIR}/CHANGELOG.md" "${SRV}/usr/share/doc/openburnbolt-server/CHANGELOG.md"
cp "${ROOT_DIR}/LICENSE" "${SRV}/usr/share/doc/openburnbolt-server/copyright"

cat <<'EOF' > "${SRV}/usr/lib/sysusers.d/openburnbolt.conf"
u openburnbolt - "OpenBurnBolt Optical Service" /var/lib/openburnbolt /usr/sbin/nologin
m openburnbolt cdrom
EOF

cat <<'EOF' > "${SRV}/usr/lib/tmpfiles.d/openburnbolt.conf"
d /var/lib/openburnbolt 0750 openburnbolt openburnbolt -
d /var/lib/openburnbolt/staging 0750 openburnbolt openburnbolt -
d /var/lib/openburnbolt/artifacts 0750 openburnbolt openburnbolt -
d /etc/openburnbolt/tls 0750 root openburnbolt -
EOF

cat <<EOF > "${SRV}/DEBIAN/control"
Package: openburnbolt-server
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Maintainer: Alides Baptista Chimin Junior <alideschimin@users.noreply.github.com>
Homepage: https://github.com/AlidesChimin/OpenBurnBolt
Depends: python3 (>= 3.11), python3-fastapi, python3-pydantic, uvicorn, python3-cryptography, xorriso
Recommends: python3-pyudev
Description: OpenBurnBolt Server - isolated HTTPS TLS 1.3 service for remote optical drives
 Lightweight headless service that exposes a Linux optical disc drive (CD/DVD)
 over the local network via strict HTTPS (TLS 1.3), running GNU xorriso under a
 dedicated unprivileged system user with storage quota and host-reserve guards.
EOF

cat <<'EOF' > "${SRV}/DEBIAN/conffiles"
/etc/openburnbolt/server.toml
EOF

cat <<'EOF' > "${SRV}/DEBIAN/postinst"
#!/bin/sh
set -e
if command -v systemd-sysusers >/dev/null 2>&1; then
    systemd-sysusers /usr/lib/sysusers.d/openburnbolt.conf || true
fi
if ! id -u openburnbolt >/dev/null 2>&1; then
    adduser --system --group --no-create-home --home /var/lib/openburnbolt --shell /usr/sbin/nologin openburnbolt || true
    usermod -aG cdrom openburnbolt || true
fi
if command -v systemd-tmpfiles >/dev/null 2>&1; then
    systemd-tmpfiles --create /usr/lib/tmpfiles.d/openburnbolt.conf || true
fi
chown root:openburnbolt /etc/openburnbolt /etc/openburnbolt/server.toml 2>/dev/null || true
chmod 0750 /etc/openburnbolt 2>/dev/null || true
chmod 0640 /etc/openburnbolt/server.toml 2>/dev/null || true
if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
fi
exit 0
EOF
chmod 0755 "${SRV}/DEBIAN/postinst"

cat <<'EOF' > "${SRV}/DEBIAN/prerm"
#!/bin/sh
set -e
if command -v systemctl >/dev/null 2>&1; then
    systemctl stop openburnbolt-server.service 2>/dev/null || true
    systemctl disable openburnbolt-server.service 2>/dev/null || true
fi
exit 0
EOF
chmod 0755 "${SRV}/DEBIAN/prerm"

cat <<'EOF' > "${SRV}/DEBIAN/postrm"
#!/bin/sh
set -e
if [ "$1" = "purge" ]; then
    rm -rf /var/lib/openburnbolt /etc/openburnbolt/tls
fi
if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
fi
exit 0
EOF
chmod 0755 "${SRV}/DEBIAN/postrm"

dpkg-deb --root-owner-group --build "${SRV}" "${OUT_DIR}/openburnbolt-server_${VERSION}_all.deb"

# ==============================================================================
# 2. openburnbolt-desktop_${VERSION}_all.deb
# ==============================================================================
DESK="${BUILD_TMP}/openburnbolt-desktop"
mkdir -p \
    "${DESK}/DEBIAN" \
    "${DESK}/usr/lib/openburnbolt-desktop" \
    "${DESK}/usr/bin" \
    "${DESK}/usr/share/applications" \
    "${DESK}/usr/share/icons/hicolor/scalable/apps" \
    "${DESK}/usr/share/doc/openburnbolt-desktop"

copy_pkg_src "openburnbolt_shared" "${DESK}/usr/lib/openburnbolt-desktop"
copy_pkg_src "openburnbolt_desktop" "${DESK}/usr/lib/openburnbolt-desktop"

cat <<'EOF' > "${DESK}/usr/bin/openburnbolt-desktop"
#!/usr/bin/env python3
import sys
sys.path.insert(0, "/usr/lib/openburnbolt-desktop")
from openburnbolt_desktop.__main__ import main
raise SystemExit(main())
EOF
chmod 0755 "${DESK}/usr/bin/openburnbolt-desktop"

cp "${ROOT_DIR}/packaging/desktop/io.github.openburnbolt.Desktop.desktop" \
   "${DESK}/usr/share/applications/io.github.openburnbolt.Desktop.desktop"
cp "${ROOT_DIR}/src/openburnbolt_desktop/icon.svg" \
   "${DESK}/usr/share/icons/hicolor/scalable/apps/io.github.openburnbolt.Desktop.svg"
cp "${ROOT_DIR}/README.md" "${DESK}/usr/share/doc/openburnbolt-desktop/README.md"
[ -f "${ROOT_DIR}/README.pt-BR.md" ] && cp "${ROOT_DIR}/README.pt-BR.md" "${DESK}/usr/share/doc/openburnbolt-desktop/README.pt-BR.md"
[ -f "${ROOT_DIR}/CHANGELOG.md" ] && cp "${ROOT_DIR}/CHANGELOG.md" "${DESK}/usr/share/doc/openburnbolt-desktop/CHANGELOG.md"
cp "${ROOT_DIR}/LICENSE" "${DESK}/usr/share/doc/openburnbolt-desktop/copyright"

cat <<EOF > "${DESK}/DEBIAN/control"
Package: openburnbolt-desktop
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Maintainer: Alides Baptista Chimin Junior <alideschimin@users.noreply.github.com>
Homepage: https://github.com/AlidesChimin/OpenBurnBolt
Depends: python3 (>= 3.11), python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1, python3-httpx, python3-pydantic
Recommends: python3-secretstorage
Description: OpenBurnBolt Desktop - native Ubuntu GTK4/Libadwaita client for remote optical drives
 Native GTK4/Libadwaita desktop application to select files, folders, or ISO
 images and read, burn, erase, verify, and eject CDs/DVDs on a remote OpenBurnBolt
 Linux server over the local network with TLS 1.3 pinning and token auth.
EOF

dpkg-deb --root-owner-group --build "${DESK}" "${OUT_DIR}/openburnbolt-desktop_${VERSION}_all.deb"

(
    cd "${OUT_DIR}"
    sha256sum "openburnbolt-server_${VERSION}_all.deb" "openburnbolt-desktop_${VERSION}_all.deb" > SHA256SUMS
)

echo ""
echo "=== DEB packages built successfully (${VERSION}) ==="
ls -lh "${OUT_DIR}/openburnbolt-server_${VERSION}_all.deb" "${OUT_DIR}/openburnbolt-desktop_${VERSION}_all.deb" "${OUT_DIR}/SHA256SUMS"
cat "${OUT_DIR}/SHA256SUMS"
