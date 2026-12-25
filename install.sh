#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run with sudo: sudo ./install.sh"
  exit 1
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="/opt/bookoo-lm-pi"
STATE_DIR="/var/lib/bookoo-lm-pi"
ENV_FILE="/etc/default/bookoo-lm-pi"
SERVICE_FILE="/etc/systemd/system/bookoo-lm-bridge.service"
BT_CONF="/etc/bluetooth/main.conf"

echo "==> Installing system dependencies (BlueZ + Python venv)..."
apt-get update -qq
apt-get install -y --no-install-recommends bluez python3 python3-venv python3-pip

echo "==> Configuring BlueZ for static public MAC + fast reconnect..."
if [[ -f "${BT_CONF}" ]]; then
  cp -n "${BT_CONF}" "${BT_CONF}.bak" || true
  if grep -Eq '^[#[:space:]]*Privacy[[:space:]]*=' "${BT_CONF}"; then
    sed -i -E 's/^[#[:space:]]*Privacy[[:space:]]*=.*/Privacy = off/' "${BT_CONF}"
  else
    printf '\n[General]\nPrivacy = off\n' >> "${BT_CONF}"
  fi
  if grep -Eq '^[#[:space:]]*FastConnectable[[:space:]]*=' "${BT_CONF}"; then
    sed -i -E 's/^[#[:space:]]*FastConnectable[[:space:]]*=.*/FastConnectable = true/' "${BT_CONF}"
  else
    printf 'FastConnectable = true\n' >> "${BT_CONF}"
  fi
  if grep -Eq '^[#[:space:]]*Experimental[[:space:]]*=' "${BT_CONF}"; then
    sed -i -E 's/^[#[:space:]]*Experimental[[:space:]]*=.*/Experimental = false/' "${BT_CONF}"
  else
    printf 'Experimental = false\n' >> "${BT_CONF}"
  fi
  if grep -Eq '^[#[:space:]]*Channels[[:space:]]*=' "${BT_CONF}"; then
    sed -i -E 's/^[#[:space:]]*Channels[[:space:]]*=.*/Channels = 1/' "${BT_CONF}"
  fi
  if grep -Eq '^[#[:space:]]*ControllerMode[[:space:]]*=' "${BT_CONF}"; then
    sed -i -E 's/^[#[:space:]]*ControllerMode[[:space:]]*=.*/ControllerMode = le/' "${BT_CONF}"
  else
    printf 'ControllerMode = le\n' >> "${BT_CONF}"
  fi
fi

# Disable BlueZ audio/media plugins (mcp/vcp/bap/a2dp/avrcp/sap) so Experimental=true
# does not stall Android GATT setup with Media Control reads or expose Volume Control (0x1844).
BLUETOOTHD_BIN="/usr/libexec/bluetooth/bluetoothd"
if [[ ! -x "${BLUETOOTHD_BIN}" && -x "/usr/lib/bluetooth/bluetoothd" ]]; then
  BLUETOOTHD_BIN="/usr/lib/bluetooth/bluetoothd"
fi
mkdir -p /etc/systemd/system/bluetooth.service.d
cat > /etc/systemd/system/bluetooth.service.d/no-audio.conf <<EOF
[Service]
ExecStart=
ExecStart=${BLUETOOTHD_BIN} --noplugin=mcp,vcp,bap,bass,csip,a2dp,avrcp,sap
EOF

systemctl daemon-reload
systemctl enable bluetooth

echo "==> Installing bookoo-lm-pi into ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}" "${STATE_DIR}"
cp -r "${REPO_DIR}/src" "${REPO_DIR}/pyproject.toml" "${REPO_DIR}/README.md" "${INSTALL_DIR}/"

if [[ ! -d "${INSTALL_DIR}/.venv" ]]; then
  python3 -m venv "${INSTALL_DIR}/.venv"
fi
"${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip >/dev/null
"${INSTALL_DIR}/.venv/bin/pip" install --no-cache-dir "${INSTALL_DIR}"

if [[ ! -f "${ENV_FILE}" ]]; then
  cp "${REPO_DIR}/systemd/bookoo-lm-pi.env.example" "${ENV_FILE}"
  chmod 644 "${ENV_FILE}"
fi

echo "==> Installing and starting systemd service..."
cp "${REPO_DIR}/systemd/bookoo-lm-bridge.service" "${SERVICE_FILE}"
systemctl daemon-reload
systemctl enable bookoo-lm-bridge.service
# Restart bluetoothd (new config) only while the bridge is stopped: restarting it under a live scale
# link can leave BlueZ with a stale "Connected" device (see bluez_recovery.py). Keeps downtime short.
systemctl stop bookoo-lm-bridge.service 2>/dev/null || true
systemctl restart bluetooth
systemctl restart bookoo-lm-bridge.service

sleep 2
BT_MAC="$(bluetoothctl show 2>/dev/null | awk '/Controller /{print $2; exit}' || true)"

echo ""
echo "============================================================"
echo " BOOKOO <-> Linea Mini Bridge is installed and running!"
echo " Static BLE MAC : ${BT_MAC:-check bluetoothctl show}"
echo " Advertise Name : LMZ-BOOKOO"
echo " Web Portal     : http://$(hostname).local"
echo " Config file    : ${ENV_FILE}"
echo " Live logs      : sudo journalctl -u bookoo-lm-bridge -f"
echo "============================================================"
