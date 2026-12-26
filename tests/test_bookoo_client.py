"""Unit tests for BOOKOO BLE client pairing, controls, 0xFF12 modes, Ultra, and v1.5.1 features."""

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
from helpers import make_bookoo_frame


def test_bookoo_filter_rejects_virtual_lmz_scales() -> None:
    from types import SimpleNamespace

    from bookoo_lm_pi.bookoo_client import is_bookoo_advertisement

    lmz_dev = SimpleNamespace(address="67:D5:36:2A:80:6A", name="LMZ-BOOKOO")
    lmz_adv = SimpleNamespace(local_name="LMZ-BOOKOO", service_uuids=[acaia.SERVICE_UUID], rssi=-45)
    assert is_bookoo_advertisement(lmz_dev, lmz_adv) is False

    real_dev = SimpleNamespace(address="AA:BB:CC:12:34:56", name="BOOKOO_SC")
    real_adv = SimpleNamespace(local_name="BOOKOO_SC", service_uuids=[bookoo.SERVICE_UUID], rssi=-52)
    assert is_bookoo_advertisement(real_dev, real_adv) is True


@pytest.mark.asyncio
async def test_bookoo_client_stops_ticking_timer_before_reset_and_start() -> None:
    from types import SimpleNamespace
    from bookoo_lm_pi.bookoo_client import BookooBleClient

    session = BridgeSession()
    client = BookooBleClient(session=session)
    client._client = SimpleNamespace(is_connected=True)  # type: ignore[assignment]

    def drain_labels() -> list[str]:
        out: list[str] = []
        while not client._cmd_queue.empty():
            label, _, _ = client._cmd_queue.get_nowait()
            out.append(label)
        return out

    # Normal stopped timer (30000 -> 30000): zero STOP overhead, only RESET -> START
    client._observe_scale_timer(30000, now=10.0)
    client._observe_scale_timer(30000, now=10.1)
    await client.send_timer(acaia.TimerAction.START, reset_before_start=True, now=10.2)
    assert drain_labels() == ["TIMER_RESET", "TIMER_START"]

    # Actively ticking timer (1000 -> 1100): must STOP before RESET -> START
    client._observe_scale_timer(1000, now=20.0)
    client._observe_scale_timer(1100, now=20.1)
    await client.send_timer(acaia.TimerAction.START, reset_before_start=True, now=20.2)
    assert drain_labels() == ["TIMER_STOP", "TIMER_RESET", "TIMER_START"]

    # Actively ticking timer on RESET: must STOP before RESET
    client._observe_scale_timer(2000, now=21.0)
    client._observe_scale_timer(2100, now=21.1)
    await client.send_timer(acaia.TimerAction.RESET, now=21.2)
    assert drain_labels() == ["TIMER_STOP", "TIMER_RESET"]

    # Stopped timer on RESET: only RESET
    await client.send_timer(acaia.TimerAction.RESET, now=22.0)
    assert drain_labels() == ["TIMER_RESET"]


@pytest.mark.asyncio
async def test_bookoo_client_debounces_duplicate_tare_and_allows_forced_tare() -> None:
    from types import SimpleNamespace
    from bookoo_lm_pi.bookoo_client import BookooBleClient

    session = BridgeSession()
    client = BookooBleClient(session=session)
    client._client = SimpleNamespace(is_connected=True)  # type: ignore[assignment]

    def drain_labels() -> list[str]:
        out: list[str] = []
        while not client._cmd_queue.empty():
            label, _, _ = client._cmd_queue.get_nowait()
            out.append(label)
        return out

    # Initial Linea Mini TARE relays normally
    assert await client.send_tare(now=10.0) is True
    assert drain_labels() == ["TARE"]

    # Duplicate Linea Mini retry 200 ms later is debounced
    assert await client.send_tare(now=10.2) is True
    assert drain_labels() == []

    # Manual portal TARE (force=True) bypasses debounce immediately
    assert await client.send_tare(force=True, now=10.25) is True
    assert drain_labels() == ["TARE"]

    # Subsequent non-forced retry 1.0 s after forced tare is still debounced (1.8 s window)
    assert await client.send_tare(now=11.25) is True
    assert drain_labels() == []

    # After >= 1.8 s settle window, next TARE relays again
    assert await client.send_tare(now=12.15) is True
    assert drain_labels() == ["TARE"]


