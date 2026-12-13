# BOOKOO ↔ Linea Mini Bridge for Raspberry Pi Zero 2 W

> [!IMPORTANT]
> **Unofficial Community Project:** This is an independent, clean-room open-source interoperability project and is **not affiliated with, endorsed by, or supported by La Marzocco, Acaia, or BOOKOO**. All product names and trademarks belong to their respective owners.
>
> **Safety & Warranty:** Provided **"AS-IS"** under the MIT License without warranty of any kind. Never leave your espresso machine unattended while brewing — especially when testing experimental modes such as Brew-by-Time.

An always-on, headless Raspberry Pi Zero 2 W BLE bridge that connects a **BOOKOO Mini / Ultra** scale to a **La Marzocco Linea Mini** Brew-by-Weight (BBW) gateway.

### Why a Raspberry Pi Zero 2 W?
- **Permanent Static Public BLE MAC:** Unlike non-rooted Android/iOS phones that rotate their BLE MAC every ~15 minutes, Linux BlueZ advertises the Pi's hardware public MAC permanently (`Privacy = off`). Pair **`LMZ-BOOKOO`** once in the La Marzocco app and your Linea Mini will **auto-reconnect every morning out of standby**.
- **Full BBW Relay:** Relays live BOOKOO weight at up to **20 Hz**, forwards Linea Mini **Auto-Tare** and **Timer Start / Stop / Reset** directly to the BOOKOO, and pauses weight notifications whenever the BOOKOO is turned off or stale (`>1.5 s`).
- **Built-in Web Portal (`http://bookoo-bridge.local`):** Lightweight dark-mode dashboard served directly from the Pi — live weight, flow rate, shot timer, connection badges, one-tap BOOKOO scan/bind/tare, static BLE MAC display, editable advertised name, and live event log.
- **Plug & Forget:** Runs as a lightweight `systemd` service (`bookoo-lm-bridge.service`), auto-starts on boot, and auto-binds your BOOKOO scale the first time you turn it on.

---

