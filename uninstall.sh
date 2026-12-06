#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run with sudo: sudo ./uninstall.sh"
  exit 1
fi

echo "==> Stopping and removing bookoo-lm-bridge.service..."
systemctl disable --now bookoo-lm-bridge.service 2>/dev/null || true
rm -f /etc/systemd/system/bookoo-lm-bridge.service
systemctl daemon-reload

echo "==> Removing /opt/bookoo-lm-pi (keeping /etc/default/bookoo-lm-pi & /var/lib/bookoo-lm-pi)..."
rm -rf /opt/bookoo-lm-pi
echo "Done. To also delete config/state: sudo rm -rf /etc/default/bookoo-lm-pi /var/lib/bookoo-lm-pi"
