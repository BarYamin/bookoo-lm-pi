# Changelog

All notable changes to **BOOKOO ↔ Linea Mini Bridge for Raspberry Pi** (`bookoo-lm-pi`) are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **BrewByProxy migration prep (OTA & installer):** Forward-compatible dual-repo (`BarYamin/bookoo-lm-pi` + `BarYamin/BrewByProxy`, fail-closed) and dual-package (`bookoo-lm-pi_*.deb` + `brewbyproxy_*.deb`) support in `ota_updater.py` and `install-deb.sh` so existing Pis can 1-click OTA-migrate cleanly when the repository and package transition to `BrewByProxy`.

### Changed
- **Modularized BlueZ GATT layer, Web Portal JS & test suite:** Split `bluez_gatt.py` into `bluez_dbus.py` (D-Bus GATT/Advertising schema & payload builders) and `bluez_gatt.py` (`LineaMiniBluezServer`), split `src/bookoo_lm_pi/static/portal.js` into 5 focused fragments (`portal_core.js`, `portal_charts.js`, `portal_scale.js`, `portal_brew.js`, `portal_system.js`) concatenated cleanly at startup into `PORTAL_HTML`, and split the monolithic `tests/test_bridge.py` into 7 domain-focused test modules (`test_protocols_and_ble.py`, `test_bookoo_client.py`, `test_state_machine.py`, `test_shot_tracker.py`, `test_web_server.py`, `test_portal_auth.py`, `test_ota_and_firmware.py`).
- **Vendored `fast-sha256` (`v1.3.0`, Unlicense) for Web Portal auth (`auth.js`):** Replaced our custom pure-JS SHA-256/HMAC/PBKDF2 implementation with the audited, SHA-256-pinned `fast-sha256.min.js` (6.3 KB) fallback for plain LAN HTTP origins, while keeping native `window.crypto.subtle` PBKDF2 in Secure Contexts (HTTPS / `localhost`).
- **Generic multi-scale driver architecture (`scale_base.py`, `scale_registry.py`):** Refactored the BLE scale subsystem into reusable driver-agnostic primitives (`ScaleMeasurement`, `ScaleCapabilities`, `ScaleFlowEstimator`, `ScaleDriver`, `BaseScaleClient`) with a central driver registry (`SCALE_TYPE` / `--scale-type`, defaulting to `bookoo`). Rebuilt `BookooBleClient` as a clean subclass of `BaseScaleClient` (`BOOKOO_DRIVER`) with full backwards compatibility, and wired capability-driven UI/entity gating (`data-cap` in the Web Portal and capability-aware `available` checks across Home Assistant entities) so future third-party scales can plug in cleanly.

## [1.5.34] - 2026-12-26

### Added
- **Dedicated `Labs` tab (Web Portal):** Consolidated experimental features into a 5th top-level **`Labs`** tab (`Live` · `Scale` · `Brew` · `Labs` · `System`), housing **Brew-by-Time**, **Platter triple-tap gesture**, and **Touch Guard (`0x10`)**.
- **BOOKOO Mini `v1.5.1+` Touch Guard (`0x10` `touch_guard`):** Decodes the scale's live `touch_guard` state from byte `18` of the `03 0C` firmware packet, lets you toggle accidental short-hold protection from **Labs → Scale Labs** (`POST /api/bookoo/settings {"touch_guard": bool}`) and Home Assistant (`Touch guard (Experimental)` switch).

### Changed
- **Instant event-driven Live SSE whenever BOOKOO is connected:** Wired `WebPortalServer.notify_update()` directly to incoming BOOKOO BLE measurement notifications so `/api/events?live=1` pushes every 10 Hz reading within milliseconds of arrival (even outside active brews, e.g. while dosing or taring), and increased the non-SSE polling fallback (e.g. HA sidebar proxy) from `800 ms` to `150 ms` whenever the scale is connected.
- Two tests that need Linux-only kernel APIs (`AF_UNIX SOCK_SEQPACKET`, `select.epoll`) are skipped on non-Linux hosts.

