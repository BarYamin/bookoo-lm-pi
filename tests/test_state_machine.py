"""Unit tests for BridgeSession BBW lifecycle, watchdogs, gestures, and safety guards."""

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


def test_bridge_session_full_bbw_lifecycle_and_freshness_gating() -> None:
    now = [100.0]
    session = BridgeSession(clock=lambda: now[0])
    assert session.keepalive_when_off is True
    assert session.should_advertise()
    session.keepalive_when_off = False
    session.ble_debug = True

    # Mini subscribes -> unsolicited INFO 2.8.4 ready until IDENTIFY arrives
    session.on_mini_subscribed()
    assert session.unsolicited_info_if_needed() is not None

    # Mini sends IDENTIFY -> replies with 9-byte STATUS
    ident = acaia.encode_frame(acaia.MSG_IDENTIFY, b"123456789012345")
    act = session.on_mini_write(ident)
    assert len(act.notify_frames) == 1
    assert session.unsolicited_info_if_needed() is None

    # Mini sends LM_MODE_CONFIG [2, 0, 2] -> replies with ACK(0x40) even with ble_debug=True
    mode_act = session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x02\x00\x02"))
    assert mode_act.notify_frames == [acaia.build_ack(0x40)]

    # Mini sets 20 Hz cadence and subscribes to weight notifications
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x07\x00\x32"))
    assert session.stream_interval_ms == 50
    notif_req = acaia.encode_frame(acaia.MSG_EVENT, bytes([5, 0, 1, 1, 2]))
    session.on_mini_write(notif_req)

    # BOOKOO is OFF -> weight stream must stay paused (no stale weights!)
    assert session.next_stream_frames() == []

    # BOOKOO connects and streams 34.50 g
    session.update_bookoo_measurement(bookoo.BookooMeasurement(34.50, 22000, 87, 1.75))
    frames = session.next_stream_frames()
    assert len(frames) == 1
    assert frames[0] == acaia.build_weight_event(34.50, stable=False)

    # Mini sends TARE + LM TIMER START -> relayed to BOOKOO + ACKed
    tare_act = session.on_mini_write(acaia.encode_frame(acaia.MSG_TARE, b"\x00"))
    assert tare_act.send_bookoo_tare is True
    assert acaia.build_ack(0x80) in tare_act.notify_frames

    start_act = session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    assert start_act.send_bookoo_timer == acaia.TimerAction.START
    assert start_act.reset_before_start is True
    assert start_act.notify_frames == [acaia.build_ack(0x00)]

    # Mini sends LM TIMER STOP -> relayed to BOOKOO + ACKed
    stop_act = session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    assert stop_act.send_bookoo_timer == acaia.TimerAction.STOP
    assert stop_act.notify_frames == [acaia.build_ack(0x20)]

    # Advance clock past 1.5 s without BOOKOO updates -> stale gating kicks in
    now[0] += 2.0
    assert not session.is_weight_fresh()
    assert not session.should_advertise()
    assert session.next_stream_frames() == []

    # Enable 3-min Pairing / Test Mode -> advertises and emits 0.00 g keepalive so Mini stays connected
    session.start_pairing(180.0)
    assert session.is_pairing_active()
    assert session.should_advertise()
    assert session.next_stream_frames() == [acaia.build_weight_event(0.0, stable=True)]

    # Pairing expires -> returns to Smart Standby
    now[0] += 181.0
    assert not session.is_pairing_active()
    assert not session.should_advertise()
    assert session.next_stream_frames() == []

    # Optional 0.00 g keepalive switch -> stays advertising & emitting 0.00 g while BOOKOO is off
    session.keepalive_when_off = True
    assert session.should_advertise()
    assert session.next_stream_frames() == [acaia.build_weight_event(0.0, stable=True)]


@pytest.mark.asyncio
async def test_unidentified_client_watchdog_disconnects_stale_central_and_keeps_bookoo() -> None:
    from bookoo_lm_pi.bluez_gatt import DBUS_OM_IFACE, DEVICE_IFACE, LineaMiniBluezServer

    disconnected_paths: list[str] = []

    class FakeDevice:
        def __init__(self, path: str) -> None:
            self._path = path

        async def call_disconnect(self) -> None:
            disconnected_paths.append(self._path)

    class FakeObjectManager:
        async def call_get_managed_objects(self) -> dict:
            return {
                "/org/bluez/hci0/dev_48_01_C5_87_37_F6": {
                    DEVICE_IFACE: {
                        "Connected": True,
                        "Address": "48:01:C5:87:37:F6",
                        "Name": "BOOKOO_SC 8737F6",
                    }
                },
                "/org/bluez/hci0/dev_63_56_9A_D8_5D_AD": {
                    DEVICE_IFACE: {
                        "Connected": True,
                        "Address": "63:56:9A:D8:5D:AD",
                        "Name": "LMZ-BOOKOO",
                    }
                },
                "/org/bluez/hci0/dev_AC_67_B2_D8_7E_9E": {
                    DEVICE_IFACE: {
                        "Connected": False,
                        "Address": "AC:67:B2:D8:7E:9E",
                        "Name": "LINEA_LM026885",
                    }
                },
            }

    class FakeProxy:
        def __init__(self, path: str) -> None:
            self._path = path

        def get_interface(self, iface: str):
            if iface == DBUS_OM_IFACE:
                return FakeObjectManager()
            if iface == DEVICE_IFACE:
                return FakeDevice(self._path)
            raise KeyError(iface)

    class FakeBus:
        async def introspect(self, service: str, path: str) -> str:
            return ""

        def get_proxy_object(self, service: str, path: str, introspection: str) -> FakeProxy:
            return FakeProxy(path)

    session = BridgeSession()
    server = LineaMiniBluezServer(
        session=session,
        exclude_disconnect_mac=lambda: "48:01:C5:87:37:F6",
        unidentified_timeout_sec=0.05,
    )
    server._running = True
    server._bus = FakeBus()  # type: ignore[assignment]

    server._handle_start_notify()
    assert session.subscribed is True
    assert session.paired is False

    await asyncio.sleep(0.12)
    assert disconnected_paths == ["/org/bluez/hci0/dev_63_56_9A_D8_5D_AD"]

    # Clean up background tasks
    if server._info_task and not server._info_task.done():
        server._info_task.cancel()


