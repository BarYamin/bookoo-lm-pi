"""Unit tests for GitHub Releases OTA, changelog extraction, scale FW checker, and HACS manifest/SSE."""

from __future__ import annotations

import asyncio
import sys

import pytest

from bookoo_lm_pi import acaia_protocol as acaia
from bookoo_lm_pi import bookoo_protocol as bookoo
from bookoo_lm_pi.bluez_gatt import (
    GATT_CHAR_IFACE,
    GATT_SERVICE_IFACE,
    FastLmzAdvertisement,
    LmzAdvertisement,
    build_lmz_adv_payloads,
    build_lunar_gatt_app,
)
from bookoo_lm_pi.state_machine import BridgeSession


def test_ota_validation_and_channel_normalization(tmp_path) -> None:
    from bookoo_lm_pi.ota_updater import (
        OtaError,
        OtaUpdater,
        normalize_channel,
        validate_deb_bytes,
    )

    with pytest.raises(OtaError):
        validate_deb_bytes(b"")
    with pytest.raises(OtaError):
        validate_deb_bytes(b"plain text")
    validate_deb_bytes(b"!<arch>\nvalid")

    assert normalize_channel("stable") == "stable"
    assert normalize_channel("beta") == "beta"
    assert normalize_channel("experimental") == "beta"
    assert normalize_channel("unknown") == "stable"

    updater = OtaUpdater(state_dir=tmp_path)
    assert updater.channel == "stable"
    assert updater.set_channel("beta") == "beta"
    assert updater.channel == "beta"
    assert updater.set_channel("stable") == "stable"