### Fixed
- **Scale firmware up-to-date indicator:** Replaced the wrapping `"Up to date"` pill next to **Check** with a compact circular green **`✓`** indicator (and `white-space: nowrap` on version pills) so the firmware row stays crisp on narrow mobile screens.
- **Scale never reconnects after a link loss (BlueZ stale `Connected` state):** After a supervision timeout (e.g. the scale falls asleep) or a `bluetoothd` restart under a live link, BlueZ 5.66 can keep the scale's `Device1` marked `Connected`; every reconnect then fails with `failed to discover services, device disconnected`, forever. Before each connect the bridge now asks BlueZ whether it still claims a link the bridge does not hold and removes the stale device object (`Adapter1.RemoveDevice`; the bridge's own binding is kept). Because BlueZ can also keep the stale link internally while `Device1.Connected` already reads `false`, the first `failed to discover services` error removes the device object too (`bluez_recovery.py`).
- **Linea Mini cannot reconnect after a `bluetoothd` restart:** The LM GATT application and advertisement are registered once at startup and are silently dropped when `bluetoothd` restarts (crash, package upgrade, `systemctl restart bluetooth`). A watchdog follows the `org.bluez` bus-name owner; when a new `bluetoothd` appears the bridge shuts down cleanly and exits `75`, and systemd starts a fresh bridge (`bluez_watchdog.py`, `StartLimitIntervalSec=0`). A late `bluetoothd` at boot is not treated as a restart.
- **Installers:** `install.sh` and the `.deb` `postinst` restart `bluetoothd` only while the bridge is stopped (`install.sh` now does it after the venv install, keeping bridge downtime to seconds).

## [1.5.33] - 2026-12-25