@pytest.mark.asyncio
async def test_unidentified_client_watchdog_cancelled_by_identify() -> None:
    from bookoo_lm_pi.bluez_gatt import LineaMiniBluezServer

    called = False

    async def fail_disconnect() -> list[str]:
        nonlocal called
        called = True
        return ["SHOULD_NOT_HAPPEN"]

    session = BridgeSession()
    server = LineaMiniBluezServer(session=session, unidentified_timeout_sec=0.05)
    server._running = True
    server._disconnect_stale_centrals = fail_disconnect  # type: ignore[method-assign]

    server._handle_start_notify()
    # Send real Linea Mini IDENTIFY frame
    identify_frame = bytes.fromhex("EF DD 0B 2D 2D 2D 2D 2D 2D 2D 2D 2D 2D 2D 2D 2D 2D 2D 68 3B")
    server._handle_write(identify_frame)
    assert session.paired is True

    await asyncio.sleep(0.12)
    assert called is False

    if server._info_task and not server._info_task.done():
        server._info_task.cancel()


def test_post_tare_zero_hold_suppresses_stale_cup_weight_and_releases_on_zero() -> None:
    now = [100.0]
    session = BridgeSession(clock=lambda: now[0])
    session.on_mini_subscribed()
    session.on_mini_write(acaia.encode_frame(acaia.MSG_IDENTIFY, b"123456789012345"))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EVENT, bytes([5, 0, 1, 1, 2])))

    # Cup sits on BOOKOO Mini (297.0 g)
    session.update_bookoo_measurement(bookoo.BookooMeasurement(297.0, 0, 61, 0.0))
    assert session.next_stream_frames() == [acaia.build_weight_event(297.0, stable=True)]

    # Linea Mini sends TARE at t=100.0
    tare_act = session.on_mini_write(acaia.encode_frame(acaia.MSG_TARE, b"\x00"))
    assert tare_act.send_bookoo_tare is True
    assert acaia.build_weight_event(0.0, stable=True) in tare_act.notify_frames

    # Stale pre-tare frames while real BOOKOO Mini settles (~410 ms) must not leak back
    now[0] = 100.10
    session.update_bookoo_measurement(bookoo.BookooMeasurement(297.0, 100, 60, 0.0))
    assert session.weight_grams == 0.0
    assert session.battery_percent == 60
    assert session.is_weight_fresh() is True
    assert session.next_stream_frames() == [acaia.build_weight_event(0.0, stable=True)]

    now[0] = 100.35
    session.update_bookoo_measurement(bookoo.BookooMeasurement(296.8, 350, 60, -0.4))
    assert session.weight_grams == 0.0
    assert session.flow_gps == 0.0
    assert session.next_stream_frames() == [acaia.build_weight_event(0.0, stable=True)]

    # BOOKOO settles to ~0.0 g at +420 ms -> hold releases immediately
    now[0] = 100.42
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.1, 420, 60, 0.0))
    assert session.weight_grams == 0.1

    # Next espresso drip streams immediately with zero suppression
    now[0] = 100.47
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.8, 470, 60, 1.4))
    assert session.weight_grams == 0.8
    assert session.next_stream_frames() == [acaia.build_weight_event(0.8, stable=False)]

    # Hold also expires cleanly after 600 ms even if weight never drops to <= 0.3 g
    now[0] = 200.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(250.0, 0, 60, 0.0))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_TARE, b"\x00"))

    now[0] = 200.50
    session.update_bookoo_measurement(bookoo.BookooMeasurement(250.0, 500, 60, 0.0))
    assert session.weight_grams == 0.0

    now[0] = 200.65
    session.update_bookoo_measurement(bookoo.BookooMeasurement(250.0, 650, 60, 0.0))
    assert session.weight_grams == 250.0


@pytest.mark.asyncio
async def test_standby_auto_shutdown_fires_only_after_stop_stream_and_grace_period() -> None:
    from bookoo_lm_pi.bluez_gatt import LineaMiniBluezServer
    from bookoo_lm_pi.web_server import PORTAL_HTML

    assert "Auto power-off BOOKOO when Linea Mini enters standby" in PORTAL_HTML
    assert "auto_shutdown_on_standby" in PORTAL_HTML

    shutdown_count = 0

    async def on_shutdown() -> None:
        nonlocal shutdown_count
        shutdown_count += 1

    session = BridgeSession()
    assert session.auto_shutdown_on_standby is True

    server = LineaMiniBluezServer(
        session=session,
        on_standby_shutdown=on_shutdown,
        unidentified_timeout_sec=0.0,
        standby_shutdown_delay_sec=0.05,
    )
    server._running = True

    identify = acaia.encode_frame(acaia.MSG_IDENTIFY, b"123456789012345")
    stop_stream = acaia.encode_frame(acaia.MSG_EXTENDED, b"\x06\x00\x00")

    # 1) Bare disconnect WITHOUT LM_STOP_STREAM (e.g. RF drop / Location Training) -> must NOT shut down
    server._handle_start_notify()
    server._handle_write(identify)
    server._handle_stop_notify()
    await asyncio.sleep(0.10)
    assert shutdown_count == 0

    # 2) LM_STOP_STREAM + disconnect, then Mini reconnects within grace window -> cancelled, must NOT shut down
    server._handle_start_notify()
    server._handle_write(identify)
    server._handle_write(stop_stream)
    assert session.stop_stream_received is True
    server._handle_stop_notify()
    await asyncio.sleep(0.02)
    server._handle_start_notify()
    await asyncio.sleep(0.08)
    assert shutdown_count == 0

    # 3) LM_STOP_STREAM + disconnect and stays disconnected -> powers off BOOKOO after grace window
    server._handle_write(identify)
    server._handle_write(stop_stream)
    server._handle_stop_notify()
    await asyncio.sleep(0.10)
    assert shutdown_count == 1

    # 4) Toggle disabled -> must NOT shut down even after LM_STOP_STREAM + disconnect
    session.auto_shutdown_on_standby = False
    server._handle_start_notify()
    server._handle_write(identify)
    server._handle_write(stop_stream)
    server._handle_stop_notify()
    await asyncio.sleep(0.10)
    assert shutdown_count == 1

    # Clean up any pending helper tasks
    for t in (server._info_task, server._refresh_adv_task, server._standby_shutdown_task):
        if t and not t.done():
            t.cancel()


