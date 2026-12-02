<p align="center">
  <img src="assets/logo.svg" alt="OpenBurnBolt logo" width="128" height="128">
</p>

<h1 align="center">OpenBurnBolt: Remote Optical Disc Burning and Management for Linux</h1>

<p align="center">
  <strong><em>Burn discs, not your computer.</em></strong>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0--or--later-blue.svg" alt="License: GPL-3.0-or-later"></a>
  <a href="CHANGELOG.md"><img src="https://img.shields.io/badge/version-0.1.1-green.svg" alt="Version 0.1.1"></a>
  <a href="https://doi.org/10.5281/zenodo.24737172"><img src="https://zenodo.org/badge/DOI/10.5281/zenodo.24737172.svg" alt="DOI"></a>
  <a href="#requirements"><img src="https://img.shields.io/badge/platform-Ubuntu%2024.04%2B%20%7C%20Linux-orange.svg" alt="Platform: Ubuntu 24.04+ | Linux"></a>
</p>

> 🇧🇷 **Leia em Português (Brasil):** [README.pt-BR.md](README.pt-BR.md) — *Queime discos, não seu computador.*

**OpenBurnBolt** is a lightweight, free and open-source client-server application (`GPL-3.0-or-later`) that lets you **repurpose optical disc drives (CD/DVD) installed in Linux computers or servers, making their capabilities safely available across your local network (LAN)**.

Modern laptops and desktops rarely ship with optical drives, while an existing Linux desktop or home server often still has a perfectly functional CD/DVD drive. OpenBurnBolt avoids heavy stacks (no Docker, no external database server, no SSH exposed to clients) and wraps proven Linux tooling (**GNU `xorriso`**) behind a hardened **TLS 1.3 HTTPS** service and a native **Ubuntu GTK4 / Libadwaita** desktop interface.

---

## Features

- **Remote optical drive access over LAN:** Identify drive model, tray status, inserted media profile (`CD-R`, `CD-RW`, `CD-ROM`, `DVD-R`, `DVD+R`, `DVD-RW`, `DVD+RW`, `DVD-ROM`), capacity, and volume label.
- **Read data discs:** Browse files and directories on ISO 9660 / Joliet / Rock Ridge discs, extract selected files (preserving UTF-8 filenames), or generate and download full `.iso` disc images.
- **Burn files, folders, and ISO images:** Drag-and-drop selection, capacity meter, optional post-burn SHA-256 verification, and safe erasure/formatting controls for rewritable media (`CD-RW`, `DVD-RW`, `DVD+RW`).
- **Remote tray ejection:** Eject the physical tray remotely when idle.
- **Security by design:**
  - Strict **TLS 1.3** transport (TLS 1.2 rejected) with **pre-credential SHA-256 certificate pinning** (credentials are never transmitted if the certificate fingerprint does not match).
  - Individual per-device bearer tokens stored as salted hashes on the server and saved in **GNOME Keyring** on the client.
  - **Role-based access (`admin` / `operator`)** and **in-app Authorized Devices management**: administrators generate tokens with computer nicknames, copy one-time tokens and TLS fingerprints, and revoke devices directly from the GUI without SSH.
  - **Accidental-erasure protection:** Destructive operations on media with existing data require explicit confirmation bound to the live tray/media state (`tray_change_epoch` + `media_state_token`).
  - **Storage & host isolation:** Runs under a dedicated unprivileged `openburnbolt` user (`systemd` hardened sandbox), enforces streaming SHA-256 upload checks, and continuously monitors `statvfs` to respect both the OpenBurnBolt staging quota and a configurable minimum free-space reserve on the host filesystem.
  - **Safe crash recovery:** Interrupted optical operations are marked `indeterminate` after a restart and never auto-restarted blindly.
  - **Negligible idle footprint:** ~30 MiB RAM and ~0% CPU when idle.

---

## Screenshots

*All screenshots below were captured from the real GTK4 / Libadwaita interface running against the built-in simulated optical drive with fictitious data.*

