"""Unit tests for the Web Portal HTTP/SSE endpoints, CSV/diagnostics export, CSRF, and static JS."""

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


@pytest.mark.asyncio
async def test_web_portal_http_endpoints() -> None:
    import asyncio
    import json

    from bookoo_lm_pi.web_server import PortalCallbacks, WebPortalServer

    state = {
        "bound_mac": None,
        "bound_name": None,
        "advertise_name": "LMZ-BOOKOO",
        "keepalive_when_off": False,
        "ble_debug": False,
        "pairing_remaining_s": 0,
        "tared": False,
        "logs": ["12:00:00 [INFO] Ready"],
    }

    async def fake_scan() -> list[dict[str, object]]:
        return [{"name": "BOOKOO_SC", "address": "AA:BB:CC:12:34:56", "rssi": -55}]

    async def fake_bind(addr: str, name: str) -> None:
        state["bound_mac"] = addr
        state["bound_name"] = name

    async def fake_forget() -> None:
        state["bound_mac"] = None
        state["bound_name"] = None

    async def fake_tare() -> bool:
        state["tared"] = True
        return True

    async def fake_set_name(raw: str) -> str:
        state["advertise_name"] = raw[:20] or "LMZ-BOOKOO"
        return str(state["advertise_name"])

    async def fake_set_keepalive(enabled: bool) -> bool:
        state["keepalive_when_off"] = enabled
        return enabled

    async def fake_set_ble_debug(enabled: bool) -> bool:
        state["ble_debug"] = enabled
        return enabled

    async def fake_start_pairing() -> int:
        state["pairing_remaining_s"] = 180
        return 180

    async def fake_stop_pairing() -> None:
        state["pairing_remaining_s"] = 0

    async def fake_ota_set_channel(ch: str) -> str:
        state["ota_channel"] = "beta" if ch == "beta" else "stable"
        return str(state["ota_channel"])

    async def fake_ota_check() -> dict[str, object]:
        return {"release_id": 42, "tag_name": "v1.5.27", "version": "1.5.27", "channel": state.get("ota_channel", "stable"), "size_bytes": 32000}

    async def fake_ota_install() -> dict[str, object]:
        return {"ok": True, "version": "1.5.27", "tag_name": "v1.5.27", "status": "installing"}

    def fake_status() -> dict[str, object]:
        return {
            "bookoo": {
                "connected": True,
                "fresh": True,
                "grams": 36.2,
                "flow_gps": 1.8,
                "battery": 88,
                "bound_mac": state["bound_mac"],
                "bound_name": state["bound_name"],
                "scanning": False,
            },
            "mini": {
                "advertising": False,
                "connected": True,
                "lm_bbw": True,
                "streaming": True,
                "stream_hz": 20,
                "advertise_name": state["advertise_name"],
                "static_mac": "B8:27:EB:11:22:33",
                "timer_s": 28.4,
                "timer_running": True,
                "keepalive_when_off": state["keepalive_when_off"],
                "ble_debug": state["ble_debug"],
                "pairing_remaining_s": state["pairing_remaining_s"],
            },
            "logs": list(state["logs"]),
        }

    server = WebPortalServer(
        callbacks=PortalCallbacks(
            get_status=fake_status,
            scan_bookoo=fake_scan,
            bind_bookoo=fake_bind,
            forget_bookoo=fake_forget,
            tare_bookoo=fake_tare,
            set_advertise_name=fake_set_name,
            set_keepalive_when_off=fake_set_keepalive,
            set_ble_debug=fake_set_ble_debug,
            start_pairing=fake_start_pairing,
            stop_pairing=fake_stop_pairing,
            clear_logs=lambda: state["logs"].clear(),
            ota_set_channel=fake_ota_set_channel,
            ota_github_check=fake_ota_check,
            ota_github_install=fake_ota_install,
        ),
        host="127.0.0.1",
        port=0,
    )
    # Start directly on ephemeral loopback port 0
    server._requested_port = 0
    server._server = await asyncio.start_server(server._handle_client, "127.0.0.1", 0)
    port = server._server.sockets[0].getsockname()[1]

    async def http_req(method: str, path: str, body_obj: dict | None = None) -> tuple[int, bytes]:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        raw_body = json.dumps(body_obj).encode("utf-8") if body_obj is not None else b""
        req = (
            f"{method} {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(raw_body)}\r\n"
            f"\r\n"
        ).encode("ascii") + raw_body
        writer.write(req)
        await writer.drain()
        resp = await reader.read()
        writer.close()
        await writer.wait_closed()
        head, _, body = resp.partition(b"\r\n\r\n")
        status_code = int(head.split(b"\r\n", 1)[0].split(b" ")[1])
        return status_code, body

    try:
        code, html = await http_req("GET", "/")
        assert code == 200 and b"BOOKOO" in html and b"/api/status" in html

        code, body = await http_req("GET", "/api/status")
        assert code == 200
        status_json = json.loads(body)
        assert status_json["bookoo"]["grams"] == 36.2
        assert status_json["mini"]["stream_hz"] == 20

        code, body = await http_req("POST", "/api/bookoo/scan")
        assert code == 200 and json.loads(body)["scales"][0]["address"] == "AA:BB:CC:12:34:56"

        code, _ = await http_req("POST", "/api/bookoo/bind", {"address": "AA:BB:CC:12:34:56", "name": "BOOKOO_SC"})
        assert code == 200 and state["bound_mac"] == "AA:BB:CC:12:34:56"

        code, body = await http_req("POST", "/api/bookoo/tare")
        assert code == 200 and json.loads(body)["ok"] is True and state["tared"] is True

        code, body = await http_req(
            "POST",
            "/api/config",
            {"advertise_name": "LMZ-MINI", "keepalive_when_off": True, "ble_debug": True},
        )
        cfg = json.loads(body)
        assert (
            code == 200
            and cfg["advertise_name"] == "LMZ-MINI"
            and cfg["keepalive_when_off"] is True
            and cfg["ble_debug"] is True
        )

        code, body = await http_req("POST", "/api/pairing/start")
        assert code == 200 and json.loads(body)["pairing_remaining_s"] == 180

        code, body = await http_req("POST", "/api/pairing/stop")
        assert code == 200 and json.loads(body)["pairing_remaining_s"] == 0

        code, _ = await http_req("POST", "/api/bookoo/forget")
        assert code == 200 and state["bound_mac"] is None

        code, raw_log = await http_req("GET", "/api/logs.txt")
        assert code == 200 and b"12:00:00 [INFO] Ready" in raw_log

        code, _ = await http_req("POST", "/api/logs/clear")
        assert code == 200 and state["logs"] == []

        # Manual upload and PAT endpoints removed (public GitHub Releases OTA only)
        code, _ = await http_req("POST", "/api/ota/upload")
        assert code == 404
        code, _ = await http_req("POST", "/api/ota/github/token", {"token": "ignored"})
        assert code == 404

        code, body = await http_req("POST", "/api/ota/channel", {"channel": "beta"})
        assert code == 200 and json.loads(body)["channel"] == "beta"

        code, body = await http_req("POST", "/api/ota/github/check")
        assert code == 200 and json.loads(body)["release"]["tag_name"] == "v1.5.27"

        code, body = await http_req("POST", "/api/ota/github/install")
        assert code == 200 and json.loads(body)["status"] == "installing"

        code, _ = await http_req("GET", "/nonexistent")
        assert code == 404
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_web_portal_sse_events_stream() -> None:
    import asyncio
    import json
    import socket

    from bookoo_lm_pi.web_server import PortalCallbacks, WebPortalServer

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]

    state = {
        "grams": 0.0,
        "flow_gps": 0.0,
        "timer_s": 0.0,
        "timer_running": False,
    }

    async def fake_scan() -> list[dict[str, object]]:
        return []

    async def fake_bind(addr: str, name: str) -> None:
        return None

    async def fake_forget() -> None:
        return None

    async def fake_tare() -> bool:
        return True

    async def fake_set_name(name: str) -> str:
        return name

    async def fake_start_pairing() -> int:
        return 180

    async def fake_stop_pairing() -> None:
        return None

    async def fake_set_keepalive(enabled: bool) -> bool:
        return enabled

    def get_status() -> dict[str, object]:
        return {
            "bookoo": {
                "connected": True,
                "fresh": True,
                "grams": state["grams"],
                "flow_gps": state["flow_gps"],
                "battery": 88,
                "bound_mac": "AA:BB:CC:11:22:33",
                "bound_name": "BOOKOO_SC",
                "scanning": False,
            },
            "mini": {
                "advertising": False,
                "connected": True,
                "lm_bbw": True,
                "streaming": True,
                "stream_hz": 20,
                "advertise_name": "LMZ-112233",
                "static_mac": "AA:BB:CC:11:22:33",
                "timer_s": state["timer_s"],
                "timer_running": state["timer_running"],
            },
            "logs": ["should be omitted from SSE"],
        }

    server = WebPortalServer(
        callbacks=PortalCallbacks(
            get_status=get_status,
            scan_bookoo=fake_scan,
            bind_bookoo=fake_bind,
            forget_bookoo=fake_forget,
            tare_bookoo=fake_tare,
            set_advertise_name=fake_set_name,
            start_pairing=fake_start_pairing,
            stop_pairing=fake_stop_pairing,
            set_keepalive_when_off=fake_set_keepalive,
            clear_logs=lambda: None,
        ),
        host="127.0.0.1",
        port=free_port,
    )
    port = await server.start()
    assert port is not None
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /api/events HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await writer.drain()

        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3.0)
        assert b"200 OK" in head
        assert b"text/event-stream" in head

        async def read_next_event() -> dict[str, object]:
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=3.0)
                if line.startswith(b"data:"):
                    return json.loads(line[5:].decode("utf-8"))

        first = await read_next_event()
        assert "logs" not in first
        assert first["bookoo"]["grams"] == 0.0
        assert first["mini"]["advertise_name"] == "LMZ-112233"

        # Mutate live extraction values -> SSE must push immediately (~200 ms)
        state["grams"] = 18.45
        state["flow_gps"] = 2.15
        state["timer_s"] = 12.4
        state["timer_running"] = True

        second = await read_next_event()
        assert second["bookoo"]["grams"] == 18.45
        assert second["bookoo"]["flow_gps"] == 2.15
        assert second["mini"]["timer_running"] is True
        assert second["mini"]["timer_s"] == 12.4

        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