@pytest.mark.asyncio
async def test_priority_tx_queue_paces_tare_ack_and_yields_weight_stream() -> None:
    import time as _time
    from bookoo_lm_pi.bluez_gatt import LineaMiniBluezServer

    sent: list[tuple[float, bytes]] = []

    class FakeNotifyChar:
        def send_notification(self, data: bytes, *, priority: bool = False) -> bool:
            sent.append((_time.monotonic(), data))
            return True

    session = BridgeSession()
    session.keepalive_when_off = True
    server = LineaMiniBluezServer(session=session, unidentified_timeout_sec=0.0)
    server._running = True
    server._notify_char = FakeNotifyChar()  # type: ignore[assignment]
    server._handle_start_notify()
    server._priority_tx_task = asyncio.create_task(server._priority_tx_loop())

    try:
        # TARE produces 2 priority frames: ACK(0x80) then WEIGHT(0.0g)
        server._handle_write(acaia.encode_frame(acaia.MSG_TARE, b"\x00"))
        assert server._should_yield_stream_to_priority() is True

        await asyncio.sleep(0.09)
        assert len(sent) == 2
        assert sent[0][1] == acaia.build_ack(0x80)
        assert sent[1][1] == acaia.build_weight_event(0.0, stable=True)
        # Frames must be paced (~35 ms apart) instead of colliding at 0 ms on BlueZ D-Bus
        assert (sent[1][0] - sent[0][0]) >= 0.025
    finally:
        server._running = False
        for t in (server._info_task, server._priority_tx_task):
            if t and not t.done():
                t.cancel()


def test_idle_keepalive_throttles_to_5hz_and_jumps_to_20hz_with_live_bookoo() -> None:
    from pathlib import Path

    now = [100.0]
    session = BridgeSession(clock=lambda: now[0])
    session.on_mini_subscribed()
    session.on_mini_write(acaia.encode_frame(acaia.MSG_IDENTIFY, b"123456789012345"))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EVENT, bytes([5, 0, 1, 1, 2])))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, bytes([7, 3, 50])))
    assert session.stream_interval_ms == 50

    # BOOKOO offline -> 0.00g idle keepalive throttles to 200 ms (5 Hz)
    assert session.effective_stream_interval_ms() == 200

    # BOOKOO live -> immediately runs at full 50 ms (20 Hz)
    session.update_bookoo_measurement(bookoo.BookooMeasurement(18.5, 0, 80, 0.0))
    assert session.effective_stream_interval_ms() == 50

    # Service unit disables Wi-Fi power_save on Pi Zero 2 W combo radio
    svc_text = (Path(__file__).resolve().parents[1] / "systemd" / "bookoo-lm-bridge.service").read_text()
    assert "iw dev wlan0 set power_save off" in svc_text


def test_first_drop_timer_arms_on_valve_and_triggers_at_configured_threshold() -> None:
    from bookoo_lm_pi.web_server import PORTAL_HTML, WebPortalServer

    assert "Start scale timer on 1st drop" in PORTAL_HTML
    assert "firstDropInput" in PORTAL_HTML
    assert "timer_start_on_first_drop" in PORTAL_HTML
    assert "first_drop_threshold_g" in PORTAL_HTML

    k1 = WebPortalServer._event_change_key({"bookoo": {}, "mini": {"timer_start_on_first_drop": False, "first_drop_threshold_g": 0.3}})
    k2 = WebPortalServer._event_change_key({"bookoo": {}, "mini": {"timer_start_on_first_drop": True, "first_drop_threshold_g": 0.3}})
    k3 = WebPortalServer._event_change_key({"bookoo": {}, "mini": {"timer_start_on_first_drop": True, "first_drop_threshold_g": 0.8}})
    assert k1 != k2 and k2 != k3

    now = [100.0]
    session = BridgeSession(clock=lambda: now[0])
    session.on_mini_subscribed()
    session.on_mini_write(acaia.encode_frame(acaia.MSG_IDENTIFY, b"123456789012345"))
    session.timer_start_on_first_drop = True
    assert session.set_first_drop_threshold(0.01) == pytest.approx(0.1)
    assert session.set_first_drop_threshold(9.9) == pytest.approx(2.0)
    assert session.set_first_drop_threshold(0.3) == pytest.approx(0.3)

    # 297.2 g cup sits on scale before brew
    assert session.update_bookoo_measurement(bookoo.BookooMeasurement(297.2, 0, 80, 0.0)) is False

    # Linea Mini opens valve (TIMER_START) -> resets BOOKOO, arms 1st drop, does NOT start timer yet
    act = session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    assert act.send_bookoo_timer == acaia.TimerAction.RESET
    assert acaia.build_ack(0x00) in act.notify_frames
    assert session.awaiting_first_drop is True
    assert session.timer_running is False

    # Pre-tare 297.2 g readings must NOT false-trigger 1st drop
    now[0] = 100.1
    assert session.update_bookoo_measurement(bookoo.BookooMeasurement(297.2, 0, 80, 0.0)) is False
    assert session.timer_running is False

    # Linea Mini sends TARE -> zero hold activates, then real BOOKOO settles to 0.0 g
    now[0] = 100.2
    session.on_mini_write(acaia.encode_frame(acaia.MSG_TARE, b"\x00"))
    now[0] = 100.4
    assert session.update_bookoo_measurement(bookoo.BookooMeasurement(297.0, 0, 80, 0.0)) is False
    now[0] = 100.6
    assert session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0)) is False
    assert session.awaiting_first_drop is True

    # 0.1 g vibration noise stays below 0.3 g threshold -> does NOT trigger
    now[0] = 103.5
    assert session.update_bookoo_measurement(bookoo.BookooMeasurement(0.1, 0, 80, 0.2)) is False
    assert session.timer_running is False

    # First real drop hits 0.3 g -> returns True and starts virtual timer!
    now[0] = 103.8
    assert session.update_bookoo_measurement(bookoo.BookooMeasurement(0.3, 0, 80, 0.6)) is True
    assert session.awaiting_first_drop is False
    assert session.timer_running is True

    # Subsequent weight frames do not re-trigger
    now[0] = 104.0
    assert session.update_bookoo_measurement(bookoo.BookooMeasurement(1.0, 200, 80, 1.5)) is False

    # Valve closes (TIMER_STOP) -> stops cleanly
    now[0] = 128.8
    stop_act = session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    assert stop_act.send_bookoo_timer == acaia.TimerAction.STOP
    assert session.timer_running is False
    assert session.timer_elapsed_sec() == pytest.approx(25.0, abs=0.1)

    # Custom 0.8 g threshold + empty flush disarm check
    session.set_first_drop_threshold(0.8)
    now[0] = 200.0
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    assert session.awaiting_first_drop is True
    assert session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0)) is False
    assert session.update_bookoo_measurement(bookoo.BookooMeasurement(0.5, 0, 80, 0.3)) is False
    assert session.timer_running is False
    # Empty flush stops before reaching 0.8 g -> disarms cleanly
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    assert session.awaiting_first_drop is False
    assert session.timer_running is False
    assert session.timer_elapsed_sec() == pytest.approx(0.0)