### Added
- **Live 10 Hz Extraction Cockpit (Web Portal):** Switched the Web Portal to a persistent `Bookoo-HMAC`-signed SSE stream (`GET /api/events?live=1`, 10 Hz during active brews while keeping Home Assistant's `/api/events` stream lean), added a real-time **Target Dose** progress bar under the weight readout, and added live point-by-point **Weight & Flow SVG curve** rendering (`Live · Brewing` → `Live · Settling` → saved dial-in summary) with a dashed target-dose guide line.
- **BOOKOO Mini `v1.5.1+` Power-On Press Control (`0x27` `fast_startup`):** Auto-queries and lets you toggle **Long press** vs **Short press** power-on directly from the Web Portal **Scale** tab (`POST /api/bookoo/settings`) and Home Assistant (`Short-press power on` switch).

### Changed
- **Modularized Web Portal frontend (`src/bookoo_lm_pi/static/`):** Extracted the embedded HTML, CSS, and JS out of `web_server.py` into standalone `portal.html`, `portal.css`, `portal.js`, `unlock.html`, and `auth.js` package files (cutting `web_server.py` from ~3,590 lines to ~985 lines with zero new dependencies and 100% identical runtime output).

## [1.5.32] - 2026-12-25

### Added
- **BOOKOO Scale Firmware Update Notifications (Mini & Ultra):** Polls BOOKOO's official public version endpoints politely (every 6 hours or on demand, IPv4-first with ETag caching) and compares against the scale's reported `0xFF12` firmware version (persisted across disconnects/reboots). Displays an update banner with English release notes on the Web Portal **Scale** tab (next to **Release BOOKOO (5 min)** for safe updating in the official BOOKOO N app) and exposes a native read-only Home Assistant `update` entity (`Scale firmware`).

### Changed
- **Faster & cleaner BOOKOO BLE connection (`bookoo_client.py`):** Switched bound-scale discovery to event-driven `BleakScanner(detection_callback=...)` (connects the millisecond the scale advertises instead of waiting out the full 3 s scan window), suppressed aggressive 2-minute reconnect spam after intentional power-off (`HCI 0x15` / `SHUTDOWN`), wired up periodic `RESET_STANDBY(0x25)` keepalive every 60 s while the Linea Mini is connected & idle (Mini `v1.4.2+` / Ultra `v4.0.1+`), and skipped the redundant `GET_MODE_CONFIG(0x0F)` poll when Mini `v1.5.1+` already pushes `MODE_INFO` automatically.

### Security
- **Zero-plaintext Challenge-Response & Per-Request `Bookoo-HMAC` auth (Web Portal & Home Assistant):** Replaced plaintext `Authorization: Bearer` tokens and plaintext login/password-change payloads with single-use challenge-response (`GET /api/auth/challenge`) and replay-proof per-request `Bookoo-HMAC` request signing (`METHOD`, `PATH`, `±60 s` timestamp, single-use `nonce`, and `SHA-256(body)`). Browser sessions derive a per-session signing key locally (never sent over the wire) and restrict the `HttpOnly` cookie to the static HTML shell so stolen cookies cannot call `/api/*`. Plaintext `Bearer` and plaintext login are now rejected.

## [1.5.31] - 2026-12-25

### Changed
- **Updated BLE runtime dependencies:** Widened `bleak` (`>=0.22.0,<4.0`) and `dbus-fast` (`>=2.21.0,<6.0`) together (verified on Pi with `bleak 3.1.0` and `dbus-fast 5.2.0`; supersedes Dependabot #4 & #5), updated `.deb` `postinst` to run `pip install --upgrade --upgrade-strategy eager` so OTA upgrades refresh venv dependencies cleanly, and logged installed `bleak`/`dbus-fast` versions at startup.
- **GitHub Actions updated to Node 24:** Bumped `actions/checkout` (`v7.0.1`), `actions/setup-python` (`v7.1.0`), and `actions/upload-artifact` (`v7.0.2`) (Dependabot #1–#3).

## [1.5.30] - 2026-12-24

### Added
- **Home Assistant in-place Reconfigure & automatic Reauth:** Added `reconfigure` (`⋮ → Reconfigure`) and automatic `reauth` (triggered on HTTP `401`) flows to `custom_components/bookoo_lm_pi` so users can update the bridge URL or Portal Password in place without deleting/re-adding the integration or losing entity history.

## [1.5.29] - 2026-12-24

### Added
- **Opt-in Portal Access Lock (Web Portal & Home Assistant):** Set, update, or remove a portal password directly from **System → Portal Access Lock** (no current password needed on first setup; changing or removing requires the current password). Stores only a random-salted `PBKDF2-HMAC-SHA256` digest in root-only `0600` `/var/lib/bookoo-lm-pi/auth.json` (never plaintext), serves a clean dark-mode Unlock page when locked, mints `HttpOnly; SameSite=Strict` session cookies with per-IP brute-force backoff, and accepts `Authorization: Bearer` for Home Assistant (with an optional Portal Password field in the HACS setup flow).
- **Initial first-drop surge metric (`initial_surge_gps`):** Separately captures peak flow during the first `2.0 s` after 1st drop (e.g. Pre-Brew / initial 9-bar gush) in `ShotRecord`, CSV exports, Web Portal (`AVG / PEAK FLOW`), and Home Assistant sensor attributes & `bookoo-shot-card`.

### Changed
- **Steady-state `peak_flow_gps`:** Excludes the first `2.0 s` initial gush window after 1st drop (matching channeling detection) so `peak_flow_gps` reflects true mid/late extraction peak flow instead of being masked by the initial burst. The plotted curve remains unchanged so both phases stay visible.

### Security
- **Fail-closed SHA-256 OTA & installer verification:** Both in-app GitHub Releases OTA (`ota_updater.py`) and `install-deb.sh` now strictly validate HTTPS `github.com/<repo>/releases/download/` URLs and verify the release's `SHA256SUMS.txt` digest before installing.
- **Private OTA staging directory:** Moved OTA `.deb` staging out of world-writable `/tmp` into a `0700` root-owned `/var/lib/bookoo-lm-pi/ota/` directory with `0600` unique files and safe positional shell argument passing.
- **Web Portal CSRF & browser hardening:** Rejects cross-site/cross-origin `POST` requests (`Sec-Fetch-Site` / `Origin` checks while keeping same-origin UI and Home Assistant/API calls working), adds `CSP`, `X-Frame-Options: SAMEORIGIN`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`, and replaces `innerHTML` in shot history rendering with safe DOM nodes.
- **Systemd & supply-chain hardening:** Added `StateDirectoryMode=0700`, `PrivateTmp=yes`, `ProtectHome=yes`, `LockPersonality=yes`, and `RestrictRealtime=yes` to `bookoo-lm-bridge.service`; pinned GitHub Actions to commit SHAs with least-privilege permissions; added `SECURITY.md` and `.github/dependabot.yml`.

## [1.5.28] - 2026-12-23

### Changed
- **Skip redundant brew-start TARE:** When the Linea Mini sends `TARE` at paddle engagement and the BOOKOO is already fresh, stable (`|flow| < 0.05 g/s`), settled, and within `±0.05 g`, the bridge skips the redundant physical `BOOKOO TX TARE` write (avoiding an extra beep and ADC settling delay) while still ACKing the Linea Mini cleanly and preserving duplicate mid-shot tare suppression.
- **Shot history timestamps:** Every entry in the Web Portal shot history list (and the selected-shot **Valve Time / Recorded** stat tile) now displays both the **date and time** in your local timezone, with the full timestamp available on hover.

## [1.5.27] - 2026-12-22

### Added
- **Stable & Beta OTA release channels:** Switch between **Stable** (default, latest full releases) and **Beta** (experimental `-beta.N` prereleases) directly in **System → Software Update (OTA)**, via `--update-channel` / `UPDATE_CHANNEL`, or at install time with `CHANNEL=beta`. Switching back from Beta to Stable supports 1-click rollback.
- **Automated prerelease publishing:** Pushing tags with a hyphen (e.g. `v1.6.0-beta.1`) automatically publishes a GitHub Prerelease without affecting Stable users.

### Removed
- Removed all GitHub PAT / Actions-artifact OTA plumbing (`#ghToken`, `/api/ota/github/token`, `GITHUB_TOKEN`) in favor of 100% tokenless public GitHub Releases OTA.

## [1.5.26] - 2026-12-22

### Added
- **One-line installer (`install-deb.sh`):** Downloads the latest signed release `.deb` and verifies its SHA-256 checksum automatically (`curl -fsSL https://raw.githubusercontent.com/BarYamin/bookoo-lm-pi/main/install-deb.sh | sudo bash`).
- **Complete public README & Web Portal screenshots:** Full setup guide, feature overview, Home Assistant (HACS) integration docs, and 4-tab Web Portal screenshots (`Live`, `Scale`, `Brew & Bridge`, `System`).
- **Automated GitHub Releases workflow:** Builds and publishes `bookoo-lm-pi_<version>_all.deb` and `SHA256SUMS.txt` on every tagged release.

## [1.5.25] - 2026-12-21

### Fixed
- **Home Assistant SSE stability:** Switched the Pi `/api/events` stream to RFC-compliant HTTP/1.1 chunked transfer encoding and updated the HACS coordinator to use a direct `asyncio` TCP stream with cached IPv4 mDNS fallback, resolving 10-second SSE timeouts in Home Assistant Core.

[Unreleased]: https://github.com/BarYamin/bookoo-lm-pi/compare/v1.5.34...HEAD
[1.5.34]: https://github.com/BarYamin/bookoo-lm-pi/compare/v1.5.33...v1.5.34
[1.5.33]: https://github.com/BarYamin/bookoo-lm-pi/compare/v1.5.32...v1.5.33
[1.5.32]: https://github.com/BarYamin/bookoo-lm-pi/compare/v1.5.31...v1.5.32
[1.5.31]: https://github.com/BarYamin/bookoo-lm-pi/compare/v1.5.30...v1.5.31
[1.5.30]: https://github.com/BarYamin/bookoo-lm-pi/compare/v1.5.29...v1.5.30
[1.5.29]: https://github.com/BarYamin/bookoo-lm-pi/compare/v1.5.28...v1.5.29
[1.5.28]: https://github.com/BarYamin/bookoo-lm-pi/compare/v1.5.27...v1.5.28
[1.5.27]: https://github.com/BarYamin/bookoo-lm-pi/compare/v1.5.26...v1.5.27
[1.5.26]: https://github.com/BarYamin/bookoo-lm-pi/compare/v1.5.25...v1.5.26
[1.5.25]: https://github.com/BarYamin/bookoo-lm-pi/releases/tag/v1.5.25