@pytest.mark.asyncio
async def test_bookoo_client_scale_controls_and_release_window() -> None:
    from bookoo_lm_pi.bookoo_client import BookooBleClient

    class FakeBleakClient:
        def __init__(self) -> None:
            self.is_connected = True
            self.disconnected = False

        async def disconnect(self) -> None:
            self.disconnected = True
            self.is_connected = False

    session = BridgeSession()
    client = BookooBleClient(session=session)
    fake = FakeBleakClient()
    client._client = fake  # type: ignore[assignment]

    def drain_items() -> list[tuple[str, bytes, float]]:
        out: list[tuple[str, bytes, float]] = []
        while not client._cmd_queue.empty():
            out.append(client._cmd_queue.get_nowait())
        return out

    assert await client.send_beep_level(4) is True
    assert await client.send_auto_off_minutes(15) is True
    assert await client.send_flow_smoothing(False) is True
    assert await client.send_tare_and_start() is True
    assert await client.send_shutdown() is True

    items = drain_items()
    assert [label for label, _, _ in items] == [
        "BEEP(4)",
        "AUTO_OFF(15m)",
        "SMOOTHING(OFF)",
        "TARE_START",
        "SHUTDOWN(0x15)",
        "SHUTDOWN_V142(0x11)",
    ]
    assert items[0][1] == bookoo.cmd_beep_level(4)
    assert items[1][1] == bookoo.cmd_auto_off_minutes(15)
    assert items[2][1] == bookoo.cmd_flow_smoothing(False)
    assert items[4][1] == bookoo.cmd_shutdown()
    assert items[5][1] == bookoo.cmd_shutdown_legacy()
    assert items[5][2] == pytest.approx(0.08)

    # Release BOOKOO for 5 minutes -> disconnects cleanly and reports remaining time
    rem = await client.release_scale(300.0, now=1000.0)
    assert rem == 300
    assert fake.disconnected is True
    assert client.is_released(now=1100.0) is True
    assert client.release_remaining_sec(now=1100.0) == 200
    assert client.is_released(now=1301.0) is False

    # Manual resume cancels release immediately
    await client.resume_scale()
    assert client.is_released(now=1100.0) is False
    assert client.release_remaining_sec(now=1100.0) == 0


@pytest.mark.asyncio
async def test_bookoo_client_debounces_timer_start_and_protects_tare_settle() -> None:
    from types import SimpleNamespace
    from bookoo_lm_pi.bookoo_client import BookooBleClient

    session = BridgeSession()
    client = BookooBleClient(session=session)
    client._client = SimpleNamespace(is_connected=True)  # type: ignore[assignment]

    def drain_items() -> list[tuple[str, bytes, float]]:
        out: list[tuple[str, bytes, float]] = []
        while not client._cmd_queue.empty():
            out.append(client._cmd_queue.get_nowait())
        return out

    # TARE at t=50.0 followed 50ms later by TIMER_START -> TIMER_RESET waits ~0.40s for tare settle
    assert await client.send_tare(now=50.0) is True
    await client.send_timer(acaia.TimerAction.START, reset_before_start=True, now=50.05)
    items = drain_items()
    assert [label for label, _, _ in items] == ["TARE", "TIMER_RESET", "TIMER_START"]
    assert items[1][2] == pytest.approx(0.40, abs=0.02)

    # Duplicate TIMER_START retries within 2.0s are debounced (no write storm!)
    await client.send_timer(acaia.TimerAction.START, reset_before_start=True, now=50.85)
    await client.send_timer(acaia.TimerAction.START, reset_before_start=True, now=51.65)
    assert drain_items() == []

    # TIMER_STOP resets debounce so a subsequent new shot can start immediately
    await client.send_timer(acaia.TimerAction.STOP, now=51.8)
    await client.send_timer(acaia.TimerAction.START, reset_before_start=True, now=51.9)
    assert [label for label, _, _ in drain_items()] == ["TIMER_STOP", "TIMER_RESET", "TIMER_START"]


@pytest.mark.asyncio
async def test_persisted_last_battery_restore_live_status_push_and_forget_wipe(tmp_path) -> None:
    import json
    from pathlib import Path
    from bookoo_lm_pi.bookoo_client import BookooBleClient
    from bookoo_lm_pi.state_machine import DEFAULT_BATTERY_PERCENT

    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "bookoo_mac": "DD:EE:FF:44:55:66",
                "bookoo_name": "BOOKOO_SC 123456",
                "last_battery_percent": 62,
            }
        ),
        encoding="utf-8",
    )

    # 1) On startup, last_battery_percent restores into BridgeSession and is sent on IDENTIFY
    session = BridgeSession()
    pushed: list[int] = []
    client = BookooBleClient(
        session=session,
        state_file=state_file,
        on_battery_changed=pushed.append,
    )
    assert session.battery_percent == 62
    session.on_mini_subscribed()
    id_act = session.on_mini_write(acaia.encode_frame(acaia.MSG_IDENTIFY, b"---------------"))
    assert id_act.notify_frames == [acaia.build_gateway_status(62, timer_running=False)]

    # 2) Same battery frame does not trigger redundant push; new battery persists & notifies live
    client._handle_measurement(bookoo.BookooMeasurement(0.0, 0, 62, 0.0))
    assert pushed == []
    client._handle_measurement(bookoo.BookooMeasurement(0.0, 100, 58, 0.0))
    assert pushed == [58]
    assert session.battery_percent == 58
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["last_battery_percent"] == 58
    assert session.build_status_notification_if_paired() == acaia.build_gateway_status(58, timer_running=False)

    # 3) Binding a DIFFERENT BOOKOO MAC wipes persisted battery & resets session default
    await client.bind_scale("AA:BB:CC:DD:EE:FF", "BOOKOO_NEW")
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert "last_battery_percent" not in saved
    assert session.battery_percent == DEFAULT_BATTERY_PERCENT

    # 4) Persist new battery, then Forget Scale wipes both MAC and persisted battery
    client._handle_measurement(bookoo.BookooMeasurement(0.0, 200, 77, 0.0))
    assert json.loads(state_file.read_text(encoding="utf-8"))["last_battery_percent"] == 77
    await client.forget_scale()
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert "bookoo_mac" not in saved
    assert "last_battery_percent" not in saved
    assert session.battery_percent == DEFAULT_BATTERY_PERCENT

    # 5) HA Scale battery sensor still returns None (unknown) when BOOKOO is offline
    sensor_py = (
        Path(__file__).resolve().parents[1]
        / "custom_components"
        / "bookoo_lm_pi"
        / "sensor.py"
    ).read_text(encoding="utf-8")
    assert 'if not bookoo.get("connected"):\n        return None' in sensor_py