def test_ha_custom_component_manifest_and_sse_parser() -> None:
    import importlib.util
    import json
    from pathlib import Path

    from bookoo_lm_pi import __version__

    repo_root = Path(__file__).resolve().parent.parent
    comp_dir = repo_root / "custom_components" / "bookoo_lm_pi"

    manifest = json.loads((comp_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["domain"] == "bookoo_lm_pi"
    assert manifest["iot_class"] == "local_push"
    assert manifest["config_flow"] is True
    assert manifest["requirements"] == []
    assert manifest["version"] == __version__

    # Verify JSON localization & HACS metadata parse cleanly
    strings = json.loads((comp_dir / "strings.json").read_text(encoding="utf-8"))
    en = json.loads((comp_dir / "translations" / "en.json").read_text(encoding="utf-8"))
    assert strings == en
    hacs = json.loads((repo_root / "hacs.json").read_text(encoding="utf-8"))
    assert hacs["name"] == "BOOKOO LM Bridge"

    # Import pure-Python sse_parser without requiring homeassistant package
    spec = importlib.util.spec_from_file_location("sse_parser", comp_dir / "sse_parser.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.normalize_base_url("bookoo-bridge.local/") == "http://bookoo-bridge.local"
    assert mod.normalize_base_url("http://192.168.0.50:8080/") == "http://192.168.0.50:8080"
    assert mod.parse_sse_data_line(b": keepalive\n") is None
    assert mod.parse_sse_data_line(b"event: status\n") is None
    assert mod.parse_sse_data_line(b"data: not-json\n") is None

    parsed = mod.parse_sse_data_line(
        b'data: {"bookoo":{"grams":24.1,"flow_gps":1.8},"mini":{"connected":true}}\n'
    )
    assert parsed is not None
    assert parsed["bookoo"]["grams"] == 24.1
    assert parsed["mini"]["connected"] is True


def test_ota_updater_beta_channel_picks_highest_semver_and_skips_drafts() -> None:
    from bookoo_lm_pi.ota_updater import OtaUpdater

    releases = [
        {
            "id": 10,
            "tag_name": "v1.5.26",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-12-22T10:00:00Z",
            "assets": [
                {
                    "id": 100,
                    "name": "bookoo-lm-pi_1.5.26_all.deb",
                    "size": 86000,
                    "browser_download_url": "https://example.invalid/1.5.26.deb",
                }
            ],
        },
        {
            "id": 11,
            "tag_name": "v1.6.0-beta.2",
            "draft": False,
            "prerelease": True,
            "published_at": "2026-12-22T11:00:00Z",
            "assets": [
                {
                    "id": 101,
                    "name": "bookoo-lm-pi_1.6.0-beta.2_all.deb",
                    "size": 87000,
                    "browser_download_url": "https://example.invalid/1.6.0-beta.2.deb",
                }
            ],
        },
        {
            "id": 12,
            "tag_name": "v1.6.0-beta.1",
            "draft": False,
            "prerelease": True,
            "published_at": "2026-12-22T12:00:00Z",
            "assets": [
                {
                    "id": 102,
                    "name": "bookoo-lm-pi_1.6.0-beta.1_all.deb",
                    "size": 86500,
                    "browser_download_url": "https://example.invalid/1.6.0-beta.1.deb",
                }
            ],
        },
        {
            "id": 13,
            "tag_name": "v2.0.0-beta.1",
            "draft": True,
            "prerelease": True,
            "published_at": "2026-12-22T13:00:00Z",
            "assets": [
                {
                    "id": 103,
                    "name": "bookoo-lm-pi_2.0.0-beta.1_all.deb",
                    "size": 88000,
                    "browser_download_url": "https://example.invalid/2.0.0-beta.1.deb",
                }
            ],
        },
    ]
    chosen = OtaUpdater._select_beta_release(releases, current_version="1.5.26")
    assert chosen is not None
    assert chosen.version == "1.6.0-beta.2"
    assert chosen.prerelease is True
    assert chosen.update_available is True


def test_ota_version_comparison_and_prerelease_ordering() -> None:
    from bookoo_lm_pi.ota_updater import (
        is_newer_version,
        is_prerelease_version,
        parse_version_tuple,
    )

    assert parse_version_tuple("v1.3.5") == (1, 3, 5)
    assert parse_version_tuple("1.10.2-beta.1") == (1, 10, 2)
    assert is_prerelease_version("1.5.27-beta.1") is True
    assert is_prerelease_version("1.5.27") is False
    assert is_newer_version("1.3.6", "1.3.5") is True
    assert is_newer_version("1.10.0", "1.9.9") is True
    assert is_newer_version("1.5.27-beta.1", "1.5.26") is True
    assert is_newer_version("1.5.27-beta.2", "1.5.27-beta.1") is True
    assert is_newer_version("1.5.27", "1.5.27-beta.2") is True
    assert is_newer_version("1.5.27-beta.1", "1.5.27") is False
    assert is_newer_version("1.3.5", "1.3.5") is False
    assert is_newer_version("1.3.4", "1.3.5") is False
    assert is_newer_version(None, "1.3.5") is False


@pytest.mark.asyncio
async def test_ota_polling_manual_bypass_and_pull_gating(tmp_path) -> None:
    from bookoo_lm_pi.ota_updater import (
        DEFAULT_POLL_INTERVAL_SEC,
        GithubReleaseInfo,
        OtaError,
        OtaUpdater,
    )
    from bookoo_lm_pi.web_server import PORTAL_HTML, WebPortalServer

    # Portal HTML omits manual upload & PAT input, exposes Release channel selector, and gates Pull & Install
    assert 'id="otaFile"' not in PORTAL_HTML
    assert 'id="ghToken"' not in PORTAL_HTML
    assert "saveGhToken" not in PORTAL_HTML
    assert "/api/ota/github/token" not in PORTAL_HTML
    assert 'id="otaChannelSel"' in PORTAL_HTML
    assert 'id="ghPullBtn" onclick="pullGithub()" disabled' in PORTAL_HTML
    assert "const updAvail = !!d.ota.update_available;" in PORTAL_HTML
    assert "Pull & Install v${latestVer}" in PORTAL_HTML
    assert 'id="ghUpdateStatus"' in PORTAL_HTML
    assert DEFAULT_POLL_INTERVAL_SEC == pytest.approx(900.0)

    k1 = WebPortalServer._event_change_key({"bookoo": {}, "mini": {}, "ota": {"channel": "stable", "latest_version": "1.3.5", "update_available": False}})
    k2 = WebPortalServer._event_change_key({"bookoo": {}, "mini": {}, "ota": {"channel": "beta", "latest_version": "1.3.5", "update_available": False}})
    k3 = WebPortalServer._event_change_key({"bookoo": {}, "mini": {}, "ota": {"channel": "beta", "latest_version": "1.3.6-beta.1", "update_available": True}})
    assert k1 != k2 and k2 != k3

    # Background polling detects updates and manual check bypasses poll interval
    fetch_calls = 0
    current_remote = {"version": "1.3.5", "release_id": 500}

    def fake_fetch(repo: str, channel: str = "stable", current_version: str = "1.3.5") -> GithubReleaseInfo:
        nonlocal fetch_calls
        fetch_calls += 1
        ver = str(current_remote["version"])
        return GithubReleaseInfo(
            release_id=int(current_remote["release_id"]),
            name=f"bookoo-lm-pi_{ver}_all.deb",
            tag_name=f"v{ver}",
            created_at="2026-12-08T18:00:00Z",
            size_bytes=45000,
            download_url=f"https://example.invalid/{ver}.deb",
            version=ver,
            prerelease=("-" in ver),
            update_available=(ver != current_version),
            current_version=current_version,
            channel=channel,
        )

    updater = OtaUpdater(
        state_dir=tmp_path,
        current_version="1.3.5",
        poll_interval_sec=0.08,
        initial_poll_delay_sec=0.01,
    )
    updater._fetch_latest_release_meta_sync = fake_fetch  # type: ignore[method-assign]
    updater.start_polling()
    try:
        await asyncio.sleep(0.05)
        assert fetch_calls >= 1
        st = updater.get_cached_status()
        assert st["channel"] == "stable"
        assert st["latest_version"] == "1.3.5"
        assert st["update_available"] is False

        # Installing when already up to date must be refused
        with pytest.raises(OtaError, match="Already up to date"):
            await updater.install_from_github()

        # Simulate a newer release published; manual check bypasses poll timer immediately
        current_remote["version"] = "1.3.6"
        current_remote["release_id"] = 501
        info = await updater.check_github_latest(source="manual")
        assert info.version == "1.3.6"
        assert info.update_available is True
        st2 = updater.get_cached_status()
        assert st2["latest_version"] == "1.3.6"
        assert st2["update_available"] is True

        calls_before = fetch_calls
        await asyncio.sleep(0.12)
        assert fetch_calls > calls_before
    finally:
        await updater.stop_polling()


@pytest.mark.asyncio
async def test_ota_stable_and_beta_channel_install_and_rollback(tmp_path) -> None:
    from bookoo_lm_pi.ota_updater import (
        DEFAULT_POLL_INTERVAL_SEC,
        GithubReleaseInfo,
        OtaUpdater,
    )

    updater = OtaUpdater(
        state_dir=tmp_path,
        channel="beta",
        current_version="1.5.26",
        poll_interval_sec=DEFAULT_POLL_INTERVAL_SEC,
    )
    assert updater.channel == "beta"
    st0 = updater.get_cached_status()
    assert st0["channel"] == "beta"
    assert st0["poll_interval_s"] == 900

    import hashlib

    fake_deb = b"!<arch>\nfake-deb-payload"
    fake_sha = hashlib.sha256(fake_deb).hexdigest()
    fake_sums = f"{fake_sha}  bookoo-lm-pi_1.6.0-beta.1_all.deb\n".encode("utf-8")

    def fake_release_fetch(repo: str, channel: str = "stable", current_version: str = "1.5.26") -> GithubReleaseInfo:
        if channel == "beta":
            return GithubReleaseInfo(
                release_id=9001,
                name="bookoo-lm-pi_1.6.0-beta.1_all.deb",
                tag_name="v1.6.0-beta.1",
                created_at="2026-12-22T12:00:00Z",
                size_bytes=85000,
                download_url="https://github.com/BarYamin/bookoo-lm-pi/releases/download/v1.6.0-beta.1/bookoo-lm-pi_1.6.0-beta.1_all.deb",
                sha256sums_url="https://github.com/BarYamin/bookoo-lm-pi/releases/download/v1.6.0-beta.1/SHA256SUMS.txt",
                version="1.6.0-beta.1",
                prerelease=True,
                update_available=True,
                current_version=current_version,
                channel="beta",
            )
        return GithubReleaseInfo(
            release_id=9000,
            name="bookoo-lm-pi_1.5.27_all.deb",
            tag_name="v1.5.27",
            created_at="2026-12-22T11:00:00Z",
            size_bytes=85000,
            download_url="https://github.com/BarYamin/bookoo-lm-pi/releases/download/v1.5.27/bookoo-lm-pi_1.5.27_all.deb",
            sha256sums_url="https://github.com/BarYamin/bookoo-lm-pi/releases/download/v1.5.27/SHA256SUMS.txt",
            version="1.5.27",
            prerelease=False,
            update_available=True,
            current_version=current_version,
            channel="stable",
        )

    staged: list[bytes] = []

    async def fake_stage(deb_bytes: bytes) -> dict[str, object]:
        staged.append(deb_bytes)
        return {"ok": True, "package": "bookoo-lm-pi", "version": "1.6.0-beta.1", "status": "installing"}

    def fake_download(url: str, max_bytes: int = 10 * 1024 * 1024) -> bytes:
        return fake_sums if url.endswith("SHA256SUMS.txt") else fake_deb

    updater._fetch_latest_release_meta_sync = fake_release_fetch  # type: ignore[method-assign]
    updater._download_bytes_sync = fake_download  # type: ignore[method-assign]
    updater._stage_and_install = fake_stage  # type: ignore[method-assign]

    info = await updater.check_github_latest(source="manual")
    assert info.channel == "beta"
    assert info.prerelease is True
    assert info.version == "1.6.0-beta.1"
    assert info.update_available is True

    res = await updater.install_from_github()
    assert res["ok"] is True
    assert res["channel"] == "beta"
    assert res["tag_name"] == "v1.6.0-beta.1"
    assert res["sha256"] == fake_sha
    assert staged == [fake_deb]

    # Beta user switching back to stable can roll back cleanly to stable release
    stable_entry = {
        "id": 9000,
        "tag_name": "v1.5.27",
        "draft": False,
        "prerelease": False,
        "published_at": "2026-12-22T11:00:00Z",
        "assets": [
            {
                "id": 9000,
                "name": "bookoo-lm-pi_1.5.27_all.deb",
                "size": 85000,
                "browser_download_url": "https://example.invalid/1.5.27.deb",
            }
        ],
    }
    parsed_back = OtaUpdater._parse_release_entry(stable_entry, channel="stable", current_version="1.6.0-beta.1")
    assert parsed_back is not None
    assert parsed_back.update_available is True


def test_extract_changelog_script_formats_stable_and_beta_notes(tmp_path) -> None:
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "packaging" / "extract-changelog.py"
    spec = importlib.util.spec_from_file_location("extract_changelog", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    sample_md = tmp_path / "CHANGELOG.md"
    sample_md.write_text(
        "# Changelog\n\n"
        "## [Unreleased]\n\n"
        "### Added\n- New beta tweak\n\n"
        "## [1.5.28] - 2026-12-23\n\n"
        "### Changed\n- Skip redundant brew-start TARE\n\n"
        "[1.5.28]: https://github.com/BarYamin/bookoo-lm-pi/compare/v1.5.27...v1.5.28\n",
        encoding="utf-8",
    )

    stable_notes = mod.build_release_notes(
        tag="v1.5.28",
        changelog_path=sample_md,
        channel="stable",
        prev_tag="v1.5.27",
    )
    assert "### Changed" in stable_notes
    assert "Skip redundant brew-start TARE" in stable_notes
    assert "install-deb.sh | sudo bash" in stable_notes
    assert "compare/v1.5.27...v1.5.28" in stable_notes
    assert "[1.5.28]:" not in stable_notes

    beta_notes = mod.build_release_notes(
        tag="v1.5.29-beta.1",
        changelog_path=sample_md,
        channel="beta",
        prev_tag="v1.5.28",
    )
    assert "Beta (Experimental) Release" in beta_notes
    assert "New beta tweak" in beta_notes
    assert "CHANNEL=beta bash" in beta_notes
    assert "compare/v1.5.28...v1.5.29-beta.1" in beta_notes


@pytest.mark.asyncio
async def test_ota_hardening_url_checksum_and_private_staging(tmp_path) -> None:
    import hashlib
    from bookoo_lm_pi.ota_updater import (
        GithubReleaseInfo,
        OtaError,
        OtaUpdater,
        validate_release_asset_url,
        verify_sha256sums,
    )

    # 1. URL host & repo prefix enforcement
    validate_release_asset_url(
        "https://github.com/BarYamin/bookoo-lm-pi/releases/download/v1.5.29/bookoo-lm-pi_1.5.29_all.deb",
        "BarYamin/bookoo-lm-pi",
    )
    with pytest.raises(OtaError, match="untrusted OTA download host"):
        validate_release_asset_url("https://evil.example/bookoo-lm-pi_1.5.29_all.deb", "BarYamin/bookoo-lm-pi")
    with pytest.raises(OtaError, match="outside BarYamin/bookoo-lm-pi releases"):
        validate_release_asset_url(
            "https://github.com/attacker/fork/releases/download/v1.5.29/bookoo-lm-pi_1.5.29_all.deb",
            "BarYamin/bookoo-lm-pi",
        )

    # 2. Fail-closed SHA256SUMS.txt verification
    payload = b"!<arch>\nvalid-deb-bytes"
    good_sha = hashlib.sha256(payload).hexdigest()
    assert verify_sha256sums(payload, "bookoo-lm-pi_1.5.29_all.deb", f"{good_sha}  bookoo-lm-pi_1.5.29_all.deb\n") == good_sha
    with pytest.raises(OtaError, match="SHA-256 mismatch"):
        verify_sha256sums(b"!<arch>\ntampered", "bookoo-lm-pi_1.5.29_all.deb", f"{good_sha}  bookoo-lm-pi_1.5.29_all.deb\n")
    with pytest.raises(OtaError, match="does not contain a checksum entry"):
        verify_sha256sums(payload, "bookoo-lm-pi_1.5.29_all.deb", f"{good_sha}  other.deb\n")

    # 3. Missing SHA256SUMS.txt in release fails closed
    updater = OtaUpdater(state_dir=tmp_path, current_version="1.5.28")
    updater._fetch_latest_release_meta_sync = lambda repo, ch, cur: GithubReleaseInfo(  # type: ignore[method-assign]
        release_id=1,
        name="bookoo-lm-pi_1.5.29_all.deb",
        tag_name="v1.5.29",
        created_at="2026-12-24T00:00:00Z",
        size_bytes=len(payload),
        download_url="https://github.com/BarYamin/bookoo-lm-pi/releases/download/v1.5.29/bookoo-lm-pi_1.5.29_all.deb",
        sha256sums_url=None,
        version="1.5.29",
        update_available=True,
        current_version=cur,
        channel=ch,
    )
    with pytest.raises(OtaError, match="missing SHA256SUMS.txt"):
        await updater.install_from_github()


async def test_ota_dual_repo_and_brewbyproxy_package_migration_prep(tmp_path, monkeypatch) -> None:
    from bookoo_lm_pi.ota_updater import (
        OtaError,
        OtaUpdater,
        inspect_deb_package,
        validate_release_asset_url,
    )

    # 1. Both BarYamin/bookoo-lm-pi and BarYamin/BrewByProxy URLs pass when configured with either slug
    validate_release_asset_url(
        "https://github.com/BarYamin/BrewByProxy/releases/download/v2.0.0/brewbyproxy_2.0.0_all.deb",
        "BarYamin/bookoo-lm-pi",
    )
    validate_release_asset_url(
        "https://github.com/BarYamin/bookoo-lm-pi/releases/download/v1.5.35/bookoo-lm-pi_1.5.35_all.deb",
        "BarYamin/BrewByProxy",
    )
    # Still strictly fail-closed for third-party repos, custom forks, and path traversal
    with pytest.raises(OtaError, match="outside BarYamin/bookoo-lm-pi releases"):
        validate_release_asset_url(
            "https://github.com/attacker/BrewByProxy/releases/download/v2.0.0/brewbyproxy_2.0.0_all.deb",
            "BarYamin/bookoo-lm-pi",
        )
    with pytest.raises(OtaError, match="outside someone/fork releases"):
        validate_release_asset_url(
            "https://github.com/BarYamin/BrewByProxy/releases/download/v2.0.0/brewbyproxy_2.0.0_all.deb",
            "someone/fork",
        )
    with pytest.raises(OtaError, match="outside BarYamin/bookoo-lm-pi releases"):
        validate_release_asset_url(
            "https://github.com/BarYamin/BrewByProxy/releases/download/../evil/brewbyproxy_2.0.0_all.deb",
            "BarYamin/bookoo-lm-pi",
        )

    # 2. Release parser recognizes future brewbyproxy_*.deb assets
    rel = OtaUpdater._parse_release_entry(
        {
            "id": 99,
            "tag_name": "v2.0.0",
            "prerelease": False,
            "published_at": "2026-12-27T00:00:00Z",
            "assets": [
                {
                    "id": 101,
                    "name": "brewbyproxy_2.0.0_all.deb",
                    "size": 123456,
                    "browser_download_url": "https://github.com/BarYamin/BrewByProxy/releases/download/v2.0.0/brewbyproxy_2.0.0_all.deb",
                },
                {
                    "id": 102,
                    "name": "SHA256SUMS.txt",
                    "size": 95,
                    "browser_download_url": "https://github.com/BarYamin/BrewByProxy/releases/download/v2.0.0/SHA256SUMS.txt",
                },
            ],
        },
        channel="stable",
        current_version="1.5.35",
    )
    assert rel is not None
    assert rel.version == "2.0.0"
    assert rel.name == "brewbyproxy_2.0.0_all.deb"
    assert rel.update_available is True

    # 3. inspect_deb_package accepts both bookoo-lm-pi and brewbyproxy, rejects unrelated packages
    class _FakeProc:
        def __init__(self, out: bytes) -> None:
            self.returncode = 0
            self._out = out

        async def communicate(self):
            return self._out, b""

    outputs = iter([b"bookoo-lm-pi\t1.5.35\n", b"brewbyproxy\t2.0.0\n", b"unrelated-pkg\t1.0.0\n"])

    async def _fake_exec(*args, **kwargs):
        return _FakeProc(next(outputs))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    assert await inspect_deb_package(tmp_path / "a.deb") == ("bookoo-lm-pi", "1.5.35")
    assert await inspect_deb_package(tmp_path / "b.deb") == ("brewbyproxy", "2.0.0")
    with pytest.raises(OtaError, match="unrelated package 'unrelated-pkg'"):
        await inspect_deb_package(tmp_path / "c.deb")


def _build_synthetic_dfu_zip(fw_version: int) -> bytes:
    import io
    import zipfile

    def _varint(n: int) -> bytes:
        out = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            if n:
                out.append(b | 0x80)
            else:
                out.append(b)
                return bytes(out)

    def _len_field(fn: int, payload: bytes) -> bytes:
        return bytes([(fn << 3) | 2]) + _varint(len(payload)) + payload

    # InitCommand.fw_version (field 1, varint)
    init_cmd = bytes([(1 << 3) | 0]) + _varint(fw_version)
    # Command.init (field 2, bytes)
    cmd = _len_field(2, init_cmd)
    # SignedCommand.command (field 1, bytes)
    signed = _len_field(1, cmd)
    # Packet.signed_command (field 2, bytes)
    pkt = _len_field(2, signed)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("application.dat", pkt)
        zf.writestr("manifest.json", '{"manifest":{"application":{"dat_file":"application.dat"}}}')
    return buf.getvalue()


async def test_scale_firmware_checker_mini_ultra_etag_and_portal_endpoint() -> None:
    import json
    from bookoo_lm_pi.scale_fw_checker import (
        MINI_VERSION_API_URL,
        ScaleFirmwareChecker,
        ULTRA_DFU_ZIP_URL,
        _https_get_ipv4,
        parse_dfu_fw_version,
    )
    from bookoo_lm_pi.web_server import PortalCallbacks, WebPortalServer

    # 1. Host allow-list rejects untrusted URLs
    with pytest.raises(ValueError, match="Disallowed"):
        _https_get_ipv4("https://evil.example.com/firmware.zip", 1024)

    # 2. Synthetic Nordic DFU protobuf parsing matches 151 & 405
    ultra_zip = _build_synthetic_dfu_zip(405)
    assert parse_dfu_fw_version(ultra_zip) == 405
    assert parse_dfu_fw_version(_build_synthetic_dfu_zip(151)) == 151

    # 3. Mini JSON API + update detection (1.4.3 -> 1.5.1) + Ultra 304 ETag caching
    now = [500.0]
    calls: list[tuple[str, str | None]] = []
    persisted: list[tuple[str | None, int | None, str | None]] = []

    def _fake_fetch(url: str, max_bytes: int, *, etag=None, last_modified=None, timeout=10.0):
        calls.append((url, etag))
        if url == MINI_VERSION_API_URL:
            body = json.dumps(
                {
                    "success": True,
                    "data": [
                        {
                            "device": "weight",
                            "version": "v1.5.1",
                            "content_en": "## New Features\n1. Faster taring.",
                        }
                    ],
                }
            ).encode("utf-8")
            return 200, body, {}
        if url == ULTRA_DFU_ZIP_URL:
            if etag == '"etag-405"':
                return 304, b"", {"etag": '"etag-405"'}
            return 200, ultra_zip, {"etag": '"etag-405"', "last-modified": "Thu, 17 Dec 2026 02:35:00 GMT"}
        return 404, b"", {}

    checker = ScaleFirmwareChecker(
        initial_model="mini",
        initial_raw=143,
        initial_version="1.4.3",
        on_scale_info_changed=lambda m, r, v: persisted.append((m, r, v)),
        fetcher=_fake_fetch,
        clock=lambda: now[0],
    )
    st = await checker.check_now()
    assert st["model"] == "mini"
    assert st["installed_version"] == "1.4.3"
    assert st["latest_version"] == "1.5.1"
    assert st["latest_raw"] == 151
    assert st["update_available"] is True
    assert "Faster taring" in (st["release_notes"] or "")
    assert st["source"] == "bookoo_api"

    # Once scale updates to 1.5.1, update_available flips to False and persists
    checker.record_scale_info("mini", 151, "1.5.1")
    assert persisted[-1] == ("mini", 151, "1.5.1")
    st2 = checker.get_status()
    assert st2["update_available"] is False

    # Ultra scale 4.0.0 -> 4.0.5 via DFU zip, then 304 ETag hit preserves cached 4.0.5
    checker.record_scale_info("ultra", 400, "4.0.0")
    st_u1 = await checker.check_now("ultra")
    assert st_u1["latest_version"] == "4.0.5"
    assert st_u1["latest_raw"] == 405
    assert st_u1["update_available"] is True
    assert st_u1["source"] == "bookoo_dfu"

    now[0] += 100.0
    st_u2 = await checker.check_now("ultra")
    assert calls[-1] == (ULTRA_DFU_ZIP_URL, '"etag-405"')
    assert st_u2["latest_version"] == "4.0.5"
    assert st_u2["last_checked_ago_s"] == 0

    # 4. Web Portal POST /api/bookoo/firmware/check endpoint works
    async def _noop(*_a, **_kw):
        return True

    cb = PortalCallbacks(
        get_status=lambda: {"bookoo": {"firmware_update": checker.get_status()}, "mini": {}, "logs": []},
        scan_bookoo=lambda: asyncio.sleep(0, result=[]),
        bind_bookoo=_noop,
        forget_bookoo=_noop,
        tare_bookoo=_noop,
        set_advertise_name=_noop,
        set_keepalive_when_off=_noop,
        start_pairing=lambda: asyncio.sleep(0, result=180),
        stop_pairing=_noop,
        clear_logs=lambda: None,
        check_scale_firmware=lambda: checker.check_now("ultra"),
    )
    srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=0)
    http_st, _, raw = await srv._dispatch("POST", "/api/bookoo/firmware/check", b"")
    assert http_st == "200 OK"
    resp = json.loads(raw.decode("utf-8"))
    assert resp["latest_version"] == "4.0.5"
    assert resp["update_available"] is True