def test_portal_html_offloads_dhms_uptime_and_tracks_client_subscribed() -> None:
    from bookoo_lm_pi.web_server import PORTAL_HTML, WebPortalServer

    assert "function fmtUptime(totalSec)" in PORTAL_HTML
    assert "syncUptime(d.version, d.uptime_s);" in PORTAL_HTML
    assert "setInterval(renderUptime, 1000);" in PORTAL_HTML
    assert "Client subscribed (awaiting IDENTIFY...)" in PORTAL_HTML

    k1 = WebPortalServer._event_change_key({"bookoo": {}, "mini": {"connected": False, "client_subscribed": False}})
    k2 = WebPortalServer._event_change_key({"bookoo": {}, "mini": {"connected": False, "client_subscribed": True}})
    assert k1 != k2


@pytest.mark.asyncio
async def test_web_portal_bookoo_controls_endpoints_and_ui() -> None:
    import json
    import socket
    from bookoo_lm_pi.web_server import PORTAL_HTML, PortalCallbacks, WebPortalServer

    assert "BOOKOO Scale Controls" in PORTAL_HTML
    assert "Release BOOKOO (5 min)" in PORTAL_HTML
    assert "/api/bookoo/settings" in PORTAL_HTML
    assert "/api/bookoo/shutdown" in PORTAL_HTML
    assert "/api/bookoo/release" in PORTAL_HTML

    events: list[tuple[str, object]] = []

    async def fake_scan() -> list[dict[str, object]]:
        return []

    async def fake_bind(_a: str, _n: str) -> None:
        return None

    async def fake_forget() -> None:
        return None

    async def fake_tare() -> bool:
        return True

    async def fake_tare_start() -> bool:
        events.append(("tare_start", True))
        return True

    async def fake_beep(level: int) -> bool:
        events.append(("beep", level))
        return True

    async def fake_auto_off(minutes: int) -> bool:
        events.append(("auto_off", minutes))
        return True

    async def fake_smoothing(enabled: bool) -> bool:
        events.append(("smoothing", enabled))
        return True

    async def fake_shutdown() -> bool:
        events.append(("shutdown", True))
        return True

    async def fake_release(dur: float) -> int:
        events.append(("release", int(dur)))
        return int(dur)

    async def fake_resume() -> None:
        events.append(("resume", True))

    async def fake_set_name(n: str) -> str:
        return n

    async def fake_set_keepalive(v: bool) -> bool:
        return v

    async def fake_start_pairing() -> int:
        return 180

    async def fake_stop_pairing() -> None:
        return None

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]

    server = WebPortalServer(
        callbacks=PortalCallbacks(
            get_status=lambda: {"bookoo": {"connected": True}, "mini": {}, "logs": []},
            scan_bookoo=fake_scan,
            bind_bookoo=fake_bind,
            forget_bookoo=fake_forget,
            tare_bookoo=fake_tare,
            tare_start_bookoo=fake_tare_start,
            set_bookoo_beep=fake_beep,
            set_bookoo_auto_off=fake_auto_off,
            set_bookoo_smoothing=fake_smoothing,
            shutdown_bookoo=fake_shutdown,
            release_bookoo=fake_release,
            resume_bookoo=fake_resume,
            set_advertise_name=fake_set_name,
            set_keepalive_when_off=fake_set_keepalive,
            start_pairing=fake_start_pairing,
            stop_pairing=fake_stop_pairing,
            clear_logs=lambda: None,
        ),
        host="127.0.0.1",
        port=free_port,
    )
    port = await server.start()
    assert port is not None

    async def post_json(path: str, payload: dict[str, object] | None = None) -> tuple[str, dict[str, object]]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        req = (
            f"POST {path} HTTP/1.1\r\nHost: localhost\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
        ).encode("ascii") + body
        writer.write(req)
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), timeout=3.0)
        writer.close()
        await writer.wait_closed()
        head, resp_body = raw.split(b"\r\n\r\n", 1)
        status_line = head.split(b"\r\n", 1)[0].decode("ascii")
        return status_line, json.loads(resp_body.decode("utf-8"))

    try:
        st, d = await post_json(
            "/api/bookoo/settings",
            {"flow_smoothing": False, "buzzer_level": 2, "standby_minutes": 15},
        )
        assert "200 OK" in st and d["ok"] is True

        st, d = await post_json("/api/bookoo/settings", {})
        assert "400 Bad Request" in st

        st, d = await post_json("/api/bookoo/tare-start")
        assert "200 OK" in st and d["ok"] is True

        st, d = await post_json("/api/bookoo/shutdown")
        assert "200 OK" in st and d["ok"] is True

        st, d = await post_json("/api/bookoo/release", {"duration_s": 300})
        assert "200 OK" in st and d["released_remaining_s"] == 300

        st, d = await post_json("/api/bookoo/resume")
        assert "200 OK" in st and d["released_remaining_s"] == 0

        assert events == [
            ("smoothing", False),
            ("beep", 2),
            ("auto_off", 15),
            ("tare_start", True),
            ("shutdown", True),
            ("release", 300),
            ("resume", True),
        ]

        # SSE change key reacts to scale setting & release state transitions
        k1 = WebPortalServer._event_change_key({"bookoo": {"flow_smoothing": True, "released_remaining_s": 0}, "mini": {}})
        k2 = WebPortalServer._event_change_key({"bookoo": {"flow_smoothing": False, "released_remaining_s": 0}, "mini": {}})
        k3 = WebPortalServer._event_change_key({"bookoo": {"flow_smoothing": False, "released_remaining_s": 299}, "mini": {}})
        assert k1 != k2 and k2 != k3
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_web_portal_shots_endpoints_and_sse_change_key() -> None:
    from bookoo_lm_pi.web_server import PORTAL_HTML, PortalCallbacks, WebPortalServer

    shots_store = [
        {
            "id": "2026-12-10T07:48:14Z",
            "started_at": "2026-12-10T07:48:14Z",
            "final_weight_g": 35.3,
            "valve_cut_g": 33.8,
            "drip_tail_g": 1.5,
            "first_drop_s": 3.9,
            "valve_time_s": 27.4,
            "extraction_time_s": 23.5,
            "avg_flow_gps": 1.5,
            "peak_flow_gps": 2.15,
            "dial_in_tag": "balanced",
            "dial_in_label": "Balanced",
            "dial_in_hint": "Steady extraction.",
            "channeling_detected": False,
            "curve": [[0.0, 0.0, 0.0], [4.0, 0.3, 0.4], [27.4, 33.8, 2.15]],
        }
    ]
    cleared = [False]

    async def _noop(*_a, **_kw):
        return None

    async def _ret_str(x):
        return x

    async def _ret_bool(x=True):
        return bool(x)

    async def _ret_int():
        return 180

    async def _ret_list():
        return []

    server = WebPortalServer(
        callbacks=PortalCallbacks(
            get_status=lambda: {"bookoo": {}, "mini": {}, "last_shot": shots_store[0] if shots_store else None},
            scan_bookoo=_ret_list,
            bind_bookoo=_noop,
            forget_bookoo=_noop,
            tare_bookoo=_ret_bool,
            set_advertise_name=_ret_str,
            set_keepalive_when_off=_ret_bool,
            start_pairing=_ret_int,
            stop_pairing=_noop,
            clear_logs=lambda: None,
            get_shots=lambda: list(shots_store),
            clear_shots=lambda: (shots_store.clear(), cleared.__setitem__(0, True)),
        ),
        port=0,
    )

    assert "Last Shot &amp; Dial-In" in PORTAL_HTML
    assert "shotCurve" in PORTAL_HTML
    status, _, body = await server._dispatch("GET", "/api/shots", b"")
    assert status == "200 OK"
    assert b'"final_weight_g": 35.3' in body

    status_svg, ctype_svg, body_svg = await server._dispatch("GET", "/api/shots/latest.svg", b"")
    assert status_svg == "200 OK"
    assert ctype_svg.startswith("image/svg+xml")
    assert b"<svg" in body_svg and b"35.3g" in body_svg and b"Balanced" in body_svg

    k1 = WebPortalServer._event_change_key({"bookoo": {}, "mini": {}, "last_shot": None})
    k2 = WebPortalServer._event_change_key({"bookoo": {}, "mini": {}, "last_shot": shots_store[0]})
    assert k1 != k2

    status_c, _, _ = await server._dispatch("POST", "/api/shots/clear", b"")
    assert status_c == "200 OK"
    assert cleared[0] is True
    assert shots_store == []