| Burn & Media Overview (`Gravar`) | Disc Browser & Extraction (`Ler Disco`) |
| :---: | :---: |
| ![OpenBurnBolt Burn View](assets/screenshots/01-burn-view.png) | ![OpenBurnBolt Read View](assets/screenshots/02-read-view.png) |

| Admin Authorized Devices Manager (`Dispositivos Autorizados`) |
| :---: |
| ![OpenBurnBolt Authorized Devices](assets/screenshots/03-authorized-devices.png) |

---

## Simplified Architecture

```text
+---------------------------------------+        HTTPS (TLS 1.3 + SHA-256 Pin)        +------------------------------------------+
|  OpenBurnBolt Desktop (Ubuntu Client) | <-----------------------------------------> |  OpenBurnBolt Server (Linux Host / LAN)  |
|                                       |        Per-device Bearer Token              |                                          |
|  - Python 3 + GTK4 / Libadwaita       |                                             |  - Python 3 + FastAPI + Uvicorn          |
|  - GNOME Keyring token storage        |  Streaming uploads/downloads + SHA-256      |  - SQLite WAL (tokens, lock, state)      |
|  - In-app Admin Device Manager        |                                             |  - Live statvfs quota/reserve guard      |
+---------------------------------------+                                             |  - Dedicated systemd user: openburnbolt  |
                                                                                      +--------------------+---------------------+
                                                                                                           | shell=False
                                                                                                           v
                                                                                      +------------------------------------------+
                                                                                      |  GNU xorriso -> /dev/sr0 (group cdrom)   |
                                                                                      +------------------------------------------+
```

- **Server (`openburnbolt-server`):** Headless HTTP/JSON API listening on port `8743/tcp` (configurable LAN `bind_host`). Serializes optical operations with a simple single-operation drive lock (`HTTP 409 DRIVE_BUSY`) and cleans temporary staging/artifact files automatically.
- **Desktop (`openburnbolt-desktop`):** Native Ubuntu GTK4/Libadwaita GUI (currently localized in Brazilian Portuguese with `gettext` infrastructure ready for additional languages).

---

## Verification & Hardware Homologation Transparency

OpenBurnBolt explicitly distinguishes between software-level automated testing, physical hardware validation completed so far, and operations still pending physical media testing:

| Capability | Automated Tests (`pytest` + `xorriso stdio:`) | Physical Optical Drive Validation | Notes |
|---|:---:|:---:|---|
| Strict TLS 1.3, TLS 1.2 rejection, pre-credential certificate pinning | **Verified** | **Verified** | Tested locally and over LAN |
| Token auth, RBAC (`admin`/`operator`), in-app device management, last-admin guard | **Verified** | **Verified** | Tested locally and over LAN |
| 3-client concurrency lock & inter-client privacy redaction | **Verified** | — | Verified in L2 automated suite |
| Storage quota, host free-space reserve cutoff, crash recovery (`indeterminate`) | **Verified** | — | Verified in L2 automated suite |
| Physical optical drive detection & empty-tray detection | **Verified** | **Verified** | Validated on real SATA optical drive |
| **Data DVD-ROM reading, file listing, extraction, ISO creation, SHA-256 integrity, LAN transfer & remote tray ejection** | **Verified** | **Verified** | **Validated by the author on a physical DVD** |
| **Physical CD/DVD burning (files & ISO images)** | **Verified** *(virtual `stdio:`)* | **Pending homologation** | **Not yet validated with physical writable discs** |
| **Physical rewritable erasing / formatting (`CD-RW`, `DVD-RW`, `DVD+RW`)** | **Verified** *(virtual `stdio:`)* | **Pending homologation** | **Not yet validated with physical RW discs** |
| **Post-burn physical media SHA-256 verification** | **Verified** *(virtual `stdio:`)* | **Pending homologation** | **Not yet validated on physically burned media** |