def test_duplicate_timer_start_retry_preserves_virtual_timer() -> None:
    now = [100.0]
    session = BridgeSession(clock=lambda: now[0])
    session.on_mini_subscribed()

    start_frame = acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00")
    stop_frame = acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01")
    act1 = session.on_mini_write(start_frame)
    assert acaia.build_ack(0x00) in act1.notify_frames
    assert act1.send_bookoo_timer == acaia.TimerAction.START
    assert session.timer_running is True

    # Retries anywhere during the active brew cycle (0.8s, 2.5s, 14.0s) are ACK-only
    for t in (100.8, 102.5, 114.0):
        now[0] = t
        act = session.on_mini_write(start_frame)
        assert acaia.build_ack(0x00) in act.notify_frames
        assert act.send_bookoo_timer is None
        assert session.timer_elapsed_sec() == pytest.approx(t - 100.0, abs=0.01)

    # Closing the brew cycle via TIMER STOP allows the next shot to start cleanly
    now[0] = 125.0
    stop_act = session.on_mini_write(stop_frame)
    assert acaia.build_ack(0x20) in stop_act.notify_frames
    assert stop_act.send_bookoo_timer == acaia.TimerAction.STOP

    now[0] = 130.0
    act_next = session.on_mini_write(start_frame)
    assert act_next.send_bookoo_timer == acaia.TimerAction.START
    assert session.timer_elapsed_sec() == pytest.approx(0.0, abs=0.01)

    # Safety valve: if a TIMER STOP is ever lost, >120s opens a fresh brew cycle
    now[0] = 251.0
    act_stale = session.on_mini_write(start_frame)
    assert act_stale.send_bookoo_timer == acaia.TimerAction.START
    assert session.timer_elapsed_sec() == pytest.approx(0.0, abs=0.01)


def test_mid_shot_start_and_tare_retry_storm_only_executes_once(tmp_path) -> None:
    from bookoo_lm_pi.shot_tracker import ShotTracker

    now = [1000.0]
    tracker = ShotTracker(shots_file=tmp_path / "shots.json", clock=lambda: now[0])
    session = BridgeSession(clock=lambda: now[0], shot_tracker=tracker)
    session.on_mini_subscribed()

    start_frame = acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00")
    stop_frame = acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01")
    tare_frame = acaia.encode_frame(acaia.MSG_TARE, b"\x00")

    def sample(t: float, grams: float, flow: float = 1.8) -> None:
        now[0] = t
        session.update_bookoo_measurement(bookoo.BookooMeasurement(grams, int((t - 1000.0) * 1000), 95, flow))

    # Idle tare before brew cycle still works normally
    sample(999.0, 12.0, 0.0)
    idle_tare = session.on_mini_write(tare_frame)
    assert idle_tare.send_bookoo_tare is True
    assert acaia.build_ack(0x80) in idle_tare.notify_frames
    assert acaia.build_weight_event(0.0, True) in idle_tare.notify_frames

    # Replay the real-world 15 START + 7 TARE retry storm over 14.4s while weight climbs
    # (Cup starts untared at 180.0g so the first TARE relays to BOOKOO, then weight climbs)
    sample(1000.0, 180.0, 0.0)
    bookoo_starts = 0
    bookoo_tares = 0
    events = [
        (1000.0, "start", 180.0),
        (1001.05, "start", 180.0),
        (1001.35, "start", 180.0),
        (1002.40, "tare", 180.0),
        (1003.00, "start", 0.0),
        (1003.60, "start", 0.1),
        (1004.35, "start", 0.4),
        (1005.40, "tare", 1.8),
        (1005.85, "start", 2.5),
        (1006.60, "start", 3.9),
        (1007.50, "start", 5.6),
        (1008.40, "tare", 7.4),
        (1009.00, "start", 8.6),
        (1009.60, "start", 9.8),
        (1010.20, "tare", 11.0),
        (1010.80, "start", 12.2),
        (1012.00, "tare", 14.5),
        (1012.01, "start", 14.5),
        (1012.60, "start", 15.7),
        (1013.20, "tare", 16.9),
        (1013.95, "start", 18.4),
        (1014.40, "tare", 19.3),
    ]
    for t, kind, grams in events:
        sample(t, grams, 1.9 if (grams > 0 and grams < 100.0) else 0.0)
        act = session.on_mini_write(start_frame if kind == "start" else tare_frame)
        if kind == "start":
            assert acaia.build_ack(0x00) in act.notify_frames
            if act.send_bookoo_timer == acaia.TimerAction.START:
                bookoo_starts += 1
        else:
            assert acaia.build_ack(0x80) in act.notify_frames
            if act.send_bookoo_tare:
                bookoo_tares += 1
            else:
                assert session.weight_grams == pytest.approx(grams, abs=0.01)
                assert acaia.build_weight_event(grams, False) in act.notify_frames

    assert bookoo_starts == 1
    assert bookoo_tares == 1
    assert session.weight_grams == pytest.approx(19.3, abs=0.01)
    assert session.timer_elapsed_sec() == pytest.approx(14.4, abs=0.05)

    # Shot finishes normally and records full ~25s duration without mid-shot reset
    sample(1025.0, 28.0, 1.8)
    stop_act = session.on_mini_write(stop_frame)
    assert stop_act.send_bookoo_timer == acaia.TimerAction.STOP
    sample(1026.5, 28.6, 0.1)
    sample(1030.0, 28.6, 0.0)
    assert tracker.last_shot is not None
    assert tracker.last_shot.valve_time_s == pytest.approx(25.0, abs=0.3)
    assert tracker.last_shot.final_weight_g == pytest.approx(28.6, abs=0.1)

    # Next brew cycle executes START and TARE cleanly once again
    sample(1040.0, 180.0, 0.0)
    next_start = session.on_mini_write(start_frame)
    next_tare = session.on_mini_write(tare_frame)
    assert next_start.send_bookoo_timer == acaia.TimerAction.START
    assert next_tare.send_bookoo_tare is True