def test_portal_html_inline_javascript_has_valid_syntax() -> None:
    import re
    import shutil
    import subprocess
    from bookoo_lm_pi.web_server import PORTAL_HTML

    match = re.search(r"<script>(.*?)</script>", PORTAL_HTML, re.S)
    assert match is not None
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    proc = subprocess.run([node, "--check"], input=match.group(1), text=True, capture_output=True)
    assert proc.returncode == 0, f"PORTAL_HTML JS syntax error:\n{proc.stderr}"

    from pathlib import Path

    card_js = Path(__file__).resolve().parent.parent / "custom_components" / "bookoo_lm_pi" / "www" / "bookoo-shot-card.js"
    assert card_js.exists()
    proc_card = subprocess.run([node, "--check", str(card_js)], text=True, capture_output=True)
    assert proc_card.returncode == 0, f"bookoo-shot-card.js syntax error:\n{proc_card.stderr}"


@pytest.mark.asyncio
async def test_diagnostics_export_and_log_download_ui() -> None:
    import json
    from bookoo_lm_pi.diagnostics import build_diagnostics_bundle
    from bookoo_lm_pi.web_server import PORTAL_HTML, PortalCallbacks, WebPortalServer

    bundle = build_diagnostics_bundle(
        status={
            "bookoo": {"connected": True, "grams": 0.0, "battery": 80},
            "mini": {"connected": True, "advertise_name": "LMZ-112233", "notify_transport": "direct-fd"},
            "logs": ["12:00:00 [INFO] Bridge running"],
        },
        uptime_s=420,
        adapter="hci0",
        notify_eagain_count=0,
        state_file_data={"advertise_name": "LMZ-112233", "github_token": "ghp_secret_test", "mqtt_password": "pw"},
        recent_shots=[],
        bluetooth_probe={"adapter": "hci0", "bluetoothd_version": "5.66"},
        note="Testing diagnostics export",
    )
    serialized = json.dumps(bundle)
    assert "ghp_secret_test" not in serialized
    assert bundle["state_file"]["github_token"] == "[REDACTED]"
    assert bundle["state_file"]["mqtt_password"] == "[REDACTED]"
    assert bundle["tester_note"] == "Testing diagnostics export"

    assert "Diagnostics Export" in PORTAL_HTML
    assert "downloadDiagnostics()" in PORTAL_HTML
    assert "downloadLogs()" in PORTAL_HTML

    seen_notes: list[str] = []

    async def _fake_diag(note: str) -> dict[str, object]:
        seen_notes.append(note)
        return {"ok": True, "tester_note": note}

    async def _noop(*_a, **_kw):
        return True

    cb = PortalCallbacks(
        get_status=lambda: {"bookoo": {}, "mini": {}, "logs": ["line1", "line2"]},
        scan_bookoo=lambda: asyncio.sleep(0, result=[]),
        bind_bookoo=_noop,
        forget_bookoo=_noop,
        tare_bookoo=_noop,
        set_advertise_name=_noop,
        set_keepalive_when_off=_noop,
        start_pairing=lambda: asyncio.sleep(0, result=180),
        stop_pairing=_noop,
        clear_logs=lambda: None,
        get_diagnostics=_fake_diag,
    )
    srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=0)
    st, _, raw = await srv._dispatch("GET", "/api/diagnostics?note=pi%20dump", b"")
    assert st == "200 OK"
    assert json.loads(raw.decode("utf-8"))["tester_note"] == "pi dump"
    assert seen_notes == ["pi dump"]