@pytest.mark.asyncio
async def test_bookoo_manual_pairing_no_autobind_and_dropdown_ui(tmp_path) -> None:
    from bookoo_lm_pi.bookoo_client import BookooBleClient
    from bookoo_lm_pi.web_server import PORTAL_HTML

    session = BridgeSession()
    state_file = tmp_path / "state.json"
    client = BookooBleClient(session=session, state_file=state_file)
    assert client.bound_mac is None

    # Unbound client must not auto-discover or auto-bind
    assert await client._discover_once() is None
    assert client.bound_mac is None

    # Explicit bind persists; forget clears and returns to manual unbound state
    await client.bind_scale("AA:BB:CC:DD:EE:FF", "BOOKOO_SC TEST")
    assert client.bound_mac == "AA:BB:CC:DD:EE:FF"
    assert client.bound_name == "BOOKOO_SC TEST"

    await client.forget_scale()
    assert client.bound_mac is None
    assert await client._discover_once() is None

    # Portal exposes scan dropdown + explicit Pair Scale + Forget Scale controls
    assert 'id="scanSelect"' in PORTAL_HTML
    assert "bindSelectedScale()" in PORTAL_HTML
    assert 'id="forgetBtn"' in PORTAL_HTML
    assert "No scale paired — click Scan BOOKOO to choose one" in PORTAL_HTML
    assert "function buildSmoothPath(" in PORTAL_HTML
    assert "function smoothSeries(" in PORTAL_HTML