def test_bookoo_ready_chime_bbw_bbt_continuous_mute_and_midshot(tmp_path) -> None:
    from types import SimpleNamespace
    from bookoo_lm_pi.bookoo_client import BookooBleClient
    from bookoo_lm_pi.shot_tracker import ShotRecord, ShotTracker
    from bookoo_lm_pi.web_server import PORTAL_HTML

    assert 'id="readyChimeCheck"' in PORTAL_HTML
    assert "toggleReadyChime(" in PORTAL_HTML

    now = [100.0]
    tracker = ShotTracker(shots_file=tmp_path / "shots.json", clock=lambda: now[0])
    # Seed 3 real BBW shots so BBT is ready to toggle
    for i in range(3):
        tracker._history.append(
            ShotRecord(
                shot_id=f"s{i}", started_at=f"2026-12-1{i}T08:00:00Z",
                final_weight_g=36.0, valve_cut_g=34.6, drip_tail_g=1.4,
                first_drop_s=3.5, valve_time_s=26.0, extraction_time_s=22.5,
                avg_flow_gps=1.6, peak_flow_gps=2.0, dial_in_tag="balanced",
                dial_in_label="Balanced", dial_in_hint="ok", channeling_detected=False,
                brew_mode="bbw", target_dose_g=36.0, yield_error_g=0.0,
                curve=[[0.0, 0.0, 0.0], [3.5, 0.3, 0.5], [10.0, 10.0, 1.5], [15.0, 18.0, 1.8], [20.0, 26.0, 2.0], [26.0, 34.6, 2.0]],
            )
        )

    session = BridgeSession(clock=lambda: now[0], shot_tracker=tracker)
    client = BookooBleClient(session=session, state_file=tmp_path / "state.json")
    client._client = SimpleNamespace(is_connected=True)

    def drain() -> list[tuple[str, bytes, float]]:
        out = []
        while not client._cmd_queue.empty():
            out.append(client._cmd_queue.get_nowait())
        return out

    # 1) Machine connected in Continuous mode (no target_dose_g) -> silent
    session.on_mini_subscribed()
    session.on_mini_write(acaia.encode_frame(acaia.MSG_IDENTIFY, b"---------------"))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x02\x00\x02"))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EVENT, b"\x09\x00\x01\x01\x02\x02\x05\x03\x04"))
    client._handle_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0, buzzer_level=1))
    assert session.ready_mode is None
    assert drain() == []

    # 2) Machine selects Dose 1 (36.0g) -> 1 crisp beep at scale's buzzer_level=1
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x05\x01\x68"))
    client._handle_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0, buzzer_level=1))
    assert session.ready_mode == "bbw"
    q1 = drain()
    assert len(q1) == 1 and q1[0][1] == bookoo.cmd_beep_level(1)

    # Next frame in same state -> no repeat beep
    now[0] = 100.1
    client._handle_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0, buzzer_level=1))
    assert drain() == []

    # 3) Enable BBT while ready -> 2 beeps (250 ms apart)
    session.set_brew_by_time_enabled(True)
    now[0] = 100.2
    client._handle_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0, buzzer_level=1))
    assert session.ready_mode == "bbt"
    q2 = drain()
    assert len(q2) == 2
    assert q2[0][1] == bookoo.cmd_beep_level(1) and q2[0][2] == 0.0
    assert q2[1][1] == bookoo.cmd_beep_level(1) and q2[1][2] == pytest.approx(0.25)

    # 4) Muted scale (buzzer_level=0) stays silent even on fresh reconnect
    session.mark_bookoo_disconnected()
    now[0] = 105.0
    client._handle_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0, buzzer_level=0))
    assert drain() == []

    # 5) Mid-shot suppression: toggling BBT while timer is running must NOT beep
    session.set_brew_by_time_enabled(False)
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    now[0] = 106.0
    client._handle_measurement(bookoo.BookooMeasurement(1.0, 500, 80, 1.0, buzzer_level=2))
    assert drain() == []


def test_empty_flush_auto_resets_timer_while_protecting_real_shots_and_choked_aborts() -> None:
    now = [100.0]
    session = BridgeSession(clock=lambda: now[0])
    session.on_mini_subscribed()
    start_frame = acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00")
    tare_frame = acaia.encode_frame(acaia.MSG_TARE, b"\x00")
    stop_frame = acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01")

    # 1) 2.2s empty flush (< 1.0g, <= 4.0s) -> BOOKOO RESET + virtual timer 0.0 + ACK(0x20) to Mini
    session.update_bookoo_measurement(bookoo.BookooMeasurement(-150.0, 0, 80, 0.0))
    session.on_mini_write(start_frame)
    now[0] = 100.1
    session.on_mini_write(tare_frame)
    now[0] = 100.3
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 200, 80, 0.0))
    now[0] = 102.2
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 2100, 80, 0.0))
    flush_stop = session.on_mini_write(stop_frame)
    assert flush_stop.send_bookoo_timer == acaia.TimerAction.RESET
    assert flush_stop.notify_frames == [acaia.build_ack(0x20)]
    assert session.timer_running is False
    assert session.timer_elapsed_sec() == pytest.approx(0.0)

    # 2) Long choked abort (6.0s > 4.0s, 0.0g) -> normal STOP (keeps 6.0s visible)
    now[0] = 110.0
    session.on_mini_write(start_frame)
    now[0] = 110.1
    session.on_mini_write(tare_frame)
    now[0] = 116.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 5900, 80, 0.0))
    choked_stop = session.on_mini_write(stop_frame)
    assert choked_stop.send_bookoo_timer == acaia.TimerAction.STOP
    assert session.timer_elapsed_sec() == pytest.approx(6.0, abs=0.05)

    # 3) Real shot (35.0g, 25s) + duplicate 2nd TIMER_STOP 1s later -> NEVER resets real shot timer
    now[0] = 130.0
    session.on_mini_write(start_frame)
    now[0] = 130.1
    session.on_mini_write(tare_frame)
    now[0] = 130.4
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 300, 80, 0.0))
    now[0] = 155.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(35.0, 25000, 80, 1.8))
    shot_stop1 = session.on_mini_write(stop_frame)
    assert shot_stop1.send_bookoo_timer == acaia.TimerAction.STOP
    assert session.timer_elapsed_sec() == pytest.approx(25.0, abs=0.05)

    now[0] = 156.0
    shot_stop2 = session.on_mini_write(stop_frame)
    assert shot_stop2.send_bookoo_timer == acaia.TimerAction.STOP
    assert session.timer_elapsed_sec() == pytest.approx(25.0, abs=0.05)