@pytest.mark.asyncio
async def test_shots_csv_export_endpoint_and_ui() -> None:
    from bookoo_lm_pi.web_server import PORTAL_HTML, PortalCallbacks, WebPortalServer

    assert "downloadShotsCsv()" in PORTAL_HTML
    assert "Export CSV" in PORTAL_HTML

    sample_shots = [
        {
            "started_at": "2026-12-14T06:16:28Z",
            "brew_mode": "bbw",
            "final_weight_g": 35.9,
            "target_dose_g": 36.0,
            "yield_error_g": -0.1,
            "valve_cut_g": 34.9,
            "drip_tail_g": 1.0,
            "first_drop_s": 3.72,
            "valve_time_s": 27.9,
            "extraction_time_s": 24.18,
            "avg_flow_gps": 1.48,
            "peak_flow_gps": 1.87,
            "initial_surge_gps": 3.7,
            "dial_in_tag": "balanced",
            "dial_in_label": "Balanced",
            "channeling_detected": False,
            "flow_source": "10hz_reg",
        }
    ]

    async def _noop(*_a, **_kw):
        return True

    cb = PortalCallbacks(
        get_status=lambda: {"bookoo": {}, "mini": {}, "logs": []},
        scan_bookoo=lambda: asyncio.sleep(0, result=[]),
        bind_bookoo=_noop,
        forget_bookoo=_noop,
        tare_bookoo=_noop,
        set_advertise_name=_noop,
        set_keepalive_when_off=_noop,
        start_pairing=lambda: asyncio.sleep(0, result=180),
        stop_pairing=_noop,
        clear_logs=lambda: None,
        get_shots=lambda: sample_shots,
    )
    srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=0)
    st, ct, raw = await srv._dispatch("GET", "/api/shots.csv", b"")
    assert st == "200 OK"
    assert ct.startswith("text/csv")
    lines = raw.decode("utf-8").splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("started_at,brew_mode,final_weight_g,")
    assert "2026-12-14T06:16:28Z,bbw,35.9,36.0,-0.1,34.9,1.0,3.72,27.9,24.18,1.48,1.87,3.7,balanced,Balanced,False,10hz_reg" == lines[1]