@pytest.mark.asyncio
async def test_bookoo_ff12_mode_probe_parsing_and_api() -> None:
    import json
    from bookoo_lm_pi.bookoo_client import BookooBleClient
    from bookoo_lm_pi.web_server import PortalCallbacks, WebPortalServer

    # 1) Command packet bytes & XOR checksums
    assert bookoo.cmd_get_firmware_version() == bytes.fromhex("03 0A 0A 00 00 03")
    assert bookoo.cmd_get_mode_config() == bytes.fromhex("03 0A 0F 00 00 06")
    assert bookoo.cmd_switch_mode(1, 0) == bytes.fromhex("03 0A 0C 01 00 04")
    assert bookoo.cmd_switch_mode(1, 1) == bytes.fromhex("03 0A 0C 01 01 05")
    assert bookoo.cmd_set_mode_visibility(0x03, 0x00) == bytes.fromhex("03 0A 0E 03 00 04")
    assert bookoo.cmd_get_production_sn_prefix() == bytes.fromhex("03 0A 23 00 00 2A")
    assert bookoo.cmd_get_production_sn_suffix() == bytes.fromhex("03 0A 24 00 00 2D")

    # 2) Parse 20-byte Mini 03 0E mode-info packet, 03 0C firmware packet, and 12-byte 03 23/24 SN
    mini_mode_body = bytes([0x03, 0x0E, 0x01, 0x07] + [0x00] * 15)
    mini_mode_pkt = mini_mode_body + bytes([bookoo.xor_checksum(mini_mode_body)])
    parsed_mode = bookoo.parse_mode_info(mini_mode_pkt)
    assert parsed_mode is not None
    assert parsed_mode.current_mode == 1
    assert parsed_mode.enabled_mask == 0x07
    assert parsed_mode.flow_submode is None
    assert bookoo.parse_mode_info(mini_mode_pkt[:-1] + bytes([mini_mode_pkt[-1] ^ 0xFF])) is None

    ultra_mode_body = bytes([0x03, 0x0E, 0x01, 0x0F, 0x01, 0x02])
    ultra_mode_pkt = ultra_mode_body + bytes([bookoo.xor_checksum(ultra_mode_body)])
    parsed_ultra = bookoo.parse_mode_info(ultra_mode_pkt)
    assert parsed_ultra is not None
    assert parsed_ultra.flow_submode == 1
    assert parsed_ultra.ratio_submode == 2

    fw_body = bytes([0x03, 0x0C, 0x00, 0x8F]) + b"SN240012345678" + bytes([0x01])
    fw_pkt = fw_body + bytes([bookoo.xor_checksum(fw_body)])
    parsed_fw = bookoo.parse_firmware_version(fw_pkt)
    assert parsed_fw is not None
    assert parsed_fw.raw_u16 == 143
    assert parsed_fw.version == "1.4.3"
    assert parsed_fw.model_family == "mini"
    assert parsed_fw.capability_flag == 1
    assert parsed_fw.extra_ascii == "SN240012345678"

    sn1_body = bytes([0x03, 0x23]) + b"BKMINI260"
    sn1_pkt = sn1_body + bytes([bookoo.xor_checksum(sn1_body)])
    sn2_body = bytes([0x03, 0x24]) + b"123456789"
    sn2_pkt = sn2_body + bytes([bookoo.xor_checksum(sn2_body)])
    assert bookoo.parse_production_sn_part(sn1_pkt).text == "BKMINI260"
    assert bookoo.parse_production_sn_part(sn2_pkt).text == "123456789"
    # Unprogrammed 0xFF SN slots are rejected
    ff_sn = bytes([0x03, 0x23] + [0xFF] * 9)
    assert bookoo.parse_production_sn_part(ff_sn + bytes([bookoo.xor_checksum(ff_sn)])) is None

    # 3) BookooBleClient handles both 0xFF11 stream-parser routing and 0xFF12 notifications
    session = BridgeSession()
    client = BookooBleClient(session)
    # 20-byte 03 0C & 03 0E arriving on 0xFF11 are routed via BookooStreamParser callback
    assert client._parser.feed(fw_pkt) == []
    assert client._parser.feed(mini_mode_pkt) == []
    assert session.bookoo_model == "mini"
    assert session.bookoo_firmware_raw == 143
    assert session.bookoo_firmware_version == "1.4.3"
    assert session.bookoo_firmware_capability == 1
    assert session.bookoo_serial_number == "SN240012345678"
    assert session.bookoo_cmd_rx_source == "0xFF11"
    assert session.bookoo_current_mode == 1
    assert session.bookoo_current_mode_label == "Timing"
    assert session.is_bbw_compatible_mode() is True
    assert session.bookoo_enabled_modes_mask == 0x07

    client._handle_cmd_notify(sn1_pkt, source="0xFF12")
    client._handle_cmd_notify(sn2_pkt, source="0xFF12")
    assert session.bookoo_serial_number == "BKMINI260123456789"
    assert session.bookoo_cmd_rx_source == "0xFF12"

    zero_mask_body = bytes([0x03, 0x0E, 0x02, 0x00] + [0x00] * 15)
    client._handle_cmd_notify(zero_mask_body + bytes([bookoo.xor_checksum(zero_mask_body)]))
    assert session.bookoo_current_mode == 2
    assert session.bookoo_current_mode_label == "Auto"
    assert session.is_bbw_compatible_mode() is False
    assert session.bookoo_enabled_modes_mask == 0x07  # 0x00 ignored per official app guard

    session.mark_bookoo_disconnected()
    assert session.bookoo_current_mode is None
    assert session.bookoo_enabled_modes_mask is None
    assert session.bookoo_firmware_raw is None
    assert session.bookoo_firmware_version is None
    assert session.bookoo_serial_number is None
    assert session.bookoo_model is None

    # 4) Web portal mode test API endpoints
    calls: list[tuple[str, tuple[object, ...]]] = []

    async def _noop(*_a, **_kw):
        return True

    async def _refresh() -> bool:
        calls.append(("refresh", ()))
        return True

    async def _switch(mode: int, submode: int | None) -> bool:
        calls.append(("switch", (mode, submode)))
        return True

    async def _vis(a1: int, a2: int) -> bool:
        calls.append(("visibility", (a1, a2)))
        return True

    async def _vis_en(mode: int, en: bool) -> bool:
        calls.append(("visibility_enabled", (mode, en)))
        return True

    async def _ultra_wl(code: int) -> bool:
        calls.append(("ultra_wl", (code,)))
        return True

    async def _ultra_bc(code: int) -> bool:
        calls.append(("ultra_bc", (code,)))
        return True

    async def _ultra_as(cond: int, tm: int) -> bool:
        calls.append(("ultra_as", (cond, tm)))
        return True

    srv = WebPortalServer(
        callbacks=PortalCallbacks(
            get_status=lambda: {"bookoo": {}, "mini": {}, "logs": []},
            scan_bookoo=_noop,
            bind_bookoo=_noop,
            forget_bookoo=_noop,
            tare_bookoo=_noop,
            set_advertise_name=_noop,
            set_keepalive_when_off=_noop,
            start_pairing=_noop,
            stop_pairing=_noop,
            clear_logs=lambda: None,
            refresh_bookoo_mode=_refresh,
            switch_bookoo_mode=_switch,
            set_bookoo_mode_visibility=_vis,
            set_bookoo_mode_enabled=_vis_en,
            set_bookoo_ultra_weight_limit=_ultra_wl,
            set_bookoo_ultra_body_color=_ultra_bc,
            set_bookoo_ultra_auto_stop=_ultra_as,
        ),
        port=0,
    )
    st, _, body = await srv._dispatch("POST", "/api/bookoo/mode/refresh", b"{}")
    assert st == "200 OK" and json.loads(body)["ok"] is True
    st, _, body = await srv._dispatch("POST", "/api/bookoo/mode/switch", b'{"mode":1,"submode":0}')
    assert st == "200 OK" and json.loads(body) == {"ok": True, "mode": 1, "submode": 0}
    st, _, body = await srv._dispatch("POST", "/api/bookoo/mode/visibility", b'{"arg1":3,"arg2":0}')
    assert st == "200 OK" and json.loads(body) == {"ok": True, "arg1": 3, "arg2": 0}
    st, _, body = await srv._dispatch("POST", "/api/bookoo/mode/visibility", b'{"mode":0,"enabled":true}')
    assert st == "200 OK" and json.loads(body) == {"ok": True, "mode": 0, "enabled": True}
    st, _, body = await srv._dispatch(
        "POST", "/api/bookoo/ultra", b'{"weight_limit_code":2,"body_color_code":1,"auto_stop_timing":2}'
    )
    assert st == "200 OK" and json.loads(body)["ok"] is True
    assert calls == [
        ("refresh", ()),
        ("switch", (1, 0)),
        ("visibility", (3, 0)),
        ("visibility_enabled", (0, True)),
        ("ultra_wl", (2,)),
        ("ultra_bc", (1,)),
        ("ultra_as", (2, 1)),
    ]