@pytest.mark.asyncio
async def test_smart_standby_offline_bookoo_no_fake_acks_zombie_disconnect_and_direct_fallback() -> None:
    from bookoo_lm_pi.bluez_gatt import LineaMiniBluezServer
    from bookoo_lm_pi.bookoo_client import BookooBleClient

    now = [100.0]
    session = BridgeSession(clock=lambda: now[0])
    session.keepalive_when_off = False
    session.on_mini_subscribed()
    session.paired = True
    session.streaming_enabled = True

    start_pkt = bytes.fromhex("EF DD 26 00 00 00 00 00")
    tare_pkt = bytes.fromhex("EF DD 04 00 00 00")
    stop_pkt = bytes.fromhex("EF DD 26 00 00 01 01 00")

    a_start = session.on_mini_write(start_pkt)
    assert a_start.notify_frames == []
    assert a_start.send_bookoo_timer is None
    assert not session.valve_is_open

    a_tare = session.on_mini_write(tare_pkt)
    assert a_tare.notify_frames == []
    assert a_tare.send_bookoo_tare is False

    a_stop = session.on_mini_write(stop_pkt)
    assert a_stop.notify_frames == []
    assert a_stop.send_bookoo_timer is None

    disconnected_peers: list[str] = []
    scan_pauses: list[int] = []
    srv = LineaMiniBluezServer(
        session=session,
        advertise_name="LMZ-TEST",
        on_mini_disconnected=lambda: scan_pauses.append(1),
        smart_standby_disconnect_grace_sec=5.0,
    )
    srv._running = True

    async def _fake_disconnect() -> list[str]:
        disconnected_peers.append("AA:BB:CC:DD:EE:FF")
        srv._handle_stop_notify()
        return ["AA:BB:CC:DD:EE:FF (Linea Mini)"]

    srv._disconnect_stale_centrals = _fake_disconnect  # type: ignore[method-assign]

    assert await srv.check_smart_standby_disconnect(now=100.0) is False
    assert await srv.check_smart_standby_disconnect(now=104.9) is False
    assert disconnected_peers == []

    assert await srv.check_smart_standby_disconnect(now=105.0) is True
    assert disconnected_peers == ["AA:BB:CC:DD:EE:FF"]
    assert not session.subscribed
    assert scan_pauses == []

    session.keepalive_when_off = True
    session.on_mini_subscribed()
    assert await srv.check_smart_standby_disconnect(now=200.0) is False
    assert await srv.check_smart_standby_disconnect(now=220.0) is False
    assert session.subscribed

    client = BookooBleClient(session, pinned_mac="AA:BB:CC:11:22:33")
    assert client._should_try_direct_connect(now=10.0) is False
    client._scan_misses = 2
    assert client._should_try_direct_connect(now=10.0) is True
    client._last_direct_connect_at = 10.0
    assert client._should_try_direct_connect(now=20.0) is False
    assert client._should_try_direct_connect(now=41.0) is True
    client._scan_misses = 1
    client._last_direct_connect_at = 41.0
    client._prefer_direct_reconnect = True
    assert client._should_try_direct_connect(now=42.0) is True


def test_platter_tap_detector_triple_tap_and_false_positive_rejection() -> None:
    from bookoo_lm_pi.tap_detector import PlatterTapDetector

    det = PlatterTapDetector()

    # 1) Establish baseline at 0.0 g, then perform 3 crisp taps at 10 Hz
    for i in range(4):
        assert det.feed(0.0, now=10.0 + i * 0.1) is None
    # Tap 1 (peak +45g, returns in 0.2s)
    assert det.feed(45.0, now=10.4) is None
    assert det.feed(18.0, now=10.5) is None
    assert det.feed(0.2, now=10.6) is None
    # Tap 2 (peak +60g, returns in 0.1s)
    assert det.feed(60.0, now=10.8) is None
    assert det.feed(-0.8, now=10.9) is None
    # Tap 3 (peak +52g, returns in 0.1s) -> fires triple_tap!
    assert det.feed(52.0, now=11.1) is None
    evt = det.feed(0.1, now=11.2)
    assert evt is not None
    assert evt.gesture == "triple_tap"
    assert evt.peaks_g == pytest.approx((45.0, 60.0, 52.0), abs=0.2)
    assert evt.span_s == pytest.approx(0.7, abs=0.05)

    # 2) Cooldown blocks immediate re-trigger within 2.5s
    for offset in (11.5, 11.9, 12.3):
        assert det.feed(50.0, now=offset) is None
        assert det.feed(0.0, now=offset + 0.1) is None

    # 3) Cup placement (stays elevated > 0.65s) is rejected and becomes new baseline (185.0g)
    for i in range(12):
        assert det.feed(185.0, now=20.0 + i * 0.1) is None

    # 4) Triple-tap ON TOP OF resting cup (185.0g -> ~235g -> 185.0g) works cleanly
    assert det.feed(235.0, now=21.5) is None
    assert det.feed(185.2, now=21.6) is None
    assert det.feed(240.0, now=21.9) is None
    assert det.feed(184.8, now=22.0) is None
    assert det.feed(225.0, now=22.3) is None
    evt2 = det.feed(185.1, now=22.4)
    assert evt2 is not None
    assert evt2.gesture == "triple_tap"

    # 5) Cup lift (185g -> 0g) never triggers
    for i in range(6):
        assert det.feed(0.0, now=30.0 + i * 0.1) is None

    # 6) Long wiping/leaning presses (0.8s each) are rejected
    for start in (32.0, 33.5, 35.0):
        for step in range(9):
            assert det.feed(40.0, now=start + step * 0.1) is None
        assert det.feed(0.0, now=start + 0.9) is None

    # 7) 2 taps then >1.2s pause expires; 3rd tap alone does not trigger
    for i in range(4):
        assert det.feed(0.0, now=40.0 + i * 0.1) is None
    assert det.feed(40.0, now=40.5) is None
    assert det.feed(0.0, now=40.6) is None
    assert det.feed(42.0, now=40.9) is None
    assert det.feed(0.0, now=41.0) is None
    assert det.feed(0.0, now=42.5) is None
    assert det.feed(45.0, now=42.6) is None
    assert det.feed(0.0, now=42.7) is None