## What You Need
- **Raspberry Pi Zero 2 W** (built-in Wi-Fi + Bluetooth 4.2 BLE)
- **microSD card** (8 GB or larger) + microSD card reader
- **5V micro-USB power supply** (at least 1.5A–2.5A) placed within ~2–3 meters of your Linea Mini
- A computer with **[Raspberry Pi Imager](https://www.raspberrypi.com/software/)** installed

---

## Step 1: Flash the microSD Card (Raspberry Pi Imager)

1. Insert the microSD card into your computer and open **Raspberry Pi Imager**.
2. Click **Choose Device** → select **Raspberry Pi Zero 2 W**.
3. Click **Choose OS** → **Raspberry Pi OS (other)** → **Raspberry Pi OS Lite (64-bit)** *(Bookworm, headless — no desktop needed)*.
4. Click **Choose Storage** → select your microSD card.
5. Click **Next** → when asked *"Would you like to apply OS customisation settings?"*, click **Edit Settings**:
   - **General tab:**
     - **Set hostname:** `bookoo-bridge` *(so you can reach it at `bookoo-bridge.local`)*
     - **Set username and password:** e.g. username `pi` and a password you'll remember
     - **Configure wireless LAN:** enter your **2.4 GHz** Wi-Fi SSID, password, and Wi-Fi country *(note: Pi Zero 2 W only supports 2.4 GHz Wi-Fi, not 5 GHz)*
   - **Services tab:**
     - Check **Enable SSH** → select **Use password authentication** (or paste your SSH public key)
6. Click **Save** → **Yes** to apply customisation settings → **Yes** to flash the card.
7. Wait for the flash & verify to finish, then eject the microSD card.

---

## Step 2: First Boot & SSH Into the Pi

1. Insert the microSD card into the **Raspberry Pi Zero 2 W** and plug in the 5V micro-USB power cable (into the **PWR IN** port, the outer micro-USB port).
2. Wait **~60–90 seconds** for the first boot to expand the filesystem and join Wi-Fi (the green LED will stop blinking rapidly).
3. From your computer (or Termux on your phone), SSH into the Pi:
   ```bash
   ssh pi@bookoo-bridge.local
   ```
   *(If `.local` mDNS doesn't resolve on your network, check your router's DHCP client list for `bookoo-bridge` and use `ssh pi@<PI_IP_ADDRESS>`.)*

---

## Step 3: Deploy & Install the Bridge

Every push to this repo automatically builds a ready-to-install **`bookoo-lm-pi_1.2.1_all.deb`** package under GitHub Actions (**Actions → CI → `bookoo-lm-pi-deb`**). It works on both 64-bit (`arm64`) and 32-bit (`armhf`) Raspberry Pi OS.

### Option A: Copy `.deb` Over SSH (Recommended — No GitHub Auth Needed on the Pi)

1. Download and unzip the `bookoo-lm-pi-deb` artifact from GitHub Actions on your computer (or phone).
2. Copy it to your Pi over SSH and install in one command:
   ```bash
   scp bookoo-lm-pi_*.deb pi@bookoo-bridge.local:~
   ssh pi@bookoo-bridge.local "sudo apt-get update && sudo apt-get install -y ~/bookoo-lm-pi_*.deb"
   ```

### Option B: Download & Install Directly on the Pi (via `gh`)

If you're already SSH'd into the Pi:
```bash
sudo apt-get update && sudo apt-get install -y gh
gh auth login
gh run download --repo BarYamin/bookoo-lm-pi -n bookoo-lm-pi-deb -D ~/bookoo-deb
sudo apt-get install -y ~/bookoo-deb/bookoo-lm-pi_*.deb
```

### Option C: Install From Source (`git clone`)

```bash
sudo apt-get update && sudo apt-get install -y git gh
gh auth login
git clone https://github.com/BarYamin/bookoo-lm-pi.git
cd bookoo-lm-pi
sudo ./install.sh
```

What installation does automatically:
- Installs `bluez`, `python3-venv`, and `python3-pip`
- Configures `/etc/bluetooth/main.conf` (`Privacy = off`, `FastConnectable = true`) and restarts `bluetooth.service`
- Creates an isolated Python virtualenv at `/opt/bookoo-lm-pi/.venv` with `bleak` and `dbus-fast`
- Installs, enables, and starts `bookoo-lm-bridge.service`
- Prints your Pi's **Static BLE MAC** and live log command

Verify it is running and advertising **`LMZ-BOOKOO`**:
```bash
sudo journalctl -u bookoo-lm-bridge -f
```
You should see:
```text
Registered Lunar 2021 GATT services on /org/bluez/hci0 (Static Public MAC: XX:XX:XX:XX:XX:XX)
Advertising 'LMZ-BOOKOO' (Mfg 0x4242 '01', ServiceUUID=True) — ready for Linea Mini
BOOKOO listener active (auto-discovering first BOOKOO scale)
```
Press `Ctrl+C` to exit the log view (the service stays running in the background).

---

## Step 4: Pair `LMZ-BOOKOO` With Your Linea Mini (One-Time)

1. Place the Pi Zero 2 W near your Linea Mini (within ~2–3 meters) and wake your Linea Mini from standby.
2. Either turn on your BOOKOO scale, **or** open **`http://bookoo-bridge.local`** and click **Pairing / Test Mode (3m)** *(by default Smart Standby only advertises `LMZ-BOOKOO` while your BOOKOO is on so the Mini never loops on stale weights)*.
3. Open the official **La Marzocco** app → **Coffee Station** → **Add / Pair Scale**.
4. Select **`LMZ-BOOKOO`** when it appears and complete pairing.
4. In `journalctl -u bookoo-lm-bridge -f`, you'll see:
   ```text
   Linea Mini subscribed to 1E4D notifications
   Linea Mini IDENTIFY (...) -> STATUS
   Linea Mini set cadence: 50 ms (20 Hz)
   ```
5. Enable **Brew-by-Weight** and set your target dose (e.g. `36.0 g`) in the La Marzocco app or Home Assistant.

---

## Step 5: Bind Your BOOKOO Scale (One-Time, Automatic)

1. Make sure your BOOKOO Mini / Ultra is set to **grams (`g`)** with its own built-in **auto-tare / auto-timer OFF** (manual timing mode) so it doesn't fight with the Linea Mini's remote commands.
2. Simply **turn your BOOKOO scale ON** near the Pi.
3. Within ~2–5 seconds, the Pi will automatically find it, save its MAC to `/var/lib/bookoo-lm-pi/state.json`, and connect:
   ```text
   Auto-bound BOOKOO scale: BOOKOO_SC (AA:BB:CC:12:34:56)
   BOOKOO connected & streaming weight (AA:BB:CC:12:34:56)
   ```

---

## Step 6: Daily Routine

That's it — you never need to touch the Pi again:
1. Wake your **Linea Mini** out of standby → it automatically reconnects to the Pi's static MAC (`LMZ-BOOKOO`).
2. Turn on your **BOOKOO** scale → the Pi connects within a few seconds and begins relaying live weight at 20 Hz.
3. Pull the brew paddle → the Mini automatically **tares** the BOOKOO, **resets & starts** the BOOKOO timer, stops the shot right at your target weight, and **stops** the BOOKOO timer.
4. Put the Mini back into standby and power off the BOOKOO when finished.

---

## Built-in Web Portal

Once installed, open **`http://bookoo-bridge.local`** (or `http://<PI_IP_ADDRESS>`) from any phone or computer on your Wi-Fi network:
- **Live Extraction Cockpit:** Real-time BOOKOO weight, flow rate (`g/s`), shot timer, and battery %.
- **Connection Status & Controls:** Live BOOKOO & Linea Mini status badges, **Tare BOOKOO**, **Scan BOOKOO** (to discover & bind a specific scale), and **Forget Scale**.
- **Bridge Identity & Standby:** Displays the Pi's permanent Static Public BLE MAC, lets you update the advertised name (`LMZ-BOOKOO`), includes a **Pairing / Test Mode (3m)** button (advertises + streams `0.00 g` keepalive for pairing/testing without a BOOKOO), and an optional **Keep Mini connected when BOOKOO is off (`0.00 g` keepalive)** toggle.
- **Software Update (OTA):** Upgrade the Pi straight from your phone or PC browser without SSH:
  - **Upload `.deb` / `.zip`:** Pick `bookoo-lm-pi_*.deb` (or the raw `bookoo-lm-pi-deb.zip` downloaded from GitHub Actions) and click **Upload** — validates package metadata via `dpkg-deb` and installs safely inside a detached `systemd-run` unit, automatically reconnecting once restarted.
  - **1-Click GitHub Actions Pull:** Optionally save a fine-grained read-only GitHub PAT (**Actions: Read** on `BarYamin/bookoo-lm-pi`, stored locally with `0600` permissions) to check and install the newest CI build in one click.
- **Live Bridge Log:** Real-time BLE handshake and relay events right in the browser, with a **Copy** button and an optional **Verbose BLE packet log** toggle to capture every incoming/outgoing hex frame (`1E4D`, `8841`, `4C8A`, `Air Patch`, `0x26`, DIS reads, and unknown opcodes).

*(If port `80` is already in use on your Pi, the portal automatically falls back to port `8080`. You can customize or disable it with `WEB_PORT=80` / `WEB_PORT=0` in `/etc/default/bookoo-lm-pi`.)*

---

## Configuration & Useful Commands

### Optional Config (`/etc/default/bookoo-lm-pi`)
Edit settings and restart the service:
```bash
sudo nano /etc/default/bookoo-lm-pi
sudo systemctl restart bookoo-lm-bridge
```
Supported options:
- `ADVERTISE_NAME=LMZ-BOOKOO` — advertised BLE name (max 20 chars)
- `ADAPTER=hci0` — Bluetooth adapter
- `BOOKOO_MAC=AA:BB:CC:12:34:56` — optionally pin a specific BOOKOO MAC
- `WEB_PORT=80` — HTTP Web Portal port (set `0` to disable)
- `LOG_LEVEL=DEBUG` — enable verbose BLE troubleshooting logs

### Common Operations
```bash
# Check service status
sudo systemctl status bookoo-lm-bridge

# Watch live logs
sudo journalctl -u bookoo-lm-bridge -f

# Forget auto-bound BOOKOO scale (to pair a different BOOKOO)
sudo rm -f /var/lib/bookoo-lm-pi/state.json
sudo systemctl restart bookoo-lm-bridge

# Upgrade to a newer .deb (preserves your /etc/default/bookoo-lm-pi config)
sudo apt-get install -y ~/bookoo-lm-pi_*.deb

# Uninstall cleanly (use `purge` to also remove saved BOOKOO MAC & config)
sudo apt-get remove -y bookoo-lm-pi
# sudo apt-get purge -y bookoo-lm-pi
```

---

## Troubleshooting

- **La Marzocco app doesn't see `LMZ-BOOKOO`:**
  - Check `sudo systemctl status bluetooth bookoo-lm-bridge` and `sudo journalctl -u bookoo-lm-bridge -n 50`.
  - Confirm `bluetoothctl show` reports `Powered: yes`.
  - If the Linea Mini is *already* connected to `LMZ-BOOKOO`, advertising pauses automatically while connected — put the Mini in standby or disconnect it to make `LMZ-BOOKOO` discoverable again.
- **BOOKOO connects slowly or drops:**
  - Keep the Pi Zero 2 W within ~2–3 m of the espresso station (metal espresso machine panels can shield 2.4 GHz BLE signals — placing the Pi beside or slightly in front of the machine rather than directly behind the stainless boiler helps a lot).
- **Linea Mini doesn't reconnect after standby:**
  - Verify `Privacy = off` in `/etc/bluetooth/main.conf` and check that `bluetoothctl show` prints the same `Controller` MAC before and after a reboot.
