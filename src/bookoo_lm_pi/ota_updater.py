"""Safe OTA updater for BOOKOO LM Pi (1-click GitHub Actions pull)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from . import __version__

log = logging.getLogger(__name__)

EXPECTED_PACKAGE = "bookoo-lm-pi"
DEFAULT_GITHUB_REPO = "BarYamin/bookoo-lm-pi"
ARTIFACT_NAME = "bookoo-lm-pi-deb"
MAX_DEB_BYTES = 10 * 1024 * 1024
OTA_DEB_PATH = Path("/tmp/bookoo-lm-pi-ota.deb")
DEFAULT_POLL_INTERVAL_SEC = 120.0
PUBLIC_RELEASE_POLL_INTERVAL_SEC = 900.0
INITIAL_POLL_DELAY_SEC = 5.0

_TAG_VERSION_RE = re.compile(r"^v?(\d+\.\d+\.\d+(?:[-+._a-zA-Z0-9]*)?)$")
_DEB_VERSION_RE = re.compile(r"(?:^|/)bookoo-lm-pi_([^_/]+)_[^/]+\.deb$")


class OtaError(RuntimeError):
    """Raised when an OTA package fails validation, download, or scheduling."""


def parse_version_tuple(version: str) -> tuple[int, ...]:
    """Parses a numeric version string like 'v1.3.5' or '1.10.2-rc1' into a comparable tuple."""
    clean = (version or "").strip()
    if clean.lower().startswith("v"):
        clean = clean[1:]
    core = re.split(r"[-+]", clean, maxsplit=1)[0]
    nums = re.findall(r"\d+", core)
    return tuple(int(n) for n in nums)


def is_newer_version(candidate: Optional[str], current: str = __version__) -> bool:
    """Returns True strictly when candidate parses to a higher numeric version than current."""
    cand_t = parse_version_tuple(candidate or "")
    curr_t = parse_version_tuple(current)
    if not cand_t or not curr_t:
        return False
    width = max(len(cand_t), len(curr_t))
    cand_p = cand_t + (0,) * (width - len(cand_t))
    curr_p = curr_t + (0,) * (width - len(curr_t))
    return cand_p > curr_p


def extract_version_from_zip(zip_bytes: bytes) -> Optional[str]:
    """Extracts the Debian package version from the .deb filename inside an artifact zip."""
    if not zip_bytes or len(zip_bytes) > MAX_DEB_BYTES:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            for name in zf.namelist():
                m = _DEB_VERSION_RE.search(name)
                if m:
                    return m.group(1)
    except zipfile.BadZipFile:
        return None
    return None


@dataclass(frozen=True)
class GithubArtifactInfo:
    artifact_id: int
    name: str
    created_at: str
    size_bytes: int
    head_sha: str
    download_url: str
    version: Optional[str] = None
    update_available: bool = False
    current_version: str = __version__
    is_raw_deb: bool = False
    source: str = "actions"

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "name": self.name,
            "created_at": self.created_at,
            "size_bytes": self.size_bytes,
            "head_sha": self.head_sha,
            "version": self.version,
            "update_available": self.update_available,
            "current_version": self.current_version,
            "source": self.source,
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
        current_version: str = __version__,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        initial_poll_delay_sec: float = INITIAL_POLL_DELAY_SEC,
    ) -> None:
        self._state_dir = state_dir
        self._token_file = state_dir / "ota_token"
        self._github_repo = github_repo.strip() or DEFAULT_GITHUB_REPO
        self._env_token = env_token.strip() if env_token else None
        self._current_version = current_version
        self._poll_interval_sec = max(0.05, float(poll_interval_sec))
        self._initial_poll_delay_sec = max(0.0, float(initial_poll_delay_sec))
        self._lock = asyncio.Lock()
        self._check_lock = asyncio.Lock()
        self._latest_info: Optional[GithubArtifactInfo] = None
        self._version_by_artifact_id: dict[int, str] = {}
        self._last_checked_mono: Optional[float] = None
        self._last_error: Optional[str] = None
        self._checking: bool = False
        self._announced_artifact_id: Optional[int] = None
        self._poll_task: Optional[asyncio.Task[None]] = None
        self._poll_wake: Optional[asyncio.Event] = None
        self._stopping: bool = False

    @property
    def github_repo(self) -> str:
        return self._github_repo

    @property
    def poll_interval_sec(self) -> float:
        return self._poll_interval_sec

    def has_github_token(self) -> bool:
        return bool(self._get_token())

    def _effective_poll_interval_sec(self) -> float:
        if self.has_github_token():
            return self._poll_interval_sec
        # Keep unauthenticated public Releases polling gentle on GitHub's 60 req/hr limit
        if self._poll_interval_sec >= DEFAULT_POLL_INTERVAL_SEC:
            return max(self._poll_interval_sec, PUBLIC_RELEASE_POLL_INTERVAL_SEC)
        return self._poll_interval_sec

    def get_cached_status(self) -> dict[str, Any]:
        """Returns non-blocking cached GitHub OTA update status for /api/status & SSE."""
        ago: Optional[int] = None
        if self._last_checked_mono is not None:
            ago = int(max(0.0, time.monotonic() - self._last_checked_mono))
        has_tok = self.has_github_token()
        return {
            "github_repo": self._github_repo,
            "github_token_configured": has_tok,
            "source": "actions" if has_tok else "release",
            "current_version": self._current_version,
            "checking": self._checking,
            "latest_version": self._latest_info.version if self._latest_info else None,
            "update_available": bool(self._latest_info and self._latest_info.update_available),
            "artifact": self._latest_info.to_dict() if self._latest_info else None,
            "last_checked_ago_s": ago,
            "last_error": self._last_error,
            "poll_interval_s": int(round(self._effective_poll_interval_sec())),
        }

    def start_polling(self) -> None:
        """Starts the background GitHub OTA version-check poller (every 2 minutes by default)."""
        if self._poll_task is not None and not self._poll_task.done():
            return
        self._stopping = False
        self._poll_wake = asyncio.Event()
        self._poll_task = asyncio.create_task(self._poll_loop(), name="ota-github-poll")

    async def stop_polling(self) -> None:
        """Stops the background GitHub OTA version-check poller cleanly."""
        self._stopping = True
        if self._poll_wake is not None:
            self._poll_wake.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None

    async def _poll_loop(self) -> None:
        assert self._poll_wake is not None
        if self._initial_poll_delay_sec > 0:
            try:
                await asyncio.wait_for(self._poll_wake.wait(), timeout=self._initial_poll_delay_sec)
            except asyncio.TimeoutError:
                pass
        while not self._stopping:
            self._poll_wake.clear()
            interval = self._effective_poll_interval_sec()
            due = (
                self._last_checked_mono is None
                or (time.monotonic() - self._last_checked_mono) >= interval - 0.01
            )
            if due:
                try:
                    await self.check_github_latest(source="poll")
                except OtaError as exc:
                    log.debug("Background GitHub OTA check failed: %s", exc)
                except Exception as exc:
                    log.debug("Unexpected background GitHub OTA error: %s", exc)

            if self._stopping:
                break
            interval = self._effective_poll_interval_sec()
            if self._last_checked_mono is not None:
                elapsed = max(0.0, time.monotonic() - self._last_checked_mono)
                wait_s = max(0.05, interval - elapsed)
            else:
                wait_s = interval
            try:
                await asyncio.wait_for(self._poll_wake.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass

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
        self._latest_info = None
        self._last_checked_mono = None
        self._last_error = None
        self._announced_artifact_id = None
        self._version_by_artifact_id.clear()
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
        if self._poll_wake is not None:
            self._poll_wake.set()
        return True

    async def check_github_latest(self, source: str = "manual") -> GithubArtifactInfo:
        """Checks GitHub Releases (public, no PAT) or GitHub Actions (when PAT is saved)."""
        token = self._get_token()
        async with self._check_lock:
            self._checking = True
            try:
                if token:
                    info = await asyncio.to_thread(
                        self._fetch_latest_artifact_meta_sync,
                        self._github_repo,
                        token,
                        self._current_version,
                        dict(self._version_by_artifact_id),
                    )
                else:
                    info = await asyncio.to_thread(
                        self._fetch_latest_release_meta_sync,
                        self._github_repo,
                        self._current_version,
                    )
            except OtaError as exc:
                self._last_error = str(exc)
                self._last_checked_mono = time.monotonic()
                if self._poll_wake is not None and source != "poll":
                    self._poll_wake.set()
                raise
            finally:
                self._checking = False

            if info.version:
                self._version_by_artifact_id[info.artifact_id] = info.version
                if len(self._version_by_artifact_id) > 16:
                    oldest = next(iter(self._version_by_artifact_id))
                    self._version_by_artifact_id.pop(oldest, None)
            self._latest_info = info
            self._last_checked_mono = time.monotonic()
            self._last_error = None
            if self._poll_wake is not None and source != "poll":
                self._poll_wake.set()
            if info.update_available and self._announced_artifact_id != info.artifact_id:
                self._announced_artifact_id = info.artifact_id
                log.info(
                    "GitHub OTA update available (%s): v%s (installed v%s, ref %s)",
                    info.source,
                    info.version or "unknown",
                    self._current_version,
                    info.head_sha,
                )
            return info

    async def install_from_github(self, force: bool = False) -> dict[str, Any]:
        async with self._lock:
            token = self._get_token()
            info = await self.check_github_latest(source="install")
            if not info.update_available and not force:
                ver_label = f"v{info.version}" if info.version else "unknown"
                src_label = "CI build" if info.source == "actions" else "release"
                raise OtaError(
                    f"Already up to date (installed v{self._current_version}, latest {src_label} is {ver_label})"
                )
            log.info(
                "Downloading GitHub %s %s (id=%d, version=%s, ref=%s)...",
                info.source,
                info.name,
                info.artifact_id,
                info.version or "unknown",
                info.head_sha,
            )
            raw_bytes = await asyncio.to_thread(self._download_bytes_sync, info.download_url, token)
            if info.is_raw_deb:
                validate_deb_bytes(raw_bytes)
                deb_bytes = raw_bytes
            else:
                deb_bytes = extract_deb_from_zip(raw_bytes)
            result = await self._stage_and_install(deb_bytes)
            result["head_sha"] = info.head_sha
            result["artifact_id"] = info.artifact_id
            result["source"] = info.source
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
    def _github_headers(token: Optional[str] = None) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bookoo-lm-pi-ota",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    @classmethod
    def _fetch_latest_release_meta_sync(
        cls,
        repo: str,
        current_version: str = __version__,
    ) -> GithubArtifactInfo:
        url = f"https://api.github.com/repos/{repo}/releases/latest"
        req = urllib.request.Request(url, headers=cls._github_headers(None))
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise OtaError(
                    f"No public GitHub Release found for {repo} (save a read-only Actions PAT for private/CI builds)"
                ) from exc
            raise OtaError(f"GitHub Release API error ({exc.code}): {exc.reason}") from exc
        except Exception as exc:
            raise OtaError(f"GitHub Release request failed: {exc}") from exc

        assets = list(body.get("assets") or [])
        deb_asset: Optional[dict[str, Any]] = None
        deb_version: Optional[str] = None
        for asset in assets:
            name = str(asset.get("name") or "")
            m = _DEB_VERSION_RE.search(name)
            if m and asset.get("browser_download_url"):
                deb_asset = asset
                deb_version = m.group(1)
                break
        if deb_asset is None:
            raise OtaError(f"Latest GitHub Release in {repo} has no {EXPECTED_PACKAGE}_*.deb asset")

        tag = str(body.get("tag_name") or "").strip()
        if not deb_version:
            tm = _TAG_VERSION_RE.match(tag)
            if tm:
                deb_version = tm.group(1)

        return GithubArtifactInfo(
            artifact_id=int(deb_asset.get("id") or body.get("id") or 0),
            name=str(deb_asset.get("name") or ARTIFACT_NAME),
            created_at=str(deb_asset.get("updated_at") or body.get("published_at") or ""),
            size_bytes=int(deb_asset.get("size") or 0),
            head_sha=tag or "release",
            download_url=str(deb_asset["browser_download_url"]),
            version=deb_version,
            update_available=is_newer_version(deb_version, current_version),
            current_version=current_version,
            is_raw_deb=True,
            source="release",
        )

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

    @staticmethod
    def _extract_version_from_artifacts(
        artifacts: list[dict[str, Any]],
        latest: dict[str, Any],
    ) -> Optional[str]:
        """Extracts a release version from workflow_run.head_branch (for tag builds sharing head_sha)."""
        latest_wf = latest.get("workflow_run") or {}
        latest_branch = str(latest_wf.get("head_branch") or "").strip()
        m = _TAG_VERSION_RE.match(latest_branch)
        if m:
            return m.group(1)

        latest_sha = str(latest_wf.get("head_sha") or "").strip()
        if latest_sha:
            for item in artifacts:
                if item.get("expired"):
                    continue
                wf = item.get("workflow_run") or {}
                if str(wf.get("head_sha") or "").strip() != latest_sha:
                    continue
                branch = str(wf.get("head_branch") or "").strip()
                m = _TAG_VERSION_RE.match(branch)
                if m:
                    return m.group(1)
        return None

    @classmethod
    def _fetch_latest_artifact_meta_sync(
        cls,
        repo: str,
        token: str,
        current_version: str = __version__,
        cached_versions: Optional[dict[int, str]] = None,
    ) -> GithubArtifactInfo:
        url = f"https://api.github.com/repos/{repo}/actions/artifacts?name={ARTIFACT_NAME}&per_page=30"
        req = urllib.request.Request(url, headers=cls._github_headers(token))
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise OtaError(f"GitHub API error ({exc.code}): {exc.reason}") from exc
        except Exception as exc:
            raise OtaError(f"GitHub request failed: {exc}") from exc

        artifacts = list(body.get("artifacts") or [])
        latest = cls._select_latest_artifact(artifacts)
        if latest is None:
            raise OtaError(f"No active '{ARTIFACT_NAME}' artifacts found in {repo}")
        artifact_id = int(latest["id"])
        wf = latest.get("workflow_run") or {}
        sha = str(wf.get("head_sha") or "")[:7] or "unknown"
        download_url = str(latest["archive_download_url"])

        version: Optional[str] = None
        if cached_versions and artifact_id in cached_versions:
            version = cached_versions[artifact_id]
        if not version:
            version = cls._extract_version_from_artifacts(artifacts, latest)
        if not version:
            try:
                zip_bytes = cls._download_bytes_sync(download_url, token)
                version = extract_version_from_zip(zip_bytes)
            except OtaError as exc:
                log.debug("Could not inspect artifact zip for version: %s", exc)

        return GithubArtifactInfo(
            artifact_id=artifact_id,
            name=str(latest.get("name") or ARTIFACT_NAME),
            created_at=str(latest.get("created_at") or ""),
            size_bytes=int(latest.get("size_in_bytes") or 0),
            head_sha=sha,
            download_url=download_url,
            version=version,
            update_available=is_newer_version(version, current_version),
            current_version=current_version,
        )

    @classmethod
    def _download_bytes_sync(cls, url: str, token: Optional[str] = None) -> bytes:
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