> **Important:** Burning, erasing, and rewriting workflows are thoroughly verified against GNU `xorriso`'s `stdio:` virtual image target, but have **not yet been homologated on physical writable CD/DVD media**. Feedback and hardware reports from users testing physical burning are welcome via GitHub Issues.

---

## Requirements

### Server (Linux host with optical drive)
- Ubuntu 24.04 LTS (or compatible Debian/Ubuntu distribution with Python >= 3.11)
- Physical optical drive accessible via `/dev/sr0` (or persistent `/dev/disk/by-id/...`)
- Native APT dependencies (installed automatically by the `.deb` package):
  `python3 (>= 3.11)`, `python3-fastapi`, `python3-pydantic`, `uvicorn`, `python3-cryptography`, `xorriso` (recommended: `python3-pyudev`)

### Desktop Client (Ubuntu computers on the LAN)
- Ubuntu 24.04 LTS (GNOME / GTK4 / Libadwaita)
- Native APT dependencies (installed automatically by the `.deb` package):
  `python3 (>= 3.11)`, `python3-gi`, `gir1.2-gtk-4.0`, `gir1.2-adw-1`, `python3-httpx`, `python3-pydantic` (recommended: `python3-secretstorage` for GNOME Keyring integration)

---

## Installation

Download the `.deb` packages and `SHA256SUMS` from the [GitHub Releases](https://github.com/AlidesChimin/OpenBurnBolt/releases) page and verify integrity first:

```bash
sha256sum -c SHA256SUMS --ignore-missing
```

### 1. Install the Server (on the Linux machine with the optical drive)

```bash
sudo apt update
sudo apt install ./openburnbolt-server_0.1.1_all.deb
```

### 2. Install the Desktop Client (on each Ubuntu computer)

```bash
sudo apt update
sudo apt install ./openburnbolt-desktop_0.1.1_all.deb
```

After installation, launch **OpenBurnBolt** from the Ubuntu application menu or run `openburnbolt-desktop`.

---

## Initial Server Configuration

1. **Edit `/etc/openburnbolt/server.toml`** to bind to your server's LAN IP address and confirm your optical drive path (a persistent `/dev/disk/by-id/...` path is recommended):

   ```bash
   sudo nano /etc/openburnbolt/server.toml
   ```

   Example excerpt:
   ```toml
   [server]
   bind_host = "192.168.1.50"   # Replace with your server's LAN IP
   port = 8743
   data_dir = "/var/lib/openburnbolt"

   [storage]
   quota_bytes = 17179869184             # 16 GiB temporary quota for OpenBurnBolt
   min_free_reserve_bytes = 16106127360  # 15 GiB minimum free space reserved for host

   [drive]
   backend = "xorriso"
   device = "/dev/sr0"                   # Or /dev/disk/by-id/ata-...
   ```

2. **Generate the TLS 1.3 self-signed certificate** and note its SHA-256 fingerprint:

   ```bash
   sudo openburnbolt-ctl init-tls --config /etc/openburnbolt/server.toml
   ```

3. **Create the first administrator token** (one-time bootstrap via CLI):

   ```bash
   sudo -u openburnbolt openburnbolt-ctl create-token --config /etc/openburnbolt/server.toml --name "Desktop Admin" --role admin
   ```

   Copy the generated token (it is displayed only once).

4. **Enable and start the service:**

   ```bash
   sudo systemctl enable --now openburnbolt-server.service
   sudo systemctl status openburnbolt-server.service
   ```

   *(If you use a firewall such as `ufw`, allow port `8743/tcp` strictly from your local subnet.)*

---

## Authorizing New Computers & Managing Tokens (No SSH Needed)

Once your administrator computer is connected to OpenBurnBolt Desktop:

1. Click the **Authorized Devices** icon (users icon) in the top header bar (visible only to `admin` accounts).
2. Enter a friendly nickname for the new computer (e.g., `Living Room Laptop`), keep the role as **Standard user** (`operator`), and click **Generate token**.
3. Click **Copy token** (and optionally **Copy SHA-256** to compare the TLS certificate fingerprint).
4. On the new Ubuntu computer, open **OpenBurnBolt**:
   - On first launch, the **Server Connection** window opens automatically.
   - Enter the server LAN IP (port `8743`), click **Verify TLS** to confirm the SHA-256 fingerprint, paste the token, and click **Save & Connect**.
   - On all future launches, OpenBurnBolt connects automatically using the saved certificate pin and **GNOME Keyring**.
5. To revoke any computer at any time, open **Authorized Devices** on the administrator desktop and click **Revoke**. Revocation takes effect immediately (`HTTP 401`). The sole active administrator token is protected from accidental self-revocation (`HTTP 409 LAST_ADMIN_PROTECTED`).

---

## Local Demo & Development (No Physical Drive Required)

You can test the full server + GTK4 desktop workflow locally using the simulated optical drive:

```bash
git clone https://github.com/AlidesChimin/OpenBurnBolt.git
cd OpenBurnBolt
python3 -m venv --system-site-packages .venv
.venv/bin/pip install fastapi uvicorn httpx pydantic cryptography secretstorage pytest pytest-asyncio
.venv/bin/pytest -v
bash scripts/run_local_demo.sh
```

To build `.deb` packages and `SHA256SUMS` from source:

```bash
bash packaging/build_debs.sh
```

---

## Upgrading & Uninstalling

### Upgrade
Download the new `.deb` files, verify `SHA256SUMS`, and install over the existing packages (configuration in `/etc/openburnbolt/server.toml`, TLS certificates, and tokens are preserved):

```bash
# On the server:
sudo apt install ./openburnbolt-server_<VERSION>_all.deb
sudo systemctl restart openburnbolt-server.service

# On desktop clients:
sudo apt install ./openburnbolt-desktop_<VERSION>_all.deb
```

### Uninstall

```bash
# Remove server (use 'purge' to also remove /var/lib/openburnbolt and /etc/openburnbolt/tls):
sudo systemctl disable --now openburnbolt-server.service
sudo apt purge openburnbolt-server
sudo apt autoremove

# Remove desktop client:
sudo apt purge openburnbolt-desktop
rm -rf ~/.config/openburnbolt
```

---

## Known Limitations (v0.1.1)

- **Physical burning/erasing homologation pending:** Only physical DVD-ROM reading, extraction, ISO creation, and ejection have been validated on physical hardware; physical burning and RW erasing remain verified via automated `xorriso stdio:` tests only.
- **No pure-UDF support:** Discs formatted strictly as pure UDF without an ISO 9660 bridge are cleanly detected and rejected with an informative message rather than failing unpredictably.
- **Data discs only:** Audio CDs, Video DVD authoring, Blu-ray (`BD-R`/`BD-RE`), and multi-drive setups are outside the scope of v0.1.1.
- **Single-operation lock:** Only one client can run an optical operation at a time (`HTTP 409 DRIVE_BUSY`).
- **UI language:** Desktop UI strings are currently in Brazilian Portuguese (`pt_BR`), structured with `gettext` for future translations.

---

## Citation & Scientific Archiving

If you reference **OpenBurnBolt** in academic, technical, or institutional work, please cite the Zenodo archive (author: **Alides Baptista Chimin Junior**, ORCID [0000-0002-7436-390X](https://orcid.org/0000-0002-7436-390X), Universidade Estadual do Centro-Oeste — UNICENTRO):

- **Concept DOI (all versions):** [10.5281/zenodo.24737172](https://doi.org/10.5281/zenodo.24737172)
- **Version `0.1.1` DOI:** [10.5281/zenodo.24737173](https://doi.org/10.5281/zenodo.24737173)

Full ABNT (NBR 6023), BibTeX, and APA citation formats are provided in [docs/CITATION.md](docs/CITATION.md) and [`CITATION.cff`](CITATION.cff).

---

## Contributing & License

Contributions are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) before submitting pull requests or hardware compatibility reports.

OpenBurnBolt is Free Software released under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)**. See [LICENSE](LICENSE) for full terms.
