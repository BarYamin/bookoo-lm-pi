# BOOKOO ↔ Linea Mini Bridge for Raspberry Pi

[![CI](https://github.com/BarYamin/bookoo-lm-pi/actions/workflows/ci.yml/badge.svg)](https://github.com/BarYamin/bookoo-lm-pi/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)

> [!IMPORTANT]
> **Unofficial Community Project:** This is an independent, clean-room open-source interoperability project and is **not affiliated with, endorsed by, or supported by La Marzocco, Acaia, or BOOKOO**. All product names and trademarks belong to their respective owners.
>
> **Safety & Warranty:** Provided **"AS-IS"** under the MIT License without warranty of any kind. Never leave your espresso machine unattended while brewing — especially when using experimental features such as Brew-by-Time.

An always-on, headless Raspberry Pi Bluetooth Low Energy (BLE) bridge that connects a **BOOKOO Mini** or **BOOKOO Ultra** espresso scale directly to a **La Marzocco Linea Mini** Brew-by-Weight (BBW) gateway — complete with a built-in Web Portal, shot telemetry & dial-in analysis, platter gestures, and a native HACS Home Assistant integration.

```mermaid
flowchart LR
    BK["BOOKOO Mini / Ultra<br/>(BLE Scale, 10 Hz)"] <-->|"BLE Central<br/>Weight, Tare, Timer, 0xFF12"| PI["Raspberry Pi Zero 2 W<br/>bookoo-lm-pi (BlueZ)<br/>Static Public MAC"]
    PI <-->|"BLE Peripheral (LMZ-BOOKOO)<br/>20 Hz Direct-FD · 0x26 BBW"| LM["La Marzocco Linea Mini<br/>Brew-by-Weight Gateway"]
    PI <-->|"HTTP :80"| WEB["5-Tab Web Portal<br/>http://bookoo-bridge.local"]
    PI -->|"Local-Push SSE<br/>/api/events"| HA["Home Assistant (HACS)<br/>Entities · Shot Card · Events"]
```

---

## Web Portal Preview

Served directly from the Raspberry Pi at **`http://bookoo-bridge.local`** (zero cloud dependencies, mobile-first dark UI):

| Live Extraction & Dial-In | Scale Pairing & `0xFF12` Controls |
| :---: | :---: |
| ![Live tab](docs/screenshots/portal-live.png) | ![Scale tab](docs/screenshots/portal-scale.png) |
| **Brew Automations & Brew-by-Time** | **OTA Updates, Access Lock, Diagnostics & Logs** |
| ![Brew & Bridge tab](docs/screenshots/portal-brew.png) | ![System tab](docs/screenshots/portal-system.png) |

---

## Key Features

### La Marzocco Brew-by-Weight (BBW) Relay
- **Permanent Static Public BLE MAC:** Unlike non-rooted phones that rotate their BLE MAC every ~15 minutes, Linux BlueZ advertises the Pi's hardware public MAC permanently (`Privacy = off`). Pair **`LMZ-BOOKOO`** once in the La Marzocco app and your Linea Mini **auto-reconnects every morning out of standby**.
- **Low-Latency 20 Hz Streaming:** Uses BlueZ `AcquireNotify` direct `SOCK_SEQPACKET` sockets (zero D-Bus per-packet overhead) to relay live weight at the Linea Mini's requested **20 Hz (50 ms)** cadence.
- **Full Command Relay & Hardening:** Forwards Linea Mini **Tare** and **Timer Start / Stop / Reset** to the BOOKOO, skips redundant brew-start `TARE` writes when the scale is already stable at `±0.05 g` (zero extra beep or ADC settle delay after cup-settle auto-tare), suppresses duplicate mid-shot `TARE`/`START` retries, automatically resets the timer after short empty flushes, and stops fake ACKs if the physical scale drops offline.
- **Smart Standby or 0.00 g Keepalive:** Choose whether the Pi keeps the Linea Mini connected with `0.00 g` keepalive while the scale is off (instant wake) or enters Smart Standby (only advertises while the BOOKOO is on).
- **Resilient BLE Recovery & Watchdog:** Includes direct-connect BLE fallback when discovery scans miss the scale, automatic **BlueZ stale-link recovery** (clears stuck `Connected` device objects after supervision timeouts), a **`bluetoothd` restart watchdog** that cleanly restarts the bridge so GATT services and advertising re-register automatically, and an HCI BLE disconnect reason monitor (logs exact codes such as `0x08` Supervision Timeout or `0x13` Remote User Terminated).

### 5-Tab Web Portal (`http://bookoo-bridge.local`)
Zero external dependencies — served directly from the Pi in a mobile-friendly dark UI:
- **`Live` tab:** Event-driven **10 Hz SSE Extraction Cockpit** (`/api/events?live=1`, pushing every scale reading within milliseconds whenever the scale is connected — while dosing, taring, or brewing) with large weight, flow rate (`g/s`), shot timer, battery %, live **Target Dose progress bar**, point-by-point **Weight & Flow SVG curve** while brewing (`Live · Brewing` → `Live · Settling`), quick **Tare / Tare + Start / Power Off** buttons, connection status badges, and the **Last Shot & Dial-In** interactive card.
- **`Scale` tab:** **Scan BOOKOO** & pair/forget, **Scale Firmware Update** status (compact green `✓` when up to date, or update banner with release notes from BOOKOO's official Mini & Ultra endpoints), **Release BOOKOO (5 min)** (temporarily pauses bridge reconnect so you can update safely in the official BOOKOO N app), and full `0xFF12` scale controls.
- **`Brew & Bridge` tab:** Brew automations, bridge advertised name (`LMZ-BOOKOO`), static MAC readout, **Pairing / Test Mode (3m)**, and Keepalive/Smart Standby toggle.
- **`Labs` tab:** Dedicated home for experimental features — **Brew-by-Time (BBT)**, **Platter triple-tap gesture**, and **Touch Guard (`0x10`)** on Mini `v1.5.1+`.
- **`System` tab:** 1-click SHA-256 verified GitHub OTA updates (**Stable** / **Beta**), optional **Portal Access Lock** (salted PBKDF2-SHA256 password protection for shared Wi-Fi), scrubbed JSON **Diagnostics Export**, verbose BLE packet logging toggle, and live scrolling log viewer.

### Shot Tracker & Dial-In Coach
- Automatically records every real espresso pull (`>= 5 g`), ignoring empty group flushes.
- Measures **final yield**, **valve-cut weight + drip tail**, **1st-drop time**, **extraction time**, **average & steady peak flow**, **initial first-drop surge**, and **target dose error** (when the Linea Mini reports an active Dose target).
- Interactive zoomable/hoverable **Weight + Flow SVG curve**, automatic **channeling detection**, and dial-in classification (**Balanced**, **Fast**, **Slow**, **Choked**, **Channeling**).
- Stores recent shot history on disk with local **date & time timestamps** on every entry and exports all shots to **CSV** (including `initial_surge_gps`, or renders the latest curve at `/api/shots/latest.svg`).

### Deep BOOKOO Scale Control (`0xFF12`)
- **BBW Auto-Guard:** Automatically switches your BOOKOO into BBW-compatible **Timing** mode on connect (and ensures Timing mode is enabled in the scale's mode list) so BBW never silently fails because the scale was left in Auto/Weight mode.
- **Mode Switcher & Visibility Manager:** Read current mode, switch modes remotely, and enable/disable visible modes on both **BOOKOO Mini** and **BOOKOO Ultra**.
- **Hardware Settings:** Flow smoothing toggle (turn OFF for lowest BBW lag), buzzer volume (`0–5` on Mini, `0–3` on Ultra FW `>= 4.0.0`), auto-standby timeout (`5–30 min`), **power-on press** (`Long press` / `Short press` via `0x27` on Mini `v1.5.1+`), **Touch Guard** (`0x10` on Mini `v1.5.1+`, blocks accidental short-hold mode switch/power-off), and remote power-off (`0x15`, with legacy `0x11` fallback for Mini v1.4.2).
- **Scale Firmware Update Alerts (Mini & Ultra):** Decodes your scale's `0xFF12` firmware version (persisted across disconnects/reboots), politely checks BOOKOO's official public version endpoints, shows an update banner with English release notes in the **Scale** tab right above **Release BOOKOO (5 min)**, and exposes a native Home Assistant `update` entity.
- **Fast & Quiet BLE Connection:** Event-driven `BleakScanner` discovery connects the millisecond your scale powers on, suppresses reconnect spam after intentional `0x15` power-off, and sends periodic `0x25` standby keepalives while your Linea Mini is awake and idle.
- **BOOKOO Ultra Identification & Settings:** Detects Ultra hardware/firmware and exposes weight limit, body color, and auto-stop timing controls.

### Brew Automations & Platter Gestures
- **Auto-Tare When Glass Settles:** Places a glass/cup (`>= 35 g`) on the scale and waits `0.8 s` for stability, then automatically sends `TARE` so your cup is pre-tared before BBW begins. Rejects finger taps, bean doses (`< 35 g`), cup lifts, and finished espresso shots (strictly paused during brewing + 3 s cooldown).
- **Platter Triple-Tap Gesture:** Three crisp taps on the scale platter (`>= 15 g` sharp pulses returning to baseline in `<= 0.65 s`) play a **2-beep confirmation chime** on the BOOKOO and emit a `triple_tap` event to Home Assistant — ideal for putting your Linea Mini into standby and powering off the scale without touching your phone. Strictly paused during shots and for 3 s after valve close/tare.
- **Auto Power-Off on Linea Mini Standby:** Automatically powers off the BOOKOO scale ~5 s after the Linea Mini enters standby (`STOP_STREAM`).
- **BBW / BBT Ready Chime:** Plays 1 short beep on the BOOKOO when BBW is armed and ready (or 2 beeps when Experimental Brew-by-Time is armed).
- **Start Scale Timer on 1st Drop:** Optionally holds the BOOKOO timer at `0.0 s` until the first drop hits a configurable threshold (`0.1–2.0 g`), instead of starting at valve open.
- **Experimental Brew-by-Time (BBT):** After recording at least 3 real BBW shots, learns your machine's drip-tail and lead-time profile to stream a reference-shaped synthetic weight curve that closes the Linea Mini valve right at your target brew time (`5–60 s`, counted from valve open or 1st drop) while landing on your active Dose target.

### Native Home Assistant Integration (HACS)
- Included directly in `custom_components/bookoo_lm_pi/` (HACS-compatible).
- Real-time **local-push SSE** (`/api/events`) with automatic IPv4 mDNS fallback.
- Exposes sensors, binary sensors, switches, select, numbers, buttons, an `event` entity (`Scale tap` → `triple_tap`), an SVG `image` entity (`Last shot curve`), a read-only `update` entity (`Scale firmware`), and a built-in interactive Lovelace `bookoo-shot-card`.

---

## Prerequisites & Compatibility

| Component | Requirement / Notes |
|---|---|
| **Raspberry Pi** | **Raspberry Pi Zero 2 W** (recommended), Pi 3B+, Pi 4, or Pi 5 with built-in Bluetooth (or Linux USB BLE dongle) |
| **OS** | Raspberry Pi OS Lite 64-bit (Bookworm or newer; 32-bit `armhf` also works) |
| **Storage & Power** | 8 GB+ microSD card + reliable 5V 1.5A–2.5A power supply placed within ~2–3 m of your Linea Mini |
| **Network** | **2.4 GHz Wi-Fi** (note: Pi Zero 2 W does not support 5 GHz Wi-Fi) |
| **Scale** | **BOOKOO Mini** (firmware v1.4.2+; v1.4.3+ recommended for `0x15` shutdown & `0xFF12` mode telemetry) or **BOOKOO Ultra** |
| **Espresso Machine** | **La Marzocco Linea Mini** (connected / BBW-capable firmware paired via the official La Marzocco app) |
| **Home Assistant** *(optional)* | Any modern Home Assistant instance on the same LAN (for HACS integration, Lovelace shot card, and triple-tap automations) |

---

## Step 1: Flash Raspberry Pi OS Lite (Headless)

1. Download and open **[Raspberry Pi Imager](https://www.raspberrypi.com/software/)**.
2. **Choose Device:** `Raspberry Pi Zero 2 W` (or your Pi model).
3. **Choose OS:** **Raspberry Pi OS (other)** → **Raspberry Pi OS Lite (64-bit)**.
4. **Choose Storage:** Select your microSD card.
5. Click **Next** → **Edit Settings**:
   - **General:**
     - **Hostname:** `bookoo-bridge` *(reachable at `http://bookoo-bridge.local`)*
     - **Username & password:** e.g. `pi`
     - **Wireless LAN:** Enter your **2.4 GHz** SSID, password, and country code
   - **Services:**
     - Enable **SSH** (password or public key)
6. Save and flash the card, then eject safely.

---

## Step 2: First Boot & SSH

1. Insert the microSD card into the Pi and connect power to the **PWR IN** port.
2. Wait **~60–90 seconds** for first boot and Wi-Fi connection.
3. SSH into the Pi:
   ```bash
   ssh pi@bookoo-bridge.local
   ```
   *(If `.local` mDNS does not resolve on your network, check your router's DHCP table for `bookoo-bridge` and use `ssh pi@<PI_IP_ADDRESS>`.)*

---

## Step 3: Install the Bridge

### Option A: One-Command Install From GitHub Releases (Recommended)

Downloads, SHA-256 verifies, and installs the latest pre-built `.deb` package (works on both `arm64` and `armhf`, no GitHub account required):

```bash
curl -fsSL https://raw.githubusercontent.com/BarYamin/bookoo-lm-pi/main/install-deb.sh | sudo bash
```

*(Prefer to inspect the script first? Review [`install-deb.sh`](install-deb.sh) before running. To install the latest **Beta (Experimental)** prerelease instead of Stable, run `CHANNEL=beta curl -fsSL https://raw.githubusercontent.com/BarYamin/bookoo-lm-pi/main/install-deb.sh | sudo -E bash`, or pin a specific release with `VERSION=v1.5.27`.)*

### Option B: Install From Source

```bash
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/BarYamin/bookoo-lm-pi.git
cd bookoo-lm-pi
sudo ./install.sh
```

**What installation configures automatically:**
- Installs `bluez`, `python3`, `python3-venv`, and `python3-pip`
- Configures `/etc/bluetooth/main.conf` (`Privacy = off`, `FastConnectable = true`, `ControllerMode = le`) and disables conflicting BlueZ audio/media plugins so the Pi advertises a clean permanent static public BLE MAC
- Creates an isolated virtualenv at `/opt/bookoo-lm-pi/.venv` with `bleak` and `dbus-fast`
- Enables and starts `bookoo-lm-bridge.service`

Verify the service is running:
```bash
sudo journalctl -u bookoo-lm-bridge -f
```
You should see:
```text
Registered Lunar 2021 GATT services on /org/bluez/hci0 (Static Public MAC: XX:XX:XX:XX:XX:XX)
Advertising 'LMZ-BOOKOO' (...) — ready for Linea Mini
Web portal listening on http://0.0.0.0:80
```
Press `Ctrl+C` to exit logs.

---

## Step 4: Pair `LMZ-BOOKOO` With Your Linea Mini (One-Time)

1. Place the Pi within ~2–3 m of your Linea Mini and wake the machine from standby.
2. Open **`http://bookoo-bridge.local`** (or `http://<PI_IP_ADDRESS>`).
   - If you enabled Smart Standby, go to **Brew & Bridge → Pairing / Test Mode (3m)** so `LMZ-BOOKOO` advertises during pairing.
3. Open the official **La Marzocco** app → **Coffee Station** → **Add / Pair Scale**.
4. Select **`LMZ-BOOKOO`** and complete pairing.
5. Enable **Brew-by-Weight** and configure your target dose (e.g. `36.0 g` on Dose 1 or Dose 2).

---

## Step 5: Pair Your BOOKOO Scale (One-Time)

1. Turn your **BOOKOO Mini / Ultra** ON near the Pi.
2. Open **`http://bookoo-bridge.local`** → **Scale** tab → click **Scan BOOKOO**.
3. Pick your BOOKOO scale from the dropdown and click **Pair Scale**.
   - Its MAC address is saved to `/var/lib/bookoo-lm-pi/state.json` and the Pi will reconnect automatically whenever you turn the scale on.
   - With **BBW Auto-Guard** enabled (default), the bridge automatically ensures the scale is in BBW-compatible **Timing** mode whenever it connects.
   - For lowest BBW lag, turn **Flow rate smoothing OFF** in the **Scale** tab.

---

## Step 6: Daily Routine

1. Wake your **Linea Mini** out of standby → it automatically reconnects to `LMZ-BOOKOO`.
2. Turn on your **BOOKOO** scale → the Pi connects within seconds and chimes once when BBW is ready.
3. Set down your espresso glass → **Auto-Tare** settles and zeros the scale to `0.0 g` automatically.
4. Pull the brew paddle → the Mini runs Brew-by-Weight, stops at your target dose, and the bridge logs your extraction curve & dial-in hints.
5. When done, put the machine in standby (or **triple-tap the scale platter** with Home Assistant configured) → the machine enters standby and the BOOKOO powers off automatically.

---

## Home Assistant Integration (HACS)

This repository includes a native local-push Home Assistant integration (`custom_components/bookoo_lm_pi`) with an interactive Lovelace shot card.

### Install via HACS
1. In Home Assistant, open **HACS → ⋮ (top-right) → Custom repositories**.
2. Add `https://github.com/BarYamin/bookoo-lm-pi` with category **Integration**.
3. Install **BOOKOO LM Bridge** and **restart Home Assistant**.
4. Go to **Settings → Devices & Services → Add Integration** → search **BOOKOO LM Bridge**.
5. Enter your bridge URL (e.g. `http://bookoo-bridge.local` or `http://<PI_IP_ADDRESS>`).
   - **Portal Password (optional):** Leave blank unless you enabled **Portal Access Lock** on the Pi (in which case enter the same password — Home Assistant authenticates via zero-plaintext challenge-response & per-request `Bookoo-HMAC` signatures on REST & SSE calls, never sending the password over the network).
   - *(If you enable or change the portal password after already setting up Home Assistant, HA automatically prompts you to re-authenticate — or click **⋮ → Reconfigure** on the **BOOKOO LM Bridge** integration to update the password in place without losing any entities, history, or dashboard cards.)*

### Exposed Entities
- **Sensors:** `Weight`, `Flow rate`, `Shot timer`, `Scale battery`, `Scale mode`, `Scale firmware`, `Bridge version`, `Advertise name`, `Last shot yield`, `Last shot time`, `Last shot diagnosis`, `Brew-by-Time readiness (Experimental)`.
- **Binary Sensors:** `BOOKOO scale connected`, `Linea Mini connected`, `Brew-by-Weight streaming`, `Shot timer running`, `BLE advertising`, `Scale released for official app`, `Scale BBW mode ready`.
- **Switches:** `Flow smoothing`, `Short-press power on`, `Touch guard (Experimental)`, `Release scale (5 min)`, `Start timer on 1st drop`, `BBW Auto-Guard`, `Platter tap gestures`, `Auto-tare on glass settled`, `Brew-by-Time (Experimental)`, `Brew-by-Time from 1st drop (Experimental)`.
- **Select / Numbers / Buttons:** `Scale mode control`, `Buzzer volume`, `Auto-standby timeout`, `1st-drop timer threshold`, `Brew-by-Time target`, `Tare scale`, `Tare + Start timer`, `Power off scale`.
- **Event, Image & Update:** `Scale tap` (`event_type: triple_tap`), `Last shot curve` (SVG), and `Scale firmware` (read-only firmware update notifications + release notes).

### Interactive Shot Card (Lovelace)
The integration automatically registers the `bookoo-shot-card` frontend module. Add a Manual card to any dashboard:

```yaml
type: custom:bookoo-shot-card
yield_entity: sensor.bookoo_lm_bridge_lmz_bookoo_last_shot_yield
diagnosis_entity: sensor.bookoo_lm_bridge_lmz_bookoo_last_shot_diagnosis
```
*(Replace entity IDs with your device's exact entity IDs.)*

### Example Automation: Platter Triple-Tap → Machine Standby + Scale Power Off
Combine the `Scale tap` event entity with your Home Assistant La Marzocco integration:

```yaml
alias: "BOOKOO Triple-Tap: Machine Standby & Scale Power Off"
description: Puts the Linea Mini into standby and powers off the BOOKOO scale on platter triple-tap.
mode: single
triggers:
  - trigger: state
    entity_id: event.bookoo_lm_bridge_lmz_bookoo_scale_tap
    not_from:
      - unavailable
    not_to:
      - unknown
      - unavailable
conditions:
  - condition: template
    value_template: "{{ trigger.to_state.attributes.get('event_type') == 'triple_tap' }}"
actions:
  - action: switch.turn_off
    target:
      entity_id: switch.linea_mini
  - delay:
      seconds: 1
  - if:
      - condition: state
        entity_id: binary_sensor.bookoo_lm_bridge_lmz_bookoo_bookoo_scale_connected
        state: "on"
    then:
      - action: button.press
        target:
          entity_id: button.bookoo_lm_bridge_lmz_bookoo_power_off_scale
```

---

## Configuration, OTA Updates & Maintenance

### Environment Config (`/etc/default/bookoo-lm-pi`)
Edit and restart with `sudo systemctl restart bookoo-lm-bridge`:

| Variable | Default | Description |
|---|---|---|
| `ADVERTISE_NAME` | `LMZ-BOOKOO` | Advertised BLE name (max 20 chars; can also be changed in the portal) |
| `ADAPTER` | `hci0` | BlueZ HCI adapter |
| `BOOKOO_MAC` | *(empty)* | Optional pinned BOOKOO MAC (leave empty to pair via Web Portal) |
| `WEB_PORT` | `80` | Web Portal HTTP port (`0` to disable; auto-falls back to `8080` if busy) |
| `KEEPALIVE_WHEN_OFF` | `true` | `true` = 0.00 g keepalive; `false` = Smart Standby |
| `GITHUB_REPO` | `BarYamin/bookoo-lm-pi` | GitHub repo checked for 1-click Releases OTA updates |
| `UPDATE_CHANNEL` | `stable` | OTA release channel: `stable` (recommended) or `beta` (includes experimental prereleases) |
| `BLE_DEBUG` | `false` | Log raw BLE RX/TX & `0x26` hex frames |
| `LOG_LEVEL` | `INFO` | Set `DEBUG` for detailed diagnostics |

### 1-Click OTA Updates & Release Channels (Web Portal → `System` Tab)
- **Stable Channel (default):** Automatically checks public GitHub Releases every 15 minutes (or click **Check Latest**). When a newer stable `.deb` release is available, click **Pull & Install** — the bridge verifies the release's `SHA256SUMS.txt` checksum (fail-closed), stages the `.deb` inside root-only `0700` `/var/lib/bookoo-lm-pi/ota/`, validates it via `dpkg-deb`, and upgrades safely in a detached `systemd-run` unit.
- **Beta (Experimental) Channel:** Switch **Release channel** to **Beta** in the **System** tab to opt into `-beta.N` prereleases without affecting stable users. Switching back to **Stable** lets you return to the latest stable release in one click.

### Useful Commands
```bash
# Service status & live logs
sudo systemctl status bookoo-lm-bridge
sudo journalctl -u bookoo-lm-bridge -f

# Upgrade manually with a .deb (preserves /etc/default/bookoo-lm-pi & saved state)
sudo apt-get install -y /tmp/bookoo-lm-pi.deb

# Uninstall (use `purge` to also delete saved BOOKOO pairing & config)
sudo apt-get remove -y bookoo-lm-pi
# sudo apt-get purge -y bookoo-lm-pi
```

---

## Security & Optional Password Protection

`bookoo-lm-pi` is built for trusted private home LANs — **never port-forward or expose port `80` directly to the public internet** (see [SECURITY.md](SECURITY.md)).

### Portal Access Lock (Optional — For Shared / Office Wi-Fi)
By default, the Web Portal requires no login for zero-friction home use. If other people share your Wi-Fi network, you can lock it directly from the browser:

1. Open **`http://bookoo-bridge.local`** → **System** tab → **Portal Access Lock**.
2. **Enable Lock:** Enter a new password (min 4 characters) and confirm — your current browser stays signed in automatically while other devices see a dark-mode **Unlock Portal** screen and `/api/*` + `/api/events` SSE return `401 Unauthorized`.
3. **Update or Remove Lock:** Enter your **Current password** to change the password (revokes all other sessions) or remove the lock completely.
4. **Home Assistant & API clients:** Enter the same password in the optional **Portal Password** field when adding the HACS integration — Home Assistant derives the `PBKDF2-HMAC-SHA256` key locally from `GET /api/auth/challenge` and signs every request with `Authorization: Bookoo-HMAC` (timestamp + single-use nonce + body hash; plaintext `Bearer` is rejected).
5. **Forgot your password?** Reset it cleanly over SSH:
   ```bash
   sudo rm -f /var/lib/bookoo-lm-pi/auth.json && sudo systemctl restart bookoo-lm-bridge
   ```

### Built-In Hardening
- **Zero plaintext passwords at rest or on the wire:** Only a random 16-byte salt + `PBKDF2-HMAC-SHA256` (`100,000` iterations) digest is written to root-only `0600` `/var/lib/bookoo-lm-pi/auth.json`. Both the Web Portal (via zero-dep challenge-response) and Home Assistant never transmit the plaintext password — not even during login or password rotation.
- **Per-request `Bookoo-HMAC` & replay protection:** Every `/api/*` and `/api/events` request is signed with a `±60 s` timestamp, single-use random nonce (rejected on replay), and `SHA-256` body hash. Browser sessions derive a per-session signing key locally (never sent over HTTP) and restrict the `HttpOnly; SameSite=Strict` cookie to the static HTML shell so stealing the cookie alone cannot call `/api/*`. Per-IP brute-force backoff enforces a 60 s cooldown after 5 failed attempts.
- **CSRF & browser headers:** All mutating `POST` requests enforce `Sec-Fetch-Site` / `Origin` validation (blocking malicious public websites from triggering bridge actions over LAN), with `CSP`, `X-Frame-Options: SAMEORIGIN`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`.
- **Fail-closed SHA-256 OTA & installer:** Both `install-deb.sh` and in-app OTA strictly verify `https://github.com/BarYamin/bookoo-lm-pi/releases/download/` URLs and `SHA256SUMS.txt` digests before installing.

---

## Troubleshooting

- **La Marzocco app does not see `LMZ-BOOKOO`:**
  - Verify `sudo systemctl status bluetooth bookoo-lm-bridge` and `bluetoothctl show` (`Powered: yes`).
  - Advertising pauses while the Linea Mini is already connected — put the machine in standby or disconnect it to pair again.
  - If using Smart Standby, click **Pairing / Test Mode (3m)** in the **Brew & Bridge** tab.
- **La Marzocco app says "Location update required" / "Command failed" right after pairing:**
  - Temporarily place the Pi right next to the Linea Mini drip tray for the 10-second RSSI calibration, ensure **Keepalive** or **Pairing / Test Mode (3m)** is ON, and tap the orange scale card in the LM app. Once calibrated (green), move the Pi back to its normal spot.
- **BOOKOO connects slowly or drops mid-shot:**
  - Place the Pi within ~2–3 m of the drip tray and avoid tucking it directly behind the stainless steel boiler (metal panels attenuate 2.4 GHz BLE).
  - Download a scrubbed **Diagnostics JSON** bundle from **System → Diagnostics Export** — it includes recent HCI disconnect reason codes (e.g. `0x08` Supervision Timeout indicates RF interference/range).
- **Linea Mini does not reconnect after standby:**
  - Confirm `Privacy = off` in `/etc/bluetooth/main.conf` and verify `bluetoothctl show` reports the same `Controller` MAC before and after reboot.
- **`http://bookoo-bridge.local` does not open:**
  - Some routers/Android devices block `.local` mDNS. Use your Pi's LAN IP (`http://<PI_IP_ADDRESS>`) directly (and reserve a static DHCP lease for the Pi in your router).

---

## Documentation & License

- **Release history:** [CHANGELOG.md](CHANGELOG.md)
- **Security policy:** [SECURITY.md](SECURITY.md)
- **License:** Released under the [MIT License](LICENSE).