@pytest.mark.asyncio
async def test_bbw_auto_guard_fw_aware_commands_and_ultra_features() -> None:
    from bookoo_lm_pi.bookoo_client import BookooBleClient

    class _FakeBleClient:
        is_connected = True

    def _drain_queue(c: BookooBleClient) -> list[tuple[str, bytes]]:
        out: list[tuple[str, bytes]] = []
        while not c._cmd_queue.empty():
            lbl, payload, _ = c._cmd_queue.get_nowait()
            out.append((lbl, payload))
        return out

    # 1) Mini v1.4.3: BBW auto-guard enables hidden Timing bit (0x02) + switches to Timing (0x01, 0x00)
    session = BridgeSession()
    client = BookooBleClient(session)
    client._client = _FakeBleClient()

    fw_mini_143 = bytes([0x03, 0x0C, 0x00, 0x8F]) + b"SN240012345678" + bytes([0x01])
    client._handle_cmd_notify(fw_mini_143 + bytes([bookoo.xor_checksum(fw_mini_143)]))
    assert _drain_queue(client) == []  # SN already in 03 0C -> no redundant 0x23/0x24

    # Mini in Weight-only (mode=0) with only bit 0 enabled (mask=0x01)
    bad_mode = bytes([0x03, 0x0E, 0x00, 0x01] + [0x00] * 15)
    client._handle_cmd_notify(bad_mode + bytes([bookoo.xor_checksum(bad_mode)]))
    sent = _drain_queue(client)
    assert [p for _, p in sent] == [
        bookoo.cmd_set_mode_visibility(1, 1),
        bookoo.cmd_switch_mode(1, 0),
        bookoo.cmd_get_mode_config(),
    ]

    # Firmware-aware Mini v1.4.3 shutdown/standby sends ONLY modern 0x15 / 0x25 (no v1.4.2 legacy)
    await client.send_shutdown()
    assert [p for _, p in _drain_queue(client)] == [bookoo.cmd_shutdown()]
    await client.send_reset_standby()
    assert [p for _, p in _drain_queue(client)] == [bookoo.cmd_reset_standby_countdown()]

    # Mini v1.4.2 sends ONLY legacy 0x11 / 0x12
    fw_mini_142 = bytes([0x03, 0x0C, 0x00, 0x8E] + [0x00] * 15)
    client._handle_cmd_notify(fw_mini_142 + bytes([bookoo.xor_checksum(fw_mini_142)]))
    _drain_queue(client)
    await client.send_shutdown()
    assert [p for _, p in _drain_queue(client)] == [bookoo.cmd_shutdown_legacy()]
    await client.send_reset_standby()
    assert [p for _, p in _drain_queue(client)] == [bookoo.cmd_reset_standby_countdown_legacy()]

    # Mode visibility refuses hiding last remaining mode
    session.bookoo_enabled_modes_mask = 0x02
    with pytest.raises(ValueError):
        await client.set_mode_enabled(1, False)

    # 2) Ultra v4.0.1: auto-probes 0x14 + 0x23/0x24, parses 03 10, uses submode=1 & bitmask 0x0E, clamps beep 0..3
    session_u = BridgeSession()
    client_u = BookooBleClient(session_u)
    client_u._client = _FakeBleClient()

    fw_ultra = bytes([0x03, 0x0C, 0x01, 0x91] + [0x00] * 15)  # 401 -> v4.0.1
    client_u._handle_cmd_notify(fw_ultra + bytes([bookoo.xor_checksum(fw_ultra)]))
    assert session_u.bookoo_model == "ultra"
    assert session_u.bookoo_firmware_version == "4.0.1"
    assert session_u.is_ultra_modern is True
    sent_u = [p for _, p in _drain_queue(client_u)]
    assert bookoo.cmd_get_ultra_feature_info() in sent_u
    assert bookoo.cmd_get_production_sn_prefix() in sent_u

    # Parse 03 10 Ultra feature info
    feat_body = bytes([0x03, 0x10, 0x02, 0x01, 0x02, 0x01] + [0x00] * 13)
    client_u._handle_cmd_notify(feat_body + bytes([bookoo.xor_checksum(feat_body)]))
    assert session_u.bookoo_ultra_body_color == 2
    assert session_u.bookoo_ultra_weight_limit == 1
    assert session_u.bookoo_ultra_auto_stop_timing == 2
    assert session_u.bookoo_ultra_auto_stop_ratio == 1

    # Ultra in Timing-Automatic submode (mode=1, flow_sub=2, mask=0x05) -> auto-guard sets mask 0x07 + 0x0C(1,1)
    ultra_auto = bytes([0x03, 0x0E, 0x01, 0x05, 0x02, 0x01])
    client_u._handle_cmd_notify(ultra_auto + bytes([bookoo.xor_checksum(ultra_auto)]))
    assert [p for _, p in _drain_queue(client_u)] == [
        bookoo.cmd_set_mode_visibility(0x07, 0x00),
        bookoo.cmd_switch_mode(1, 1),
        bookoo.cmd_get_mode_config(),
    ]

    # Ultra v4.0.1 clamps beep to 0..3 and never sends Mini v1.4.2 0x11/0x12
    await client_u.send_beep_level(5)
    assert [p for _, p in _drain_queue(client_u)] == [bookoo.cmd_beep_level(3)]
    await client_u.send_shutdown()
    assert [p for _, p in _drain_queue(client_u)] == [bookoo.cmd_shutdown()]
    await client_u.send_reset_standby()
    assert [p for _, p in _drain_queue(client_u)] == [bookoo.cmd_reset_standby_countdown()]
    await client_u.send_ultra_auto_stop(2, target_mode=1)
    assert [p for _, p in _drain_queue(client_u)] == [
        bookoo.cmd_set_auto_stop_modern(1, 2),
        bookoo.cmd_get_ultra_feature_info(),
    ]


