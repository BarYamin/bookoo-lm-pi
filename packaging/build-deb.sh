#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(python3 -c 'import tomllib, pathlib; print(tomllib.loads(pathlib.Path("'"${REPO_DIR}"'/pyproject.toml").read_text())["project"]["version"])')"
PKG_NAME="bookoo-lm-pi"
DIST_DIR="${REPO_DIR}/dist"
STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "${STAGE_DIR}"' EXIT

mkdir -p \
  "${DIST_DIR}" \
  "${STAGE_DIR}/DEBIAN" \
  "${STAGE_DIR}/opt/bookoo-lm-pi" \
  "${STAGE_DIR}/etc/default" \
  "${STAGE_DIR}/lib/systemd/system"

# Copy application source (excluding caches)
cp -r "${REPO_DIR}/src" "${STAGE_DIR}/opt/bookoo-lm-pi/"
find "${STAGE_DIR}/opt/bookoo-lm-pi" -type d -name "__pycache__" -exec rm -rf {} +
cp "${REPO_DIR}/pyproject.toml" "${REPO_DIR}/README.md" "${STAGE_DIR}/opt/bookoo-lm-pi/"

# Copy default config (marked as conffile so upgrades preserve user edits) and systemd unit
cp "${REPO_DIR}/systemd/bookoo-lm-pi.env.example" "${STAGE_DIR}/etc/default/bookoo-lm-pi"
chmod 0644 "${STAGE_DIR}/etc/default/bookoo-lm-pi"
cp "${REPO_DIR}/systemd/bookoo-lm-bridge.service" "${STAGE_DIR}/lib/systemd/system/bookoo-lm-bridge.service"
chmod 0644 "${STAGE_DIR}/lib/systemd/system/bookoo-lm-bridge.service"

cat > "${STAGE_DIR}/DEBIAN/control" <<EOF
Package: ${PKG_NAME}
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Maintainer: BarYamin <noreply@github.com>
Depends: bluez, python3 (>= 3.10), python3-venv, python3-pip
Description: Headless BLE bridge between BOOKOO scale and La Marzocco Linea Mini
 Always-on Bluetooth Low Energy bridge advertising LMZ-BOOKOO with a static
 public MAC on Raspberry Pi OS, relaying live weight (up to 20 Hz), auto-tare,
 and timer commands between a BOOKOO Mini/Ultra scale and a La Marzocco Linea Mini.
EOF

cat > "${STAGE_DIR}/DEBIAN/conffiles" <<'EOF'
/etc/default/bookoo-lm-pi
EOF

cat > "${STAGE_DIR}/DEBIAN/postinst" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

if [[ "${1:-}" != "configure" ]]; then
  exit 0
fi

INSTALL_DIR="/opt/bookoo-lm-pi"
STATE_DIR="/var/lib/bookoo-lm-pi"
BT_CONF="/etc/bluetooth/main.conf"

mkdir -p "${STATE_DIR}"

# Configure BlueZ for permanent static public MAC + fast reconnect out of standby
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
if [[ -d /etc/systemd/system ]]; then
  BLUETOOTHD_BIN="/usr/libexec/bluetooth/bluetoothd"
  if [[ ! -x "${BLUETOOTHD_BIN}" && -x "/usr/lib/bluetooth/bluetoothd" ]]; then
    BLUETOOTHD_BIN="/usr/lib/bluetooth/bluetoothd"
  fi
  mkdir -p /etc/systemd/system/bluetooth.service.d
  printf '[Service]\nExecStart=\nExecStart=%s --noplugin=mcp,vcp,bap,bass,csip,a2dp,avrcp,sap\n' \
    "${BLUETOOTHD_BIN}" > /etc/systemd/system/bluetooth.service.d/no-audio.conf
fi

# Create/update isolated Python virtualenv
if [[ ! -d "${INSTALL_DIR}/.venv" ]]; then
  python3 -m venv "${INSTALL_DIR}/.venv"
fi
"${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip >/dev/null
"${INSTALL_DIR}/.venv/bin/pip" install --no-cache-dir --upgrade --upgrade-strategy eager "${INSTALL_DIR}"

if [[ -d /run/systemd/system ]]; then
  systemctl daemon-reload
  systemctl enable bluetooth >/dev/null 2>&1 || true
  systemctl stop bookoo-lm-bridge.service 2>/dev/null || true  # never restart bluetoothd under a live link
  systemctl restart bluetooth || true
  systemctl enable bookoo-lm-bridge.service
  systemctl restart bookoo-lm-bridge.service

  sleep 2
  BT_MAC="$(bluetoothctl show 2>/dev/null | awk '/Controller /{print $2; exit}' || true)"
  echo ""
  echo "============================================================"
  echo " BOOKOO <-> Linea Mini Bridge is installed and running!"
  echo " Static BLE MAC : ${BT_MAC:-check bluetoothctl show}"
  echo " Advertise Name : LMZ-BOOKOO"
  echo " Web Portal     : http://$(hostname).local"
  echo " Config file    : /etc/default/bookoo-lm-pi"
  echo " Live logs      : sudo journalctl -u bookoo-lm-bridge -f"
  echo "============================================================"
fi
EOF
chmod 0755 "${STAGE_DIR}/DEBIAN/postinst"

cat > "${STAGE_DIR}/DEBIAN/prerm" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

if [[ "${1:-}" == "remove" || "${1:-}" == "deconfigure" ]]; then
  if [[ -d /run/systemd/system ]]; then
    systemctl disable --now bookoo-lm-bridge.service 2>/dev/null || true
  fi
fi
EOF
chmod 0755 "${STAGE_DIR}/DEBIAN/prerm"

cat > "${STAGE_DIR}/DEBIAN/postrm" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
  remove)
    rm -rf /opt/bookoo-lm-pi/.venv
    ;;
  purge)
    rm -rf /opt/bookoo-lm-pi /var/lib/bookoo-lm-pi
    ;;
esac

if [[ -d /run/systemd/system ]]; then
  systemctl daemon-reload || true
fi
EOF
chmod 0755 "${STAGE_DIR}/DEBIAN/postrm"

# Sanity-check maintainer scripts before packing
bash -n "${STAGE_DIR}/DEBIAN/postinst" "${STAGE_DIR}/DEBIAN/prerm" "${STAGE_DIR}/DEBIAN/postrm"

OUT_DEB="${DIST_DIR}/${PKG_NAME}_${VERSION}_all.deb"
dpkg-deb --root-owner-group --build "${STAGE_DIR}" "${OUT_DEB}"
echo "Built ${OUT_DEB}"
dpkg-deb --info "${OUT_DEB}"
dpkg-deb --contents "${OUT_DEB}"
