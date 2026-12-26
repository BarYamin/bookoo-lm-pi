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

for cmd in curl apt-get python3 sha256sum; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: required command '${cmd}' not found." >&2
    exit 1
  fi
done

if [[ "${VERSION}" != "latest" ]]; then
  TAG="${VERSION#v}"
  API_URL="https://api.github.com/repos/${REPO}/releases/tags/v${TAG}"
elif [[ "${CHANNEL}" == "beta" ]]; then
  API_URL="https://api.github.com/repos/${REPO}/releases?per_page=20"
else
  API_URL="https://api.github.com/repos/${REPO}/releases/latest"
fi

echo "==> Checking GitHub Releases (${REPO} · channel=${CHANNEL} · version=${VERSION})..."
RELEASE_JSON="$(curl -fsSL -H "Accept: application/vnd.github+json" "${API_URL}")"

readarray -t RESOLVED < <(
  printf '%s' "${RELEASE_JSON}" | python3 - "${REPO}" "${CHANNEL}" <<'PY'
import json, re, sys, urllib.parse

repo = sys.argv[1].strip("/")
channel = sys.argv[2].strip().lower()
trusted_aliases = {"baryamin/bookoo-lm-pi", "baryamin/brewbyproxy"}
allowed_repos = trusted_aliases if repo.lower() in trusted_aliases else {repo.lower()}
allowed_prefixes = tuple(f"/{r}/releases/download/" for r in allowed_repos)
deb_re = re.compile(r"^(?:bookoo-lm-pi|brewbyproxy)_([^_/]+)_all\.deb$")

def is_trusted_url(url: str) -> bool:
    p = urllib.parse.urlparse(url or "")
    if p.scheme != "https" or p.netloc.lower() != "github.com":
        return False
    pl = p.path.lower()
    return ".." not in pl.split("/") and any(pl.startswith(pref) for pref in allowed_prefixes)

def parse_ver(ver: str):
    clean = ver.lstrip("vV").split("+", 1)[0]
    parts = re.split(r"[-~]", clean, maxsplit=1)
    core = tuple(int(n) for n in re.findall(r"\d+", parts[0]))
    core = core + (0,) * max(0, 3 - len(core))
    if len(parts) == 1 or not parts[1]:
        return (core, 1, ())
    toks = tuple((1, int(t)) if t.isdigit() else (0, t.lower()) for t in re.split(r"[._-]+", parts[1]) if t)
    return (core, 0, toks)

def extract(rel: dict):
    if not isinstance(rel, dict) or rel.get("draft"):
        return None
    deb_url = sums_url = deb_ver = ""
    for a in rel.get("assets") or []:
        name = str(a.get("name") or "")
        url = str(a.get("browser_download_url") or "")
        if not is_trusted_url(url):
            continue
        if name == "SHA256SUMS.txt" and not sums_url:
            sums_url = url
        m = deb_re.match(name)
        if m and not deb_url:
            deb_url = url
            deb_ver = m.group(1)
    if not deb_url:
        return None
    return (parse_ver(deb_ver), str(rel.get("published_at") or ""), deb_url, sums_url)

data = json.loads(sys.stdin.read())
candidates = [extract(r) for r in data] if isinstance(data, list) else [extract(data)]
candidates = [c for c in candidates if c is not None]
if not candidates:
    sys.exit("Error: no matching release .deb asset found.")
chosen = max(candidates, key=lambda c: (c[0], c[1]))
if not chosen[3]:
    sys.exit("Error: release is missing SHA256SUMS.txt; refusing unverified install.")
print(chosen[2])
print(chosen[3])
PY
)

DEB_URL="${RESOLVED[0]:-}"
SUMS_URL="${RESOLVED[1]:-}"

if [[ -z "${DEB_URL}" || -z "${SUMS_URL}" ]]; then
  echo "Error: failed to resolve release .deb and SHA256SUMS.txt URLs." >&2
  exit 1
fi

DEB_NAME="$(basename "${DEB_URL}")"
TMP_DIR="$(mktemp -d)"
chmod 0700 "${TMP_DIR}"
trap 'rm -rf "${TMP_DIR}"' EXIT

echo "==> Downloading ${DEB_NAME}..."
curl -fSL "${DEB_URL}" -o "${TMP_DIR}/${DEB_NAME}"

echo "==> Verifying SHA256 checksum (fail-closed)..."
curl -fsSL "${SUMS_URL}" -o "${TMP_DIR}/SHA256SUMS.txt"
EXPECTED_LINE="$(grep -E "^[0-9a-fA-F]{64}[[:space:]]+\*?(\./)?${DEB_NAME}$" "${TMP_DIR}/SHA256SUMS.txt" | head -n 1 || true)"
if [[ -z "${EXPECTED_LINE}" ]]; then
  echo "Error: SHA256SUMS.txt does not contain an entry for ${DEB_NAME}; aborting." >&2
  exit 1
fi
printf '%s\n' "${EXPECTED_LINE}" | (cd "${TMP_DIR}" && sha256sum -c -)

echo "==> Installing ${DEB_NAME}..."
apt-get update -qq
apt-get install -y --allow-downgrades "${TMP_DIR}/${DEB_NAME}"