@pytest.mark.asyncio
async def test_web_portal_csrf_protection_and_security_headers() -> None:
    from bookoo_lm_pi.web_server import PortalCallbacks, WebPortalServer

    async def _noop(*_a, **_kw):
        return True

    cb = PortalCallbacks(
        get_status=lambda: {"bookoo": {}, "mini": {}, "logs": []},
        scan_bookoo=lambda: asyncio.sleep(0, result=[]),
        bind_bookoo=_noop,
        forget_bookoo=_noop,
        tare_bookoo=_noop,
        set_advertise_name=_noop,
        set_keepalive_when_off=_noop,
        start_pairing=lambda: asyncio.sleep(0, result=180),
        stop_pairing=_noop,
        clear_logs=lambda: None,
    )
    srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=0)

    # Cross-site browser POSTs are blocked (403 Forbidden)
    st, _, _ = await srv._dispatch(
        "POST", "/api/bookoo/forget", b"",
        headers={"host": "bookoo-bridge.local", "sec-fetch-site": "cross-site", "origin": "https://evil.example"},
    )
    assert st == "403 Forbidden"

    st, _, _ = await srv._dispatch(
        "POST", "/api/bookoo/forget", b"",
        headers={"host": "bookoo-bridge.local", "origin": "https://evil.example"},
    )
    assert st == "403 Forbidden"

    st, _, _ = await srv._dispatch(
        "POST", "/api/bookoo/forget", b"",
        headers={"host": "bookoo-bridge.local", "origin": "null"},
    )
    assert st == "403 Forbidden"

    # Same-origin browser POSTs and non-browser API clients (HA / curl) succeed
    st, _, _ = await srv._dispatch(
        "POST", "/api/bookoo/tare", b"",
        headers={"host": "bookoo-bridge.local", "sec-fetch-site": "same-origin", "origin": "http://bookoo-bridge.local"},
    )
    assert st == "200 OK"

    st, _, _ = await srv._dispatch(
        "POST", "/api/bookoo/tare", b"",
        headers={"host": "192.168.0.122"},
    )
    assert st == "200 OK"

    # Live HTTP response includes security headers + CSP on HTML
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
    live_srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=free_port)
    port = await live_srv.start()
    assert port == free_port
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(4096), timeout=3.0)
        head = raw.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1")
        assert "X-Content-Type-Options: nosniff" in head
        assert "X-Frame-Options: SAMEORIGIN" in head
        assert "Referrer-Policy: no-referrer" in head
        assert "Content-Security-Policy:" in head
        writer.close()
        await writer.wait_closed()
    finally:
        await live_srv.stop()