async def test_bookoo_instant_discovery_poweroff_keepalive_and_mode_poll_skip(monkeypatch) -> None:
    import time
    from types import SimpleNamespace
    import bookoo_lm_pi.bookoo_client as bc_mod
    from bookoo_lm_pi import bookoo_protocol as bookoo
    from bookoo_lm_pi.bookoo_client import BookooBleClient

    session = BridgeSession()
    client = BookooBleClient(session=session, pinned_mac="E4:31:B9:1E:6A:58")

    # 1. Instant-match _discover_once returns as soon as bound MAC advertises (<< 3.0s)
    class _FakeScanner:
        def __init__(self, detection_callback=None, adapter=None):
            self._cb = detection_callback

        async def __aenter__(self):
            async def _emit():
                await asyncio.sleep(0.02)
                other = SimpleNamespace(address="11:22:33:44:55:66", name="Other")
                adv_other = SimpleNamespace(local_name="Other", service_uuids=[], rssi=-85)
                self._cb(other, adv_other)
                dev = SimpleNamespace(address="E4:31:B9:1E:6A:58", name="BOOKOO_SC 582801")
                adv = SimpleNamespace(local_name="BOOKOO_SC 582801", service_uuids=[bookoo.SERVICE_UUID], rssi=-68)
                self._cb(dev, adv)

            self._task = asyncio.create_task(_emit())
            return self

        async def __aexit__(self, *args):
            if hasattr(self, "_task"):
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass

    monkeypatch.setattr(bc_mod, "BleakScanner", _FakeScanner)
    t0 = time.monotonic()
    found = await client._discover_once()
    elapsed = time.monotonic() - t0
    assert found is not None and found.address == "E4:31:B9:1E:6A:58"
    assert elapsed < 1.0
    assert client._last_rssi == -68
    assert client._last_scan_total == 2

    # 2. Intentional power-off suppresses hot-reconnect spam while real drops stay hot
    assert client._is_intentional_poweroff(0x15, now=100.0) is True
    assert client._is_intentional_poweroff(0x08, now=100.0) is False
    assert client._is_intentional_poweroff(0x13, now=100.0) is False
    client._shutdown_requested_at = 95.0
    assert client._is_intentional_poweroff(None, now=100.0) is True
    assert client._is_intentional_poweroff(0x13, now=120.0) is False

    # 3. Periodic standby keepalive only fires when Mini is connected/idle & FW supports 0x25/0x12
    session.bookoo_model = "mini"
    session.bookoo_firmware_raw = 151
    client._last_standby_keepalive_at = 100.0
    assert client._should_send_standby_keepalive(now=200.0) is False  # Mini not connected yet
    session.on_mini_subscribed()
    session.paired = True
    assert client._should_send_standby_keepalive(now=130.0) is False  # < 60s elapsed
    assert client._should_send_standby_keepalive(now=165.0) is True   # ready!
    session._timer_running = True
    assert client._should_send_standby_keepalive(now=165.0) is False  # suppressed while brewing
    session._timer_running = False
    session.bookoo_firmware_raw = 141
    assert client._should_send_standby_keepalive(now=165.0) is False  # v1.4.1 lacks 0x25/0x12
    session.bookoo_model = "ultra"
    session.bookoo_firmware_raw = 405
    assert client._should_send_standby_keepalive(now=165.0) is True

    # 4. Redundant AUTO_GUARD_GET_MODE(0x0F) skipped when v1.5.1 pushes MODE_INFO automatically
    written: list[bytes] = []

    class _FakeBleakClient:
        is_connected = True

        async def write_gatt_char(self, uuid, payload, response=False):
            written.append(bytes(payload))
            if payload == bookoo.cmd_switch_mode(1, 0):
                # Simulate Mini v1.5.1 immediately pushing 03 0E Timing mode notification
                pushed = bytearray([0x03, 0x0E, 0x01, 0x02] + [0x00] * 15)
                pushed.append(bookoo.xor_checksum(pushed, len(pushed)))
                client._handle_cmd_notify(bytes(pushed), source="0xFF12")

    session.bookoo_model = "mini"
    session.bookoo_firmware_raw = 151
    client._client = _FakeBleakClient()
    client._running = True
    writer_task = asyncio.create_task(client._writer_loop())
    try:
        # Incoming Weight mode (id=0) triggers Auto-Guard -> queues 0x0C + delayed 0x0F
        weight_pkt = bytearray([0x03, 0x0E, 0x00, 0x02] + [0x00] * 15)
        weight_pkt.append(bookoo.xor_checksum(weight_pkt, len(weight_pkt)))
        client._handle_cmd_notify(bytes(weight_pkt), source="0xFF12")
        await asyncio.sleep(0.55)
    finally:
        client._running = False
        writer_task.cancel()
        try:
            await writer_task
        except asyncio.CancelledError:
            pass
    assert written == [bookoo.cmd_switch_mode(1, 0)]


