# Contributing to OpenBurnBolt

Contributions, bug reports, hardware compatibility reports, and translations are welcome!

## Guidelines

1. **Keep it lean and native:** OpenBurnBolt prioritizes minimal code, native Linux/Ubuntu APT dependencies, and negligible idle resource usage. Avoid introducing heavy runtime dependencies (such as Docker, external database servers, or message brokers).
2. **Preserve security boundaries:**
   - Never run `openburnbolt-server` as `root` or invoke shell commands with `shell=True`.
   - Maintain strict TLS 1.3 enforcement and pre-credential SHA-256 certificate pinning.
   - Require explicit user confirmation bound to current media state (`tray_change_epoch` + `media_state_token`) before any destructive erase/overwrite operation.
   - Never auto-restart interrupted physical optical operations after a crash or reboot (`indeterminate` state + manual reinspection).
3. **Privacy and sanitization:** Never commit real LAN IP addresses, certificates, private keys, tokens, or personal hardware serial numbers.
4. **Testing:** Run the automated test suite before opening a pull request:
   ```bash
   pytest -v
   ```
5. **Hardware reports:** If you test physical CD/DVD burning, erasing, or reading on additional Linux optical drives, please open an issue describing your Ubuntu/Linux version, `xorriso` version, drive model, media type, and observed behavior.

## License

By contributing to OpenBurnBolt, you agree that your contributions will be licensed under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)**, as stated in [LICENSE](LICENSE).