async def test_live_10hz_cockpit_active_shot_snapshot_and_sse_isolation(tmp_path) -> None:
    import json
    import socket
    from bookoo_lm_pi.shot_tracker import ShotTracker
    from bookoo_lm_pi.web_server import PORTAL_HTML, PortalCallbacks, WebPortalServer

    now = [100.0]
    tracker = ShotTracker(shots_file=tmp_path / "shots.json", clock=lambda: now[0])
    assert tracker.active_shot_snapshot() is None

    # Open valve and feed samples -> active_shot_snapshot streams live curve
    tracker.on_valve_open(0.2, brew_mode="bbw", target_dose_g=36.0)
    tracker.on_sample(0.0, 0.0)
    now[0] += 3.5
    tracker.on_sample(0.3, 0.4)
    now[0] += 5.0
    tracker.on_sample(8.2, 1.65)

    snap_brew = tracker.active_shot_snapshot()
    assert snap_brew is not None
    assert snap_brew["state"] == "brewing"
    assert snap_brew["target_dose_g"] == 36.0
    assert snap_brew["first_drop_s"] == 3.5
    assert snap_brew["valve_time_s"] is None
    assert snap_brew["current_weight_g"] == 8.2
    assert len(snap_brew["curve"]) >= 2

    # Close valve -> settling state includes valve_time_s & valve_cut_g
    now[0] += 15.0
    tracker.on_sample(35.0, 1.7)
    tracker.on_valve_close()
    now[0] += 0.8
    tracker.on_sample(35.6, 0.5)
    snap_settle = tracker.active_shot_snapshot()
    assert snap_settle is not None
    assert snap_settle["state"] == "settling"
    assert snap_settle["valve_cut_g"] == 35.0
    assert snap_settle["valve_time_s"] == 23.5

    # Verify /api/events omits active_shot (keeps HA lean) while /api/events?live=1 includes it
    async def _noop(*_a, **_kw):
        return True

    cb = PortalCallbacks(
        get_status=lambda: {
            "bookoo": {"connected": True, "fresh": True, "grams": 35.6, "flow_gps": 0.5, "battery": 85},
            "mini": {"connected": True, "timer_s": 23.5, "timer_running": False, "target_dose_g": 36.0},
            "active_shot": tracker.active_shot_snapshot(),
            "last_shot": None,
            "logs": ["log-line"],
        },
        scan_bookoo=lambda: asyncio.sleep(0, result=[]),
        bind_bookoo=_noop,
        forget_bookoo=_noop,
        tare_bookoo=_noop,
        set_advertise_name=_noop,
        set_keepalive_when_off=_noop,
        start_pairing=lambda: asyncio.sleep(0, result=180),
        stop_pairing=_noop,
        clear_logs=lambda: None,
    )

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
    srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=free_port)
    await srv.start()
    try:
        async def _read_first_sse_json(req_path: str) -> dict:
            r, w = await asyncio.open_connection("127.0.0.1", free_port)
            w.write(f"GET {req_path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
            await w.drain()
            try:
                while True:
                    line = await asyncio.wait_for(r.readline(), timeout=3.0)
                    if line.startswith(b"data:"):
                        return json.loads(line[5:].decode("utf-8").strip())
            finally:
                w.close()
                await w.wait_closed()

        ha_ev = await _read_first_sse_json("/api/events")
        assert "active_shot" not in ha_ev
        assert "logs" not in ha_ev

        live_ev = await _read_first_sse_json("/api/events?live=1")
        assert "active_shot" in live_ev and live_ev["active_shot"]["state"] == "settling"
        assert "logs" not in live_ev
    finally:
        await srv.stop()

    assert "doseBarWrap" in PORTAL_HTML
    assert "renderLiveExtraction(" in PORTAL_HTML
    assert "startLiveStream(" in PORTAL_HTML


def test_web_portal_static_assets_packaged_and_valid_js() -> None:
    import hashlib
    import shutil
    import subprocess
    from bookoo_lm_pi import web_server as ws

    expected = {
        "portal.html",
        "portal.css",
        "unlock.html",
        "auth.js",
        "fast-sha256.min.js",
        *ws._PORTAL_JS_PARTS,
    }
    actual = {p.name for p in ws._STATIC_DIR.iterdir() if p.is_file()}
    assert expected.issubset(actual)
    # Pin vendored fast-sha256 v1.3.0 (dchest/fast-sha256-js@3aef11eb8222f819dc255996d86ba976f205dca2)
    vendor_bytes = (ws._STATIC_DIR / "fast-sha256.min.js").read_bytes()
    assert (
        hashlib.sha256(vendor_bytes).hexdigest()
        == "ba93f4e2e21d8908a1306d49c0d90056f43d2b1f5eb45ec0a1d0371ea849a050"
    )
    assert b"</script" not in vendor_bytes.lower()
    assert "/* __PORTAL_CSS__ */" not in ws.PORTAL_HTML
    assert "/* __PORTAL_JS__ */" not in ws.PORTAL_HTML
    assert "/* __AUTH_JS__ */" not in ws.PORTAL_HTML
    assert "/* __AUTH_JS__ */" not in ws.UNLOCK_HTML

    node = shutil.which("node")
    if node:
        for js_name in ("fast-sha256.min.js", "auth.js", *ws._PORTAL_JS_PARTS):
            proc = subprocess.run([node, "--check", str(ws._STATIC_DIR / js_name)], text=True, capture_output=True)
            assert proc.returncode == 0, f"{js_name} syntax error:\n{proc.stderr}"


@pytest.mark.asyncio
async def test_live_sse_wakes_immediately_when_scale_connected() -> None:
    """Live SSE (/api/events?live=1) wakes immediately via notify_update() even when not brewing."""
    import json
    import socket
    import time
    from bookoo_lm_pi.web_server import PortalCallbacks, WebPortalServer

    state = {"grams": 0.0}

    async def _noop(*_a, **_kw):
        return True

    cb = PortalCallbacks(
        get_status=lambda: {
            "bookoo": {"connected": True, "fresh": True, "grams": state["grams"], "flow_gps": 0.0, "battery": 90},
            "mini": {"connected": False, "timer_running": False},
            "logs": [],
        },
        scan_bookoo=lambda: asyncio.sleep(0, result=[]),
        bind_bookoo=_noop,
        forget_bookoo=_noop,
        tare_bookoo=_noop,
        set_advertise_name=_noop,
        set_keepalive_when_off=_noop,
        start_pairing=lambda: asyncio.sleep(0, result=180),
        stop_pairing=_noop,
        clear_logs=lambda: None,
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        free_port = sock.getsockname()[1]
    srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=free_port)
    port = await srv.start()
    assert port is not None
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /api/events?live=1 HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        await writer.drain()

        async def _read_event() -> dict:
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                if line.startswith(b"data: "):
                    return json.loads(line[6:].decode())

        first = await _read_event()
        assert first["bookoo"]["grams"] == 0.0

        # Mutate scale weight while NOT brewing and trigger notify_update(); must push well under 80 ms
        await asyncio.sleep(0.01)
        state["grams"] = 18.42
        t0 = time.monotonic()
        srv.notify_update()
        second = await _read_event()
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert second["bookoo"]["grams"] == 18.42
        assert elapsed_ms < 80.0

        writer.close()
        await writer.wait_closed()
    finally:
        await srv.stop()
