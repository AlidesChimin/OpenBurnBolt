# Changelog

All notable changes to **OpenBurnBolt** are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.1] - 2026-12-02

### Added
- **Project identity & visual brand (`OpenBurnBolt`):** Adopted the original name **OpenBurnBolt** (*"Burn discs, not your computer."* / *"Queime discos, não seu computador."*) with a custom classic-FOSS SVG icon depicting a lightning bolt traveling through a network connection to strike a CD/DVD inside a Linux server (`assets/logo.svg`).
- **In-app Authorized Devices management (`admin` role):** Administrators can generate new per-computer access tokens with friendly nicknames and roles (`operator` / `admin`), copy newly generated tokens (one-time reveal) and the server TLS SHA-256 fingerprint, view last-seen status, and revoke authorizations directly from OpenBurnBolt Desktop without SSH access to the server.
- **Last-admin lockout protection:** `DELETE /api/v1/admin/tokens/{client_id}` returns `HTTP 409 (LAST_ADMIN_PROTECTED)` if the sole active administrator attempts to revoke their own token.
- **Simplified first-run client onboarding:** OpenBurnBolt Desktop automatically opens the guided server connection dialog (`host/port` -> `Verify TLS` -> paste token -> `Save & Connect`) when unconfigured, reconnecting automatically via GNOME Keyring on subsequent launches and reacting immediately to token revocation (`HTTP 401`).
- **Caller identity in `/api/v1/status`:** Added `client_id`, `client_name`, and `client_role` fields to `StatusSummaryResponse` for role-aware UI controls.
- **Public release & scientific archiving metadata:** Added bilingual documentation (`README.md`, `README.pt-BR.md`), sanitized GUI screenshots, `CITATION.cff`, `.zenodo.json`, `docs/CITATION.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, and `SHA256SUMS` verification output in `packaging/build_debs.sh`.

### Changed
- Generalized host free-space reserve configuration (`min_free_reserve_bytes`, error code `HOST_RESERVE_PROTECTED`) and simulated drive identifiers for clean public distribution while preserving backward compatibility with existing configuration files.
- Updated DEB packaging (`openburnbolt-server_0.1.1_all.deb` and `openburnbolt-desktop_0.1.1_all.deb`) with consistent version `0.1.1`, maintainer/homepage metadata, documentation files, systemd service `openburnbolt-server.service`, CLI commands (`openburnbolt-server`, `openburnbolt-ctl`, `openburnbolt-desktop`), and SHA-256 checksums.

### Validation Status (0.1.1)
- **Automated tests:** 14/14 passing (TLS 1.3 enforcement, pre-credential certificate pinning, RBAC/token management, 3-client concurrency lock & privacy isolation, storage quota/reserve live cutoff, crash recovery `indeterminate` state, real GNU `xorriso` `stdio:` burn/verify/extract/blank, pure-UDF rejection, GTK4/Libadwaita UI).
- **Physical hardware (validated):** Optical drive detection, empty-tray handling, physical DVD-ROM reading, file listing, file extraction, ISO image creation, integrity check, LAN transfer, and remote tray ejection.
- **Physical hardware (pending homologation):** Physical CD/DVD burning, rewritable media erasing/formatting, and post-burn physical media verification.

## [0.1.0] - 2026-12-01

### Added
- Initial functional prototype of the remote optical drive server (Python 3, FastAPI, Uvicorn with strict TLS 1.3, SQLite WAL, GNU `xorriso` backend, and simulated drive backend) and native Ubuntu GTK4/Libadwaita desktop client.
- Streaming file/ISO uploads with SHA-256 integrity checks, live `statvfs` quota and host free-space reserve protection, explicit confirmation tokens (`tray_change_epoch` + `media_state_token`) for destructive rewritable operations, crash recovery (`indeterminate` + mandatory reinspection), and native Debian/Ubuntu `.deb` packaging.
