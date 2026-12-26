"""Safe tokenless OTA updater for BOOKOO LM Pi (GitHub Releases: Stable & Beta channels)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from . import __version__

log = logging.getLogger(__name__)

EXPECTED_PACKAGE = "bookoo-lm-pi"
EXPECTED_PACKAGES = frozenset({"bookoo-lm-pi", "brewbyproxy"})
DEFAULT_GITHUB_REPO = "BarYamin/bookoo-lm-pi"
TRUSTED_REPO_ALIASES = frozenset({"baryamin/bookoo-lm-pi", "baryamin/brewbyproxy"})
VALID_CHANNELS = ("stable", "beta")
DEFAULT_CHANNEL = "stable"
MAX_DEB_BYTES = 10 * 1024 * 1024
MAX_SUMS_BYTES = 65_536
OTA_STAGING_SUBDIR = "ota"
SHA256SUMS_NAME = "SHA256SUMS.txt"
DEFAULT_POLL_INTERVAL_SEC = 900.0
INITIAL_POLL_DELAY_SEC = 5.0

_TAG_VERSION_RE = re.compile(r"^v?(\d+\.\d+\.\d+(?:[-+._a-zA-Z0-9]*)?)$")
_DEB_VERSION_RE = re.compile(r"(?:^|/)(?:bookoo-lm-pi|brewbyproxy)_([^_/]+)_[^/]+\.deb$")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")


class OtaError(RuntimeError):
    """Raised when an OTA package fails validation, download, or scheduling."""


def normalize_channel(raw: Optional[str]) -> str:
    clean = (raw or "").strip().lower()
    return "beta" if clean in ("beta", "experimental", "prerelease", "pre") else "stable"


def is_prerelease_version(version: Optional[str]) -> bool:
    clean = (version or "").strip().lstrip("vV")
    return "-" in clean or "~" in clean


def parse_version_tuple(version: str) -> tuple[int, ...]:
    """Parses the numeric core of a version string like 'v1.5.27-beta.1' -> (1, 5, 27)."""
    clean = (version or "").strip()
    if clean.lower().startswith("v"):
        clean = clean[1:]
    core = re.split(r"[-+~]", clean, maxsplit=1)[0]
    nums = re.findall(r"\d+", core)
    return tuple(int(n) for n in nums)


def parse_version_key(version: str) -> tuple[tuple[int, ...], int, tuple[tuple[int, Any], ...]]:
    """Returns a SemVer-aware sort key where prereleases sort below their final release.

    Example ordering: 1.5.26 < 1.5.27-beta.1 < 1.5.27-beta.2 < 1.5.27
    """
    clean = (version or "").strip()
    if clean.lower().startswith("v"):
        clean = clean[1:]
    # Strip build metadata (+...)
    clean = clean.split("+", 1)[0]
    parts = re.split(r"[-~]", clean, maxsplit=1)
    core = parse_version_tuple(parts[0])
    # Pad core to at least 3 segments for consistent comparison
    if len(core) < 3:
        core = core + (0,) * (3 - len(core))
    if len(parts) == 1 or not parts[1]:
        return (core, 1, ())
    pre_tokens: list[tuple[int, Any]] = []
    for tok in re.split(r"[._-]+", parts[1]):
        if not tok:
            continue
        if tok.isdigit():
            pre_tokens.append((1, int(tok)))
        else:
            pre_tokens.append((0, tok.lower()))
    return (core, 0, tuple(pre_tokens))


def is_newer_version(candidate: Optional[str], current: str = __version__) -> bool:
    """Returns True strictly when candidate parses to a higher SemVer than current."""
    if not candidate or not parse_version_tuple(candidate) or not parse_version_tuple(current):
        return False
    return parse_version_key(candidate) > parse_version_key(current)


@dataclass(frozen=True)
class GithubReleaseInfo:
    release_id: int
    name: str
    tag_name: str
    created_at: str
    size_bytes: int
    download_url: str
    sha256sums_url: Optional[str] = None
    version: Optional[str] = None
    prerelease: bool = False
    update_available: bool = False
    current_version: str = __version__
    channel: str = DEFAULT_CHANNEL

    def to_dict(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "name": self.name,
            "tag_name": self.tag_name,
            "created_at": self.created_at,
            "size_bytes": self.size_bytes,
            "version": self.version,
            "prerelease": self.prerelease,
            "update_available": self.update_available,
            "current_version": self.current_version,
            "channel": self.channel,
        }


def validate_deb_bytes(data: bytes) -> None:
    if not data:
        raise OtaError("Downloaded file is empty")
    if len(data) > MAX_DEB_BYTES:
        raise OtaError(f"Package too large ({len(data)} bytes; max {MAX_DEB_BYTES})")
    if not data.startswith(b"!<arch>\n"):
        raise OtaError("Invalid .deb archive (missing Debian ar header)")


def validate_release_asset_url(url: str, repo: str) -> None:
    """Ensures OTA download URLs strictly point to HTTPS GitHub Releases for the configured repo."""
    parsed = urllib.parse.urlparse(url or "")
    norm_repo = repo.strip("/").lower()
    allowed_repos = TRUSTED_REPO_ALIASES if norm_repo in TRUSTED_REPO_ALIASES else frozenset({norm_repo})
    allowed_prefixes = tuple(f"/{r}/releases/download/" for r in allowed_repos)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        raise OtaError(f"Refusing untrusted OTA download host: {url!r}")
    path_lower = parsed.path.lower()
    if ".." in path_lower.split("/") or not any(path_lower.startswith(p) for p in allowed_prefixes):
        raise OtaError(f"Refusing OTA asset outside {repo} releases: {url!r}")


def verify_sha256sums(deb_bytes: bytes, deb_name: str, sums_text: str) -> str:
    """Verifies deb_bytes against the matching filename entry in SHA256SUMS.txt (fail-closed)."""
    expected_hash: Optional[str] = None
    target = Path(deb_name).name
    for line in (sums_text or "").splitlines():
        m = _SHA256_LINE_RE.match(line.strip())
        if not m:
            continue
        digest, fname = m.group(1).lower(), Path(m.group(2).strip()).name
        if fname == target:
            expected_hash = digest
            break
    if not expected_hash:
        raise OtaError(f"SHA256SUMS.txt does not contain a checksum entry for '{target}'")
    actual_hash = hashlib.sha256(deb_bytes).hexdigest().lower()
    if not hmac.compare_digest(actual_hash, expected_hash):
        raise OtaError(
            f"SHA-256 mismatch for '{target}' (expected {expected_hash[:12]}..., got {actual_hash[:12]}...)"
        )
    return actual_hash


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
    if pkg not in EXPECTED_PACKAGES:
        allowed_list = ", ".join(sorted(EXPECTED_PACKAGES))
        raise OtaError(f"Refusing to install unrelated package '{pkg}' (expected one of: {allowed_list})")
    return pkg, version


async def trigger_detached_install(deb_path: Path) -> None:
    """Schedules apt-get install inside an independent systemd transient unit."""
    unit_name = f"bookoo-lm-ota-{int(time.time())}"
    install_script = (
        'sleep 1 && DEBIAN_FRONTEND=noninteractive apt-get install -y --allow-downgrades "$1" '
        '&& rm -f "$1"'
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemd-run",
            f"--unit={unit_name}",
            "--collect",
            "--description=BOOKOO LM Pi OTA Update",
            "/bin/sh",
            "-c",
            install_script,
            "--",
            str(deb_path),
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
    """Coordinates public GitHub Releases OTA polling (Stable & Beta channels) and detached installs."""

    def __init__(
        self,
        state_dir: Path,
        github_repo: str = DEFAULT_GITHUB_REPO,
        channel: str = DEFAULT_CHANNEL,
        current_version: str = __version__,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        initial_poll_delay_sec: float = INITIAL_POLL_DELAY_SEC,
    ) -> None:
        self._state_dir = state_dir
        self._github_repo = github_repo.strip() or DEFAULT_GITHUB_REPO
        self._channel = normalize_channel(channel)
        self._current_version = current_version
        self._poll_interval_sec = max(0.05, float(poll_interval_sec))
        self._initial_poll_delay_sec = max(0.0, float(initial_poll_delay_sec))
        self._lock = asyncio.Lock()
        self._check_lock = asyncio.Lock()
        self._latest_info: Optional[GithubReleaseInfo] = None
        self._last_checked_mono: Optional[float] = None
        self._last_error: Optional[str] = None
        self._checking: bool = False
        self._announced_release_id: Optional[int] = None
        self._poll_task: Optional[asyncio.Task[None]] = None
        self._poll_wake: Optional[asyncio.Event] = None
        self._stopping: bool = False

    @property
    def github_repo(self) -> str:
        return self._github_repo

    @property
    def channel(self) -> str:
        return self._channel

    @property
    def poll_interval_sec(self) -> float:
        return self._poll_interval_sec

    def set_channel(self, channel: str) -> str:
        normalized = normalize_channel(channel)
        if normalized != self._channel:
            self._channel = normalized
            self._latest_info = None
            self._last_checked_mono = None
            self._last_error = None
            self._announced_release_id = None
            log.info("OTA update channel set to: %s", self._channel)
            if self._poll_wake is not None:
                self._poll_wake.set()
        return self._channel

    def get_cached_status(self) -> dict[str, Any]:
        """Returns non-blocking cached GitHub Releases OTA status for /api/status & SSE."""
        ago: Optional[int] = None
        if self._last_checked_mono is not None:
            ago = int(max(0.0, time.monotonic() - self._last_checked_mono))
        return {
            "github_repo": self._github_repo,
            "channel": self._channel,
            "current_version": self._current_version,
            "checking": self._checking,
            "latest_version": self._latest_info.version if self._latest_info else None,
            "latest_prerelease": bool(self._latest_info.prerelease) if self._latest_info else False,
            "update_available": bool(self._latest_info and self._latest_info.update_available),
            "release": self._latest_info.to_dict() if self._latest_info else None,
            "last_checked_ago_s": ago,
            "last_error": self._last_error,
            "poll_interval_s": int(round(self._poll_interval_sec)),
        }

    def start_polling(self) -> None:
        """Starts the background GitHub Releases OTA version-check poller."""
        if self._poll_task is not None and not self._poll_task.done():
            return
        self._stopping = False
        self._poll_wake = asyncio.Event()
        self._poll_task = asyncio.create_task(self._poll_loop(), name="ota-github-poll")

    async def stop_polling(self) -> None:
        """Stops the background GitHub Releases OTA poller cleanly."""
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
            due = (
                self._last_checked_mono is None
                or (time.monotonic() - self._last_checked_mono) >= self._poll_interval_sec - 0.01
            )
            if due:
                try:
                    await self.check_github_latest(source="poll")
                except OtaError as exc:
                    log.debug("Background OTA release check failed: %s", exc)
                except Exception as exc:
                    log.debug("Unexpected background OTA release error: %s", exc)

            if self._stopping:
                break
            if self._last_checked_mono is not None:
                elapsed = max(0.0, time.monotonic() - self._last_checked_mono)
                wait_s = max(0.05, self._poll_interval_sec - elapsed)
            else:
                wait_s = self._poll_interval_sec
            try:
                await asyncio.wait_for(self._poll_wake.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass

    async def check_github_latest(self, source: str = "manual") -> GithubReleaseInfo:
        """Checks GitHub Releases for the active channel (stable or beta)."""
        active_channel = self._channel
        async with self._check_lock:
            self._checking = True
            try:
                info = await asyncio.to_thread(
                    self._fetch_latest_release_meta_sync,
                    self._github_repo,
                    active_channel,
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

            self._latest_info = info
            self._last_checked_mono = time.monotonic()
            self._last_error = None
            if self._poll_wake is not None and source != "poll":
                self._poll_wake.set()
            if info.update_available and self._announced_release_id != info.release_id:
                self._announced_release_id = info.release_id
                log.info(
                    "GitHub OTA update available (%s): v%s (installed v%s)",
                    info.channel,
                    info.version or "unknown",
                    self._current_version,
                )
            return info

    async def install_from_github(self, force: bool = False) -> dict[str, Any]:
        async with self._lock:
            info = await self.check_github_latest(source="install")
            if not info.update_available and not force:
                ver_label = f"v{info.version}" if info.version else "unknown"
                raise OtaError(
                    f"Already up to date (installed v{self._current_version}, latest {info.channel} is {ver_label})"
                )
            validate_release_asset_url(info.download_url, self._github_repo)
            if not info.sha256sums_url:
                raise OtaError(
                    f"Release {info.tag_name} is missing {SHA256SUMS_NAME}; refusing unverified OTA install"
                )
            validate_release_asset_url(info.sha256sums_url, self._github_repo)
            log.info(
                "Downloading GitHub %s release %s (version=%s, tag=%s)...",
                info.channel,
                info.name,
                info.version or "unknown",
                info.tag_name,
            )
            deb_bytes = await asyncio.to_thread(self._download_bytes_sync, info.download_url)
            validate_deb_bytes(deb_bytes)
            sums_bytes = await asyncio.to_thread(self._download_bytes_sync, info.sha256sums_url, MAX_SUMS_BYTES)
            verified_sha = verify_sha256sums(deb_bytes, info.name, sums_bytes.decode("utf-8", errors="replace"))
            log.info("Verified OTA SHA-256 for %s (%s...)", info.name, verified_sha[:12])
            result = await self._stage_and_install(deb_bytes)
            result["tag_name"] = info.tag_name
            result["channel"] = info.channel
            result["prerelease"] = info.prerelease
            result["sha256"] = verified_sha
            return result

    async def _stage_and_install(self, deb_bytes: bytes) -> dict[str, Any]:
        ota_dir = self._state_dir / OTA_STAGING_SUBDIR
        ota_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(ota_dir, 0o700)
        except OSError:
            pass
        for stale in ota_dir.glob("*.deb"):
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass
        deb_path = ota_dir / f"bookoo-lm-pi-ota-{os.getpid()}-{secrets.token_hex(6)}.deb"
        fd = os.open(deb_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(deb_bytes)
        except Exception:
            deb_path.unlink(missing_ok=True)
            raise
        try:
            pkg, version = await inspect_deb_package(deb_path)
        except Exception:
            deb_path.unlink(missing_ok=True)
            raise
        await trigger_detached_install(deb_path)
        return {
            "ok": True,
            "package": pkg,
            "version": version,
            "status": "installing",
        }

    @staticmethod
    def _github_headers() -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bookoo-lm-pi-ota",
        }

    @staticmethod
    def _parse_release_entry(
        body: dict[str, Any],
        channel: str,
        current_version: str,
    ) -> Optional[GithubReleaseInfo]:
        if body.get("draft"):
            return None
        assets = list(body.get("assets") or [])
        deb_asset: Optional[dict[str, Any]] = None
        deb_version: Optional[str] = None
        sums_url: Optional[str] = None
        for asset in assets:
            name = str(asset.get("name") or "")
            dl = str(asset.get("browser_download_url") or "")
            if not dl:
                continue
            if name == SHA256SUMS_NAME and sums_url is None:
                sums_url = dl
            m = _DEB_VERSION_RE.search(name)
            if m and deb_asset is None:
                deb_asset = asset
                deb_version = m.group(1)
        if deb_asset is None:
            return None

        tag = str(body.get("tag_name") or "").strip()
        if not deb_version:
            tm = _TAG_VERSION_RE.match(tag)
            if tm:
                deb_version = tm.group(1)
        prerelease = bool(body.get("prerelease")) or is_prerelease_version(deb_version or tag)
        # Allow both forward upgrades AND 1-click switch back from a beta prerelease to stable
        can_install = is_newer_version(deb_version, current_version) or (
            channel == "stable"
            and is_prerelease_version(current_version)
            and not prerelease
            and bool(deb_version)
            and deb_version != current_version
        )
        return GithubReleaseInfo(
            release_id=int(deb_asset.get("id") or body.get("id") or 0),
            name=str(deb_asset.get("name") or EXPECTED_PACKAGE),
            tag_name=tag or (f"v{deb_version}" if deb_version else "release"),
            created_at=str(deb_asset.get("updated_at") or body.get("published_at") or ""),
            size_bytes=int(deb_asset.get("size") or 0),
            download_url=str(deb_asset["browser_download_url"]),
            sha256sums_url=sums_url,
            version=deb_version,
            prerelease=prerelease,
            update_available=can_install,
            current_version=current_version,
            channel=channel,
        )

    @classmethod
    def _select_beta_release(
        cls,
        releases: list[dict[str, Any]],
        current_version: str,
    ) -> Optional[GithubReleaseInfo]:
        """Picks the highest SemVer release (including prereleases) that ships a .deb asset."""
        candidates: list[GithubReleaseInfo] = []
        for item in releases:
            if not isinstance(item, dict):
                continue
            parsed = cls._parse_release_entry(item, channel="beta", current_version=current_version)
            if parsed is not None and parsed.version:
                candidates.append(parsed)
        if not candidates:
            return None
        return max(
            candidates,
            key=lambda r: (parse_version_key(r.version or "0.0.0"), r.created_at, r.release_id),
        )

    @classmethod
    def _fetch_latest_release_meta_sync(
        cls,
        repo: str,
        channel: str = DEFAULT_CHANNEL,
        current_version: str = __version__,
    ) -> GithubReleaseInfo:
        norm_ch = normalize_channel(channel)
        if norm_ch == "beta":
            url = f"https://api.github.com/repos/{repo}/releases?per_page=20"
        else:
            url = f"https://api.github.com/repos/{repo}/releases/latest"
        req = urllib.request.Request(url, headers=cls._github_headers())
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise OtaError(f"No public GitHub {norm_ch} release found for {repo}") from exc
            raise OtaError(f"GitHub Releases API error ({exc.code}): {exc.reason}") from exc
        except Exception as exc:
            raise OtaError(f"GitHub Releases request failed: {exc}") from exc

        if norm_ch == "beta":
            if not isinstance(body, list):
                raise OtaError(f"Unexpected GitHub Releases response for {repo}")
            chosen = cls._select_beta_release(body, current_version=current_version)
            if chosen is None:
                raise OtaError(f"No releases with a {EXPECTED_PACKAGE}_*.deb asset found in {repo}")
            return chosen

        if not isinstance(body, dict):
            raise OtaError(f"Unexpected GitHub Release response for {repo}")
        chosen = cls._parse_release_entry(body, channel="stable", current_version=current_version)
        if chosen is None:
            raise OtaError(f"Latest stable release in {repo} has no {EXPECTED_PACKAGE}_*.deb asset")
        return chosen

    @classmethod
    def _download_bytes_sync(cls, url: str, max_bytes: int = MAX_DEB_BYTES) -> bytes:
        req = urllib.request.Request(url, headers=cls._github_headers())
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read(max_bytes + 1)
        except urllib.error.HTTPError as exc:
            raise OtaError(f"Release download failed ({exc.code}): {exc.reason}") from exc
        except Exception as exc:
            raise OtaError(f"Release download error: {exc}") from exc
        if len(data) > max_bytes:
            raise OtaError("Downloaded release exceeds size limit")
        return data