@pytest.mark.asyncio
async def test_session_triple_tap_chime_suppression_sse_and_ha_event() -> None:
    from pathlib import Path
    from bookoo_lm_pi.bookoo_client import BookooBleClient
    from bookoo_lm_pi.web_server import PORTAL_HTML, WebPortalServer

    now = [100.0]
    session = BridgeSession(clock=lambda: now[0])
    client = BookooBleClient(session)

    queued: list[tuple[str, bytes, float]] = []
    client._enqueue = lambda label, payload, delay: (queued.append((label, payload, delay)) or True)  # type: ignore[method-assign]

    def _m(g: float, t: float) -> bookoo.BookooMeasurement:
        now[0] = t
        return bookoo.BookooMeasurement(g, 0, 85, 0.0, buzzer_level=2)

    # Idle baseline + triple-tap triggers last_tap_event + 2-beep TAP_CHIME
    for i in range(4):
        client._handle_measurement(_m(0.0, 100.0 + i * 0.1))
    client._handle_measurement(_m(48.0, 100.5))
    client._handle_measurement(_m(0.0, 100.6))
    client._handle_measurement(_m(55.0, 100.9))
    client._handle_measurement(_m(0.1, 101.0))
    client._handle_measurement(_m(50.0, 101.3))
    client._handle_measurement(_m(0.0, 101.4))

    assert session.last_tap_event is not None
    assert session.last_tap_event["seq"] == 1
    assert session.last_tap_event["gesture"] == "triple_tap"
    assert len(session.last_tap_event["peaks_g"]) == 3
    tap_chimes = [lbl for lbl, _, _ in queued if lbl.startswith("TAP_CHIME(")]
    assert len(tap_chimes) == 2

    # Suppressed while valve is open and within 3s of valve close
    session.on_mini_subscribed()
    session.on_mini_write(acaia.encode_frame(acaia.MSG_IDENTIFY, b"---------------"))
    now[0] = 110.0
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    for i in range(4):
        client._handle_measurement(_m(0.0, 110.1 + i * 0.1))
    for t in (110.6, 110.9, 111.2):
        client._handle_measurement(_m(50.0, t))
        client._handle_measurement(_m(0.0, t + 0.1))
    assert session.last_tap_event["seq"] == 1  # unchanged during brew

    # Close valve at 112.0 -> still suppressed at 113.0 (< 3s guard)
    now[0] = 112.0
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    for i in range(4):
        client._handle_measurement(_m(0.0, 112.2 + i * 0.1))
    for t in (112.7, 113.0, 113.3):
        client._handle_measurement(_m(50.0, t))
        client._handle_measurement(_m(0.0, t + 0.1))
    assert session.last_tap_event["seq"] == 1  # still guarded

    # Portal HTML, SSE key, and HA component files include tap gesture support
    assert "tapGesturesCheck" in PORTAL_HTML
    assert "tap_gestures_enabled" in PORTAL_HTML
    k1 = WebPortalServer._event_change_key({"bookoo": {"tap_gestures_enabled": True, "last_tap_event": None}, "mini": {}})
    k2 = WebPortalServer._event_change_key({"bookoo": {"tap_gestures_enabled": True, "last_tap_event": {"seq": 1}}, "mini": {}})
    k3 = WebPortalServer._event_change_key({"bookoo": {"tap_gestures_enabled": False, "last_tap_event": {"seq": 1}}, "mini": {}})
    assert k1 != k2 and k2 != k3

    cc_dir = Path(__file__).resolve().parents[1] / "custom_components" / "bookoo_lm_pi"
    assert "Platform.EVENT" in (cc_dir / "const.py").read_text(encoding="utf-8")
    event_src = (cc_dir / "event.py").read_text(encoding="utf-8")
    assert "BookooScaleTapEvent" in event_src
    assert '"triple_tap"' in event_src
    assert "BookooTapGesturesSwitch" in (cc_dir / "switch.py").read_text(encoding="utf-8")
    assert "BookooAutoTareOnCupSwitch" in (cc_dir / "switch.py").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_cup_auto_tare_detector_and_session_brew_safety() -> None:
    from bookoo_lm_pi.bookoo_client import BookooBleClient
    from bookoo_lm_pi.tap_detector import CupAutoTareDetector
    from bookoo_lm_pi.web_server import PORTAL_HTML, WebPortalServer

    det = CupAutoTareDetector()

    # 1) Establish empty baseline at 0.0g
    for i in range(4):
        assert det.feed(0.0, now=10.0 + i * 0.1) is None

    # 2) Quick finger tap (peak 55g for 0.2s) does NOT trigger auto-tare
    assert det.feed(55.0, now=10.5) is None
    assert det.feed(0.0, now=10.6) is None

    # 3) 18.5g coffee bean dose (< 35g) does NOT trigger auto-tare
    for i in range(12):
        assert det.feed(18.5, now=11.0 + i * 0.1) is None
    for i in range(4):
        assert det.feed(0.0, now=13.0 + i * 0.1) is None

    # 4) Place 140g glass (brief landing bounce 145g -> settles at 140.0g for 0.8s) -> triggers!
    assert det.feed(145.0, now=15.0) is None
    fired = None
    for i in range(1, 11):
        res = det.feed(140.0 + (0.1 if i % 2 == 0 else 0.0), now=15.0 + i * 0.1)
        if res is not None:
            fired = res
            break
    assert fired is not None
    assert fired.cup_grams == pytest.approx(140.05, abs=0.3)
    assert fired.settled_grams == pytest.approx(140.05, abs=0.3)

    # 5) After scale tares to 0.0g, lifting glass (-140g) never tares, and placing same glass back (0.0g) never double-tares
    for i in range(6):
        assert det.feed(0.0, now=19.0 + i * 0.1) is None
    for i in range(12):
        assert det.feed(-140.0, now=20.0 + i * 0.1) is None
    for i in range(12):
        assert det.feed(0.1, now=22.0 + i * 0.1) is None

    # 6) Lifting glass (-140g) then placing a heavier 220g mug (+80g) triggers auto-tare!
    for i in range(6):
        assert det.feed(-140.0, now=25.0 + i * 0.1) is None
    fired2 = None
    for i in range(12):
        res = det.feed(80.0, now=26.0 + i * 0.1)
        if res is not None:
            fired2 = res
            break
    assert fired2 is not None
    assert fired2.cup_grams == pytest.approx(220.0, abs=0.5)
    assert fired2.settled_grams == pytest.approx(80.0, abs=0.5)

    # 7) End-to-end BridgeSession + BookooBleClient: auto-tares on glass, NEVER tares finished espresso after shot!
    now = [100.0]
    session = BridgeSession(clock=lambda: now[0])
    client = BookooBleClient(session)
    queued: list[tuple[str, bytes, float]] = []
    client._enqueue = lambda label, payload, delay: (queued.append((label, payload, delay)) or True)  # type: ignore[method-assign]

    def _m(g: float, t: float) -> bookoo.BookooMeasurement:
        now[0] = t
        return bookoo.BookooMeasurement(g, 0, 85, 0.0, buzzer_level=1)

    for i in range(4):
        client._handle_measurement(_m(0.0, 100.0 + i * 0.1))
    for i in range(12):
        client._handle_measurement(_m(150.0, 100.5 + i * 0.1))
    assert any(lbl == "AUTO_TARE" for lbl, _, _ in queued)
    queued.clear()

    # Pull a shot to 36g, close valve, wait past 3s guard -> finished 36g shot must NOT be auto-tared!
    session.on_mini_subscribed()
    session.on_mini_write(acaia.encode_frame(acaia.MSG_IDENTIFY, b"---------------"))
    now[0] = 110.0
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    for i in range(10):
        client._handle_measurement(_m(i * 4.0, 111.0 + i * 0.5))
    now[0] = 120.0
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    # Finished 36g espresso sits steadily on scale past the 3s guard (120..128s)
    for i in range(40):
        client._handle_measurement(_m(36.0, 120.2 + i * 0.2))
    assert not any(lbl == "AUTO_TARE" for lbl, _, _ in queued)

    assert "autoTareOnCupCheck" in PORTAL_HTML
    assert "auto_tare_on_cup" in PORTAL_HTML
    k1 = WebPortalServer._event_change_key({"bookoo": {"auto_tare_on_cup": True}, "mini": {}})
    k2 = WebPortalServer._event_change_key({"bookoo": {"auto_tare_on_cup": False}, "mini": {}})
    assert k1 != k2