async def test_bookoo_mini_v151_fast_startup_protocol_client_and_endpoint() -> None:
    import json
    from bookoo_lm_pi import bookoo_protocol as bookoo
    from bookoo_lm_pi.bookoo_client import BookooBleClient
    from bookoo_lm_pi.web_server import PORTAL_HTML, PortalCallbacks, WebPortalServer

    # 1. Exact Mini v1.5.1 0x27 packets & checksums
    assert bookoo.cmd_get_fast_startup() == bytes([0x03, 0x0A, 0x27, 0xFF, 0x00, 0xD1])
    assert bookoo.cmd_set_fast_startup(False) == bytes([0x03, 0x0A, 0x27, 0x00, 0x00, 0x2E])
    assert bookoo.cmd_set_fast_startup(True) == bytes([0x03, 0x0A, 0x27, 0x01, 0x00, 0x2F])

    def _mk_reply(val: int) -> bytes:
        buf = bytearray([0x03, 0x27, val] + [0x00] * 16)
        buf.append(bookoo.xor_checksum(buf, len(buf)))
        return bytes(buf)

    assert bookoo.parse_fast_startup(_mk_reply(0)) is False
    assert bookoo.parse_fast_startup(_mk_reply(1)) is True
    assert bookoo.parse_fast_startup(_mk_reply(2)) is None

    # 2. Client auto-probes 0x27 when Mini v1.5.1 connects and updates session on reply
    session = BridgeSession()
    client = BookooBleClient(session=session, pinned_mac="E4:31:B9:1E:6A:58")

    class _FakeBle:
        is_connected = True

    client._client = _FakeBle()
    fw151 = bytearray([0x03, 0x0C, 0x00, 0x97] + list(b"SN2400c422831d") + [0x01])
    fw151.append(bookoo.xor_checksum(fw151, len(fw151)))
    client._handle_cmd_notify(bytes(fw151), source="0xFF12")
    queued = []
    while not client._cmd_queue.empty():
        queued.append(client._cmd_queue.get_nowait())
    assert any(lbl == "GET_FAST_STARTUP(0x27)" and pl == bookoo.cmd_get_fast_startup() for lbl, pl, _ in queued)

    client._handle_cmd_notify(_mk_reply(1), source="0xFF12")
    assert session.bookoo_fast_startup is True
    client._handle_cmd_notify(_mk_reply(0), source="0xFF12")
    assert session.bookoo_fast_startup is False

    # 3. REST endpoint POST /api/bookoo/settings {"fast_startup": true}
    calls: list[bool] = []

    async def _set_fs(flag: bool) -> bool:
        calls.append(flag)
        return True

    async def _noop(*_a, **_kw):
        return True

    cb = PortalCallbacks(
        get_status=lambda: {"bookoo": {"connected": True, "fast_startup": True}, "mini": {}, "logs": []},
        scan_bookoo=lambda: asyncio.sleep(0, result=[]),
        bind_bookoo=_noop,
        forget_bookoo=_noop,
        tare_bookoo=_noop,
        set_advertise_name=_noop,
        set_keepalive_when_off=_noop,
        start_pairing=lambda: asyncio.sleep(0, result=180),
        stop_pairing=_noop,
        clear_logs=lambda: None,
        set_bookoo_fast_startup=_set_fs,
    )
    srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=0)
    st, _, raw = await srv._dispatch("POST", "/api/bookoo/settings", json.dumps({"fast_startup": True}).encode())
    assert st == "200 OK"
    assert json.loads(raw.decode()) == {"ok": True, "fast_startup": True}
    assert calls == [True]
    assert 'id="fastStartupSel"' in PORTAL_HTML


