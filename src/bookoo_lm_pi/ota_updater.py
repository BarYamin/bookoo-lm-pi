"""Safe OTA updater for BOOKOO LM Pi (browser .deb upload + 1-click GitHub Actions pull)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

EXPECTED_PACKAGE = "bookoo-lm-pi"
DEFAULT_GITHUB_REPO = "BarYamin/bookoo-lm-pi"
ARTIFACT_NAME = "bookoo-lm-pi-deb"
MAX_DEB_BYTES = 10 * 1024 * 1024
OTA_DEB_PATH = Path("/tmp/bookoo-lm-pi-ota.deb")


class OtaError(RuntimeError):
    """Raised when an OTA package fails validation, download, or scheduling."""


@dataclass(frozen=True)
class GithubArtifactInfo:
    artifact_id: int
    name: str
    created_at: str
    size_bytes: int
    head_sha: str
    download_url: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "name": self.name,
            "created_at": self.created_at,
            "size_bytes": self.size_bytes,
            "head_sha": self.head_sha,
        }


class _AuthStripRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strips Authorization header on cross-host redirects (GitHub API -> Azure Blob)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        old_host = urllib.parse.urlparse(req.full_url).netloc.lower()
        new_host = urllib.parse.urlparse(newurl).netloc.lower()
        if old_host != new_host:
            new_req.remove_header("Authorization")
            new_req.unredirected_hdrs.pop("Authorization", None)
        return new_req


def validate_deb_bytes(data: bytes) -> None:
    if not data:
        raise OtaError("Uploaded file is empty")
    if len(data) > MAX_DEB_BYTES:
        raise OtaError(f"Package too large ({len(data)} bytes; max {MAX_DEB_BYTES})")
    if not data.startswith(b"!<arch>\n"):
        raise OtaError("Invalid .deb archive (missing Debian ar header)")


def extract_deb_from_zip(zip_bytes: bytes) -> bytes:
    """Extracts the bookoo-lm-pi .deb payload from a GitHub Actions artifact zip."""
    if not zip_bytes or len(zip_bytes) > MAX_DEB_BYTES:
        raise OtaError("GitHub artifact zip is empty or exceeds size limit")
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            deb_members = [m for m in zf.infolist() if m.filename.endswith(".deb") and not m.is_dir()]
            if not deb_members:
                raise OtaError("Artifact zip does not contain a .deb file")
            member = deb_members[0]
            if member.file_size > MAX_DEB_BYTES:
                raise OtaError("Extracted .deb exceeds size limit")
            data = zf.read(member)
    except zipfile.BadZipFile as exc:
        raise OtaError(f"Corrupt GitHub artifact zip: {exc}") from exc
    validate_deb_bytes(data)
    return data


async def inspect_deb_package(deb_path: Path) -> tuple[str, str]:
    """Verifies Package == bookoo-lm-pi using dpkg-deb and returns (package, version)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "dpkg-deb",
            "--show",
            "--showformat=${Package}\t${Version}",
            str(deb_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise OtaError("dpkg-deb is not installed on this system") from exc

    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip() or "dpkg-deb failed"
        raise OtaError(f"Invalid .deb package: {err}")

    line = stdout.decode("utf-8", errors="replace").strip()
    parts = line.split("\t", 1)
    if len(parts) != 2:
        raise OtaError(f"Unexpected dpkg-deb metadata: {line!r}")

    pkg, version = parts[0].strip(), parts[1].strip()
    if pkg != EXPECTED_PACKAGE:
        raise OtaError(f"Refusing to install unrelated package '{pkg}' (expected '{EXPECTED_PACKAGE}')")
    return pkg, version


async def trigger_detached_install(deb_path: Path) -> None:
    """Schedules apt-get install inside an independent systemd transient unit."""
    unit_name = f"bookoo-lm-ota-{int(time.time())}"
    install_cmd = (
        f"sleep 1 && DEBIAN_FRONTEND=noninteractive apt-get install -y --allow-downgrades "
        f"'{deb_path}' && rm -f '{deb_path}'"
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemd-run",
            f"--unit={unit_name}",
            "--collect",
            "--description=BOOKOO LM Pi OTA Update",
            "/bin/sh",
            "-c",
            install_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise OtaError("systemd-run not found; OTA install requires systemd") from exc

    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip() or "systemd-run failed"
        raise OtaError(f"Failed to schedule OTA unit: {err}")
    log.info("Scheduled detached OTA update unit '%s' for %s", unit_name, deb_path)


class OtaUpdater:
    """Coordinates .deb upload validation, GitHub artifact polling, and detached installs."""

    def __init__(
        self,
        state_dir: Path,
        github_repo: str = DEFAULT_GITHUB_REPO,
        env_token: Optional[str] = None,
    ) -> None:
        self._state_dir = state_dir
        self._token_file = state_dir / "ota_token"
        self._github_repo = github_repo.strip() or DEFAULT_GITHUB_REPO
        self._env_token = env_token.strip() if env_token else None
        self._lock = asyncio.Lock()

    @property
    def github_repo(self) -> str:
        return self._github_repo

    def has_github_token(self) -> bool:
        return bool(self._get_token())

    def _get_token(self) -> Optional[str]:
        if self._env_token:
            return self._env_token
        if self._token_file.exists():
            try:
                tok = self._token_file.read_text(encoding="utf-8").strip()
                return tok or None
            except Exception:
                return None
        return None

    def save_github_token(self, token: str) -> bool:
        clean = token.strip()
        if not clean:
            if self._token_file.exists():
                self._token_file.unlink(missing_ok=True)
            log.info("Cleared saved GitHub OTA token")
            return False
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._token_file.write_text(clean + "\n", encoding="utf-8")
        try:
            os.chmod(self._token_file, 0o600)
        except OSError:
            pass
        log.info("Saved GitHub OTA token (0600)")
        return True

    async def install_uploaded_deb(self, data: bytes) -> dict[str, Any]:
        """Validates uploaded .deb bytes (or a GitHub artifact .zip) and triggers detached install."""
        async with self._lock:
            payload = extract_deb_from_zip(data) if data.startswith(b"PK\x03\x04") else data
            validate_deb_bytes(payload)
            return await self._stage_and_install(payload)

    async def check_github_latest(self) -> GithubArtifactInfo:
        token = self._get_token()
        if not token:
            raise OtaError("GitHub token not configured (save a read-only Actions PAT first)")
        return await asyncio.to_thread(self._fetch_latest_artifact_meta_sync, self._github_repo, token)

    async def install_from_github(self) -> dict[str, Any]:
        async with self._lock:
            token = self._get_token()
            if not token:
                raise OtaError("GitHub token not configured (save a read-only Actions PAT first)")
            info = await asyncio.to_thread(self._fetch_latest_artifact_meta_sync, self._github_repo, token)
            log.info(
                "Downloading GitHub artifact %s (id=%d, commit=%s)...",
                info.name,
                info.artifact_id,
                info.head_sha,
            )
            zip_bytes = await asyncio.to_thread(self._download_bytes_sync, info.download_url, token)
            deb_bytes = extract_deb_from_zip(zip_bytes)
            result = await self._stage_and_install(deb_bytes)
            result["head_sha"] = info.head_sha
            result["artifact_id"] = info.artifact_id
            return result

    async def _stage_and_install(self, deb_bytes: bytes) -> dict[str, Any]:
        OTA_DEB_PATH.write_bytes(deb_bytes)
        try:
            os.chmod(OTA_DEB_PATH, 0o644)
        except OSError:
            pass
        try:
            pkg, version = await inspect_deb_package(OTA_DEB_PATH)
        except Exception:
            OTA_DEB_PATH.unlink(missing_ok=True)
            raise
        await trigger_detached_install(OTA_DEB_PATH)
        return {
            "ok": True,
            "package": pkg,
            "version": version,
            "status": "installing",
        }

    @staticmethod
    def _github_headers(token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bookoo-lm-pi-ota",
        }

    @staticmethod
    def _select_latest_artifact(artifacts: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """Picks the newest non-expired artifact by created_at (GitHub IDs are not strictly monotonic)."""
        active = [a for a in artifacts if not a.get("expired")]
        if not active:
            return None
        return max(
            active,
            key=lambda a: (str(a.get("created_at") or ""), int(a.get("id") or 0)),
        )

    @classmethod
    def _fetch_latest_artifact_meta_sync(cls, repo: str, token: str) -> GithubArtifactInfo:
        url = f"https://api.github.com/repos/{repo}/actions/artifacts?name={ARTIFACT_NAME}&per_page=30"
        req = urllib.request.Request(url, headers=cls._github_headers(token))
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise OtaError(f"GitHub API error ({exc.code}): {exc.reason}") from exc
        except Exception as exc:
            raise OtaError(f"GitHub request failed: {exc}") from exc

        latest = cls._select_latest_artifact(list(body.get("artifacts") or []))
        if latest is None:
            raise OtaError(f"No active '{ARTIFACT_NAME}' artifacts found in {repo}")
        wf = latest.get("workflow_run") or {}
        sha = str(wf.get("head_sha") or "")[:7] or "unknown"
        return GithubArtifactInfo(
            artifact_id=int(latest["id"]),
            name=str(latest.get("name") or ARTIFACT_NAME),
            created_at=str(latest.get("created_at") or ""),
            size_bytes=int(latest.get("size_in_bytes") or 0),
            head_sha=sha,
            download_url=str(latest["archive_download_url"]),
        )

    @classmethod
    def _download_bytes_sync(cls, url: str, token: str) -> bytes:
        opener = urllib.request.build_opener(_AuthStripRedirectHandler())
        req = urllib.request.Request(url, headers=cls._github_headers(token))
        try:
            with opener.open(req, timeout=30) as resp:
                data = resp.read(MAX_DEB_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise OtaError(f"Artifact download failed ({exc.code}): {exc.reason}") from exc
        except Exception as exc:
            raise OtaError(f"Artifact download error: {exc}") from exc
        if len(data) > MAX_DEB_BYTES:
            raise OtaError("Downloaded artifact exceeds size limit")
        return data