def test_skip_redundant_bookoo_tare_when_already_zeroed_and_stable(tmp_path) -> None:
    from bookoo_lm_pi.shot_tracker import ShotTracker

    now = [2000.0]
    tracker = ShotTracker(shots_file=tmp_path / "shots.json", clock=lambda: now[0])
    session = BridgeSession(clock=lambda: now[0], shot_tracker=tracker)
    session.on_mini_subscribed()
    session.on_mini_write(acaia.encode_frame(acaia.MSG_IDENTIFY, b"-" * 15))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EVENT, bytes([5, 0, 1, 1, 2])))

    start_frame = acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00")
    tare_frame = acaia.encode_frame(acaia.MSG_TARE, b"\x00")
    stop_frame = acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01")

    # 1. Scale already tared (0.00g, +0.04g, -0.05g) and stable -> skip physical BOOKOO TARE
    for zeroish in (0.0, 0.04, -0.05):
        now[0] += 10.0
        session.update_bookoo_measurement(bookoo.BookooMeasurement(zeroish, 0, 95, 0.0))
        start_act = session.on_mini_write(start_frame)
        assert start_act.send_bookoo_timer == acaia.TimerAction.START
        tare_act = session.on_mini_write(tare_frame)
        assert tare_act.send_bookoo_tare is False
        assert acaia.build_ack(0x80) in tare_act.notify_frames
        assert acaia.build_weight_event(0.0, True) in tare_act.notify_frames
        assert session._tare_hold_until <= now[0]
        assert session._brew_cycle_tare_done is True

        # Subsequent mid-shot retry is still ignored as a duplicate (returns live weight)
        now[0] += 2.0
        session.update_bookoo_measurement(bookoo.BookooMeasurement(4.2, 2000, 95, 1.5))
        dup_tare = session.on_mini_write(tare_frame)
        assert dup_tare.send_bookoo_tare is False
        assert acaia.build_ack(0x80) in dup_tare.notify_frames
        assert acaia.build_weight_event(4.2, False) in dup_tare.notify_frames

        # End cycle cleanly
        now[0] += 1.0
        session.on_mini_write(stop_frame)

    # 2. Slight drift (> 0.05g) MUST still send real BOOKOO TARE
    now[0] += 10.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.10, 0, 95, 0.0))
    session.on_mini_write(start_frame)
    drift_tare = session.on_mini_write(tare_frame)
    assert drift_tare.send_bookoo_tare is True
    assert acaia.build_ack(0x80) in drift_tare.notify_frames
    now[0] += 1.0
    session.on_mini_write(stop_frame)

    # 3. Unstable at 0.00g (|flow| >= 0.05 g/s) MUST still send real BOOKOO TARE
    now[0] += 10.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 95, 0.25))
    assert session.is_stable is False
    session.on_mini_write(start_frame)
    unstable_tare = session.on_mini_write(tare_frame)
    assert unstable_tare.send_bookoo_tare is True
    now[0] += 1.0
    session.on_mini_write(stop_frame)

    # 4. Active tare-hold (synthetic 0.0g while previous tare hasn't settled) MUST still send TARE
    now[0] += 10.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(180.0, 0, 95, 0.0))
    first_idle_tare = session.on_mini_write(tare_frame)
    assert first_idle_tare.send_bookoo_tare is True
    assert session.weight_grams == 0.0
    assert session._tare_hold_until > now[0]
    now[0] += 0.1
    session.on_mini_write(start_frame)
    hold_tare = session.on_mini_write(tare_frame)
    assert hold_tare.send_bookoo_tare is True
