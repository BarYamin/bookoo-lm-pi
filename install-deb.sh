#!/usr/bin/env bash
set -euo pipefail

REPO="${GITHUB_REPO:-BarYamin/bookoo-lm-pi}"
CHANNEL="${CHANNEL:-stable}"
VERSION="${VERSION:-latest}"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run with sudo:" >&2
  echo "  curl -fsSL https://raw.githubusercontent.com/${REPO}/main/install-deb.sh | sudo bash" >&2
  exit 1
fi

for cmd in curl apt-get; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: required command '${cmd}' not found." >&2
    exit 1
  fi
done

if [[ "${VERSION}" != "latest" ]]; then
  TAG="${VERSION#v}"
  API_URL="https://api.github.com/repos/${REPO}/releases/tags/v${TAG}"
elif [[ "${CHANNEL}" == "beta" ]]; then
  API_URL="https://api.github.com/repos/${REPO}/releases?per_page=15"
else
  API_URL="https://api.github.com/repos/${REPO}/releases/latest"
fi

echo "==> Checking GitHub Releases (${REPO} · channel=${CHANNEL} · version=${VERSION})..."
RELEASE_JSON="$(curl -fsSL -H "Accept: application/vnd.github+json" "${API_URL}")"

DEB_URL="$(printf '%s' "${RELEASE_JSON}" | grep -oE "https://github\.com/${REPO}/releases/download/[^\"]+bookoo-lm-pi_[^\"]+_all\.deb" | head -n 1 || true)"
SUMS_URL="$(printf '%s' "${RELEASE_JSON}" | grep -oE "https://github\.com/${REPO}/releases/download/[^\"]+SHA256SUMS\.txt" | head -n 1 || true)"

if [[ -z "${DEB_URL}" ]]; then
  echo "Error: could not find a bookoo-lm-pi_*_all.deb asset in ${API_URL}" >&2
  exit 1
fi

DEB_NAME="$(basename "${DEB_URL}")"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

echo "==> Downloading ${DEB_NAME}..."
curl -fSL "${DEB_URL}" -o "${TMP_DIR}/${DEB_NAME}"

if [[ -n "${SUMS_URL}" ]] && command -v sha256sum >/dev/null 2>&1; then
  echo "==> Verifying SHA256 checksum..."
  curl -fsSL "${SUMS_URL}" -o "${TMP_DIR}/SHA256SUMS.txt"
  (cd "${TMP_DIR}" && sha256sum -c --ignore-missing SHA256SUMS.txt)
fi

echo "==> Installing ${DEB_NAME}..."
apt-get update -qq
apt-get install -y --allow-downgrades "${TMP_DIR}/${DEB_NAME}"