@pytest.mark.asyncio
async def test_bookoo_touch_guard_and_labs_tab() -> None:
    """Mini v1.5.1+ 0x10 touch_guard wire format, 03 0C byte-18 decode, API, Labs tab, and green fw-ok badge."""
    import json
    from bookoo_lm_pi.bookoo_client import BookooBleClient
    from bookoo_lm_pi.web_server import PORTAL_HTML, PortalCallbacks, WebPortalServer

    # 1. Exact Mini v1.5.1 0x10 packets & checksums
    assert bookoo.cmd_set_touch_guard(False) == bytes([0x03, 0x0A, 0x10, 0x00, 0x00, 0x19])
    assert bookoo.cmd_set_touch_guard(True) == bytes([0x03, 0x0A, 0x10, 0x01, 0x00, 0x18])

    # 2. Byte 18 of 03 0C decodes touch_guard on Mini v1.5.1+ (and stays None on older FW)
    def _mk_fw(raw_u16: int, byte18: int) -> bytes:
        buf = bytearray([0x03, 0x0C, (raw_u16 >> 8) & 0xFF, raw_u16 & 0xFF] + list(b"SN2400c422831d") + [byte18])
        buf.append(bookoo.xor_checksum(buf, len(buf)))
        return bytes(buf)

    assert bookoo.parse_firmware_version(_mk_fw(151, 1)).touch_guard is True
    assert bookoo.parse_firmware_version(_mk_fw(151, 0)).touch_guard is False
    assert bookoo.parse_firmware_version(_mk_fw(143, 1)).touch_guard is None

    session = BridgeSession()
    client = BookooBleClient(session=session, pinned_mac="E4:31:B9:1E:6A:58")

    class _FakeBle:
        is_connected = True

    client._client = _FakeBle()
    client._handle_cmd_notify(_mk_fw(151, 0), source="0xFF12")
    assert session.bookoo_touch_guard is False
    while not client._cmd_queue.empty():
        client._cmd_queue.get_nowait()

    assert await client.send_touch_guard(True) is True
    assert session.bookoo_touch_guard is True
    queued = []
    while not client._cmd_queue.empty():
        queued.append(client._cmd_queue.get_nowait())
    assert queued[0][1] == bookoo.cmd_set_touch_guard(True)
    assert queued[1][1] == bookoo.cmd_get_firmware_version()

    # 3. REST endpoint POST /api/bookoo/settings {"touch_guard": true}
    tg_calls: list[bool] = []

    async def _set_tg(flag: bool) -> bool:
        tg_calls.append(flag)
        return True

    async def _noop(*_a, **_kw):
        return True

    cb = PortalCallbacks(
        get_status=lambda: {"bookoo": {"connected": True, "touch_guard": True}, "mini": {}, "logs": []},
        scan_bookoo=lambda: asyncio.sleep(0, result=[]),
        bind_bookoo=_noop,
        forget_bookoo=_noop,
        tare_bookoo=_noop,
        set_advertise_name=_noop,
        set_keepalive_when_off=_noop,
        start_pairing=lambda: asyncio.sleep(0, result=180),
        stop_pairing=_noop,
        clear_logs=lambda: None,
        set_bookoo_touch_guard=_set_tg,
    )
    srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=0)
    st, _, raw = await srv._dispatch("POST", "/api/bookoo/settings", json.dumps({"touch_guard": True}).encode())
    assert st == "200 OK"
    assert json.loads(raw.decode()) == {"ok": True, "touch_guard": True}
    assert tg_calls == [True]

    # 4. Labs tab consolidation & circular green checkmark firmware indicator
    assert 'id="tab-labs"' in PORTAL_HTML
    assert 'data-tab="labs"' in PORTAL_HTML
    assert 'id="touchGuardCheck"' in PORTAL_HTML
    assert "fw-ok" in PORTAL_HTML
