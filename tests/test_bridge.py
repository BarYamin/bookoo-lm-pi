"""Unit tests for Acaia/BOOKOO codecs, bridge state machine, and BlueZ D-Bus GATT tree."""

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


def make_bookoo_frame(
    grams_centi: int,
    negative: bool = False,
    timer_ms: int = 12345,
    flow_centi: int = 185,
    battery: int = 88,
    packet_type: int = 11,
) -> bytes:
    frame = bytearray(20)
    frame[0] = 3
    frame[1] = packet_type
    frame[2] = (timer_ms >> 16) & 0xFF
    frame[3] = (timer_ms >> 8) & 0xFF
    frame[4] = timer_ms & 0xFF
    frame[5] = 0
    frame[6] = ord("-") if negative else ord("+")
    frame[7] = (grams_centi >> 16) & 0xFF
    frame[8] = (grams_centi >> 8) & 0xFF
    frame[9] = grams_centi & 0xFF
    frame[10] = ord("+")
    frame[11] = (flow_centi >> 8) & 0xFF
    frame[12] = flow_centi & 0xFF
    frame[13] = battery
    frame[19] = bookoo.xor_checksum(bytes(frame), 19)
    return bytes(frame)


def test_bookoo_parser_and_commands() -> None:
    live = make_bookoo_frame(grams_centi=3642, timer_ms=28400, flow_centi=185, battery=92)
    m = bookoo.parse_measurement(live)
    assert m is not None
    assert m.grams == pytest.approx(36.42, abs=0.001)
    assert m.timer_ms == 28400
    assert m.battery_percent == 92
    assert m.flow_gps == pytest.approx(1.85, abs=0.001)

    neg = bookoo.parse_measurement(make_bookoo_frame(grams_centi=150, negative=True))
    assert neg is not None and neg.grams == pytest.approx(-1.50, abs=0.001)

    bad = bytearray(live)
    bad[19] ^= 0xFF
    assert bookoo.parse_measurement(bytes(bad)) is None

    parser = bookoo.BookooStreamParser()
    aux = make_bookoo_frame(grams_centi=1800, packet_type=15)
    assert parser.feed(aux) == []
    assert parser.feed(live[:7]) == []
    out = parser.feed(live[7:])
    assert len(out) == 1 and out[0].grams == pytest.approx(36.42, abs=0.001)

    assert bookoo.cmd_tare() == bytes([0x03, 0x0A, 0x01, 0x00, 0x00, 0x08])
    assert bookoo.cmd_timer_start() == bytes([0x03, 0x0A, 0x04, 0x00, 0x00, 0x0D])
    assert bookoo.cmd_timer_stop() == bytes([0x03, 0x0A, 0x05, 0x00, 0x00, 0x0C])
    assert bookoo.cmd_timer_reset() == bytes([0x03, 0x0A, 0x06, 0x00, 0x00, 0x0F])


def test_acaia_decoder_and_dis_helpers() -> None:
    dec = acaia.AcaiaStreamDecoder()
    tare = acaia.encode_frame(acaia.MSG_TARE, b"\x00")
    lm_start = acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00")
    lm_stop = acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01")
    lm_20hz = acaia.encode_frame(acaia.MSG_EXTENDED, b"\x07\x00\x32")

    # Feed fragmented across arbitrary chunk boundaries
    blob = tare + lm_start + lm_stop + lm_20hz
    cmds = dec.feed(blob[:11]) + dec.feed(blob[11:])
    assert len(cmds) == 4
    assert isinstance(cmds[0], acaia.CmdTare)
    assert isinstance(cmds[1], acaia.CmdTimer)
    assert cmds[1].action == acaia.TimerAction.START and cmds[1].reset_before_start
    assert isinstance(cmds[2], acaia.CmdTimer) and cmds[2].action == acaia.TimerAction.STOP
    assert isinstance(cmds[3], acaia.CmdLmExtended)
    assert cmds[3].kind == acaia.LmExtendedKind.SAMPLE_RATE_CONFIG and cmds[3].p2 == 50

    assert acaia.build_serial_number("B8:27:EB:12:34:56") == "B827EB123456"
    assert acaia.build_system_id("B8:27:EB:12:34:56") == bytes(
        [0x56, 0x34, 0x12, 0xFE, 0xFF, 0xEB, 0x27, 0xB8]
    )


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


def test_bluez_gatt_application_and_advertisement_schema() -> None:
    session = BridgeSession()
    received: list[bytes] = []
    sub_events: list[str] = []

    app, notify_char = build_lunar_gatt_app(
        session=session,
        adapter_mac="B8:27:EB:11:22:33",
        on_write_bytes=received.append,
        on_start_notify=lambda: sub_events.append("start"),
        on_stop_notify=lambda: sub_events.append("stop"),
    )

    managed = app.get_managed_objects()
    # 3 services + (1 + 3 + 8) = 12 characteristics = 15 managed D-Bus objects
    assert len(managed) == 15

    # Validate real dbus-fast introspection succeeds for all exported D-Bus interfaces
    assert app.introspect().name == "org.freedesktop.DBus.ObjectManager"
    assert notify_char.introspect().name == GATT_CHAR_IFACE

    service_uuids = {
        props[GATT_SERVICE_IFACE]["UUID"].value
        for props in managed.values()
        if GATT_SERVICE_IFACE in props
    }
    assert service_uuids == {
        acaia.AIR_PATCH_SERVICE_UUID,
        acaia.SERVICE_UUID,
        acaia.DIS_SERVICE_UUID,
    }

    char_uuids = {
        props[GATT_CHAR_IFACE]["UUID"].value
        for props in managed.values()
        if GATT_CHAR_IFACE in props
    }
    assert acaia.CHAR_NOTIFY_UUID in char_uuids
    assert acaia.CHAR_WRITE_UUID in char_uuids
    assert acaia.DIS_SYSTEM_ID_UUID in char_uuids

    notify_char.start_notify()
    assert sub_events == ["start"]
    notify_char.write_value(b"\xef\xdd", {})
    assert received == [b"\xef\xdd"]
    notify_char.stop_notify()
    assert sub_events == ["start", "stop"]

    adv = LmzAdvertisement(local_name="LMZ-BOOKOO")
    assert adv.introspect().name == "org.bluez.LEAdvertisement1"
    assert adv.LocalName == "LMZ-BOOKOO"
    assert adv.Type == "peripheral"
    assert adv.Discoverable is True
    assert adv.ServiceUUIDs == [acaia.SERVICE_UUID]
    assert adv.ManufacturerData[acaia.ACAIA_MANUFACTURER_ID].value == b"01"

    adv_no_uuid = LmzAdvertisement(local_name="LMZ-BOOKOO", include_service_uuid=False)
    assert adv_no_uuid.ServiceUUIDs == []

    fast_adv = FastLmzAdvertisement(local_name="LMZ-BOOKOO")
    assert fast_adv.introspect().name == "org.bluez.LEAdvertisement1"
    assert fast_adv.MinInterval == 100
    assert fast_adv.MaxInterval == 150

    adv_ind, scan_rsp = build_lmz_adv_payloads("LMZ-112233")
    assert adv_ind.startswith(b"\x02\x01\x06")
    assert b"\x0b\x09LMZ-112233" in adv_ind
    assert adv_ind.endswith(b"\x05\xff\x42\x4201")
    assert len(adv_ind) == 21
    assert scan_rsp == bytes.fromhex("110755e405d2af9fa98fe54a7dfe43535349")

    # Long names must stay <= 28 bytes so kernel TX Power (3 B) fits in 31 B ADV_IND
    long_adv, _ = build_lmz_adv_payloads("LMZ-VERYLONGSCALENAME123456")
    assert len(long_adv) <= 28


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


def test_verbose_ble_logging_captures_unknown_and_aux_writes(caplog) -> None:
    import logging

    session = BridgeSession()
    session.ble_debug = True
    app, notify_char = build_lunar_gatt_app(
        session=session,
        adapter_mac="B8:27:EB:11:22:33",
        on_write_bytes=lambda payload: session.on_mini_write(payload),
        on_start_notify=session.on_mini_subscribed,
        on_stop_notify=session.on_mini_unsubscribed,
    )

    with caplog.at_level(logging.INFO):
        # Write an unknown opcode on 1E4D -> logs raw RX hex + BLE UNKNOWN warning
        notify_char.write_value(bytes([0xEF, 0xDD, 0x99, 0x01]), {})
        # Write to auxiliary Control Point 4C8A -> logs BLE RX AUX 4C8A
        cp_char = app.services[1].characteristics[2]
        cp_char.write_value(bytes([0x01, 0x02, 0x03]), {})

    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "BLE RX 1E4D" in messages
    assert "BLE UNKNOWN type=0x99" in messages
    assert "BLE RX AUX 4C8A [3B]: 01 02 03" in messages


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


def test_portal_html_offloads_dhms_uptime_and_tracks_client_subscribed() -> None:
    from bookoo_lm_pi.web_server import PORTAL_HTML, WebPortalServer

    assert "function fmtUptime(totalSec)" in PORTAL_HTML
    assert "syncUptime(d.version, d.uptime_s);" in PORTAL_HTML
    assert "setInterval(renderUptime, 1000);" in PORTAL_HTML
    assert "Client subscribed (awaiting IDENTIFY...)" in PORTAL_HTML

    k1 = WebPortalServer._event_change_key({"bookoo": {}, "mini": {"connected": False, "client_subscribed": False}})
    k2 = WebPortalServer._event_change_key({"bookoo": {}, "mini": {"connected": False, "client_subscribed": True}})
    assert k1 != k2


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


def test_bookoo_protocol_settings_commands_and_telemetry_parsing() -> None:
    # Exact wire hex bytes per BooKooCode/OpenSource bookoo_mini_scale/protocols.md
    assert bookoo.cmd_beep_level(0) == bytes.fromhex("03 0A 02 00 00 0B")
    assert bookoo.cmd_beep_level(3) == bytes.fromhex("03 0A 02 00 03 08")
    assert bookoo.cmd_beep_level(99) == bytes.fromhex("03 0A 02 00 05 0E")  # clamped to 5
    assert bookoo.cmd_auto_off_minutes(10) == bytes.fromhex("03 0A 03 00 0A 00")
    assert bookoo.cmd_auto_off_minutes(1) == bytes.fromhex("03 0A 03 00 05 0F")  # clamped to 5
    assert bookoo.cmd_auto_off_minutes(60) == bytes.fromhex("03 0A 03 00 1E 14")  # clamped to 30
    assert bookoo.cmd_flow_smoothing(False) == bytes.fromhex("03 0A 08 00 00 01")
    assert bookoo.cmd_flow_smoothing(True) == bytes.fromhex("03 0A 08 01 00 00")
    assert bookoo.cmd_shutdown() == bytes.fromhex("03 0A 15 00 00 1C")
    assert bookoo.cmd_shutdown_legacy() == bytes.fromhex("03 0A 11 00 00 18")
    assert bookoo.cmd_reset_standby_countdown() == bytes.fromhex("03 0A 25 00 00 2C")

    # 20-byte 0xFF11 packet with bytes 14..17 populated (standby=15 min -> 150, buzzer=2, smoothing=1)
    frame = bytearray(make_bookoo_frame(grams_centi=1850, battery=74))
    frame[14] = (150 >> 8) & 0xFF
    frame[15] = 150 & 0xFF
    frame[16] = 2
    frame[17] = 1
    frame[19] = bookoo.xor_checksum(bytes(frame), 19)

    m = bookoo.parse_measurement(bytes(frame))
    assert m is not None
    assert m.grams == pytest.approx(18.50)
    assert m.battery_percent == 74
    assert m.standby_minutes == 15
    assert m.buzzer_level == 2
    assert m.flow_smoothing is True

    session = BridgeSession()
    session.update_bookoo_measurement(m)
    assert session.standby_minutes == 15
    assert session.buzzer_level == 2
    assert session.flow_smoothing is True

    session.mark_bookoo_disconnected()
    assert session.standby_minutes is None
    assert session.buzzer_level is None
    assert session.flow_smoothing is None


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
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs Linux-only AF_UNIX SOCK_SEQPACKET")
async def test_acquire_notify_direct_socket_delivers_frames_and_cleans_up_on_hup() -> None:
    import os
    from pathlib import Path
    from dbus_fast import Variant
    from bookoo_lm_pi.bluez_gatt import NotifyGattCharacteristic

    events: list[str] = []
    ch = NotifyGattCharacteristic(
        path="/com/bookoolm/bridge/service1/char0",
        service_path="/com/bookoolm/bridge/service1",
        uuid=acaia.CHAR_NOTIFY_UUID,
        flags=["notify", "read", "write"],
        start_notify_cb=lambda: events.append("start"),
        stop_notify_cb=lambda: events.append("stop"),
    )
    assert ch.notify_transport == "idle"
    assert ch.get_properties()["org.bluez.GattCharacteristic1"]["NotifyAcquired"].value is False

    peer_fd, mtu = ch.acquire_notify({"mtu": Variant("q", 247)})
    assert mtu == 247
    assert ch.notify_transport == "direct-fd"
    assert ch.NotifyAcquired is True
    assert events == ["start"]

    # Duplicate the returned fd the way D-Bus SCM_RIGHTS hands a separate fd to bluetoothd
    bluez_fd = os.dup(peer_fd)
    try:
        frame = acaia.build_ack(0x00)
        assert ch.send_notification(frame, priority=True) is True
        received = os.read(bluez_fd, 64)
        assert received == frame

        # Closing all peer references (after delayed peer_sock close) triggers stop_notify_cb via EPOLLHUP
        for sock in list(ch._pending_peer_socks):
            ch._close_peer_sock(sock)
        os.close(bluez_fd)
        bluez_fd = -1
        await asyncio.sleep(0.05)
        assert events == ["start", "stop"]
        assert ch.notify_transport == "idle"
        assert ch.NotifyAcquired is False
    finally:
        if bluez_fd >= 0:
            os.close(bluez_fd)
        ch.close_notify_channel()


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


def test_build_hci_set_adv_data_cmd_sets_zero_dbm_tx_power() -> None:
    from bookoo_lm_pi.bluez_gatt import build_hci_set_adv_data_cmd, build_lmz_adv_payloads

    adv, _ = build_lmz_adv_payloads("LMZ-B00K00")
    cmd = build_hci_set_adv_data_cmd("0", adv)
    assert cmd is not None
    assert cmd[:6] == ["hcitool", "-i", "hci0", "cmd", "0x08", "0x0008"]
    # 1 length byte + 31 zero-padded payload bytes = 32 HCI parameter octets
    assert len(cmd) == 6 + 32
    raw = bytes(int(tok, 16) for tok in cmd[6:])
    data_len = raw[0]
    assert data_len == 24
    assert raw[1 : 1 + data_len] == bytes.fromhex(
        "020106" "020a00" "0b094c4d5a2d4230304b3030" "05ff42423031"
    )
    assert raw[1 + data_len :] == bytes(31 - data_len)

    # Signed negative TX power encodes as two's complement int8 (e.g., -4 dBm -> 0xFC)
    neg_cmd = build_hci_set_adv_data_cmd("1", adv, tx_power_dbm=-4)
    assert neg_cmd is not None
    assert neg_cmd[2] == "hci1"
    assert neg_cmd[10:13] == ["0x02", "0x0a", "0xfc"]

    # Over-length payloads exceeding the 31-byte BLE ADV_IND limit return None safely
    assert build_hci_set_adv_data_cmd("0", bytes(29)) is None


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


def test_shot_tracker_captures_drip_tail_early_lift_flushes_and_persistence(tmp_path) -> None:
    from datetime import datetime, timezone
    from bookoo_lm_pi.shot_tracker import ShotTracker

    now = [100.0]
    wall_n = [0]

    def wall() -> datetime:
        wall_n[0] += 1
        return datetime(2026, 12, 10, 7, 48, wall_n[0], tzinfo=timezone.utc)

    shots_file = tmp_path / "shots.json"
    tracker = ShotTracker(shots_file=shots_file, clock=lambda: now[0], wall_clock=wall)
    session = BridgeSession(clock=lambda: now[0], shot_tracker=tracker)
    session.on_mini_subscribed()
    session.on_mini_write(acaia.encode_frame(acaia.MSG_IDENTIFY, b"---------------"))
    session.set_first_drop_threshold(0.1)

    # Cup sits on scale before brew
    session.update_bookoo_measurement(bookoo.BookooMeasurement(250.0, 0, 80, 0.0))

    # 1) Real balanced shot (valve open -> tare -> 1st drop at 4s -> valve cut at 33.8g @ 27.4s -> drip to 35.3g)
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    now[0] = 100.3
    session.on_mini_write(acaia.encode_frame(acaia.MSG_TARE, b"\x00"))
    # Pre-tare cup weight ignored
    now[0] = 100.5
    session.update_bookoo_measurement(bookoo.BookooMeasurement(250.0, 0, 80, 0.0))
    now[0] = 100.8
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))

    # 1st drop at t=4.0s
    now[0] = 104.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.3, 0, 80, 0.4))
    # Steady ramp up to 33.8g at t=27.4s (steady ~1.5-2.1 g/s flow)
    for step in range(1, 24):
        now[0] = 104.0 + step
        g = round(0.3 + step * 1.45, 2)
        f = 1.5 if step < 18 else 2.0
        session.update_bookoo_measurement(bookoo.BookooMeasurement(g, step * 1000, 80, f))
    now[0] = 127.4
    session.update_bookoo_measurement(bookoo.BookooMeasurement(33.8, 23400, 80, 2.15))

    # Valve closes (plus duplicate TIMER_STOP 0.8s later ignored)
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    now[0] = 128.2
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    # Drip tail settles at 35.3g, then cup lifted at +2.0s before 4s window ends!
    now[0] = 128.8
    session.update_bookoo_measurement(bookoo.BookooMeasurement(35.3, 23400, 80, 0.2))
    now[0] = 129.4
    session.update_bookoo_measurement(bookoo.BookooMeasurement(-95.0, 23400, 80, 0.0))

    shot = tracker.last_shot
    assert shot is not None
    assert shot.final_weight_g == pytest.approx(35.3)
    assert shot.valve_cut_g == pytest.approx(33.8)
    assert shot.drip_tail_g == pytest.approx(1.5)
    assert shot.first_drop_s == pytest.approx(4.0)
    assert shot.valve_time_s == pytest.approx(27.4)
    assert shot.extraction_time_s == pytest.approx(23.4)
    assert shot.dial_in_tag == "balanced"
    assert shot.channeling_detected is False
    assert len(shot.curve) >= 10

    # 2) Empty flush (< 5 g) is ignored and does NOT overwrite last_shot
    now[0] = 200.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    now[0] = 202.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    assert len(tracker.get_history()) == 1
    assert tracker.last_shot.shot_id == shot.shot_id

    # 3) Reload from shots.json restores history cleanly
    reloaded = ShotTracker(shots_file=shots_file)
    assert reloaded.last_shot is not None
    assert reloaded.last_shot.final_weight_g == pytest.approx(35.3)
    assert reloaded.last_shot.dial_in_tag == "balanced"


def test_shot_dial_in_and_channeling_classifications() -> None:
    from bookoo_lm_pi.shot_tracker import classify_shot, detect_channeling

    # Steady flow -> no channeling
    steady = [(4.0 + i * 0.5, 1.5) for i in range(40)]
    assert detect_channeling(steady, 4.0, 26.0) is False
    assert classify_shot(36.0, 4.0, 24.0, 1.5, 1.8, False).tag == "balanced"

    # Sudden mid-shot flow surge -> channeling detected
    spiky = [(4.0 + i * 0.5, 1.3 if i < 16 else 3.4) for i in range(36)]
    assert detect_channeling(spiky, 4.0, 24.0) is True
    diag_ch = classify_shot(38.0, 4.0, 20.0, 1.9, 3.4, True)
    assert diag_ch.tag == "channeling"
    assert diag_ch.channeling_detected is True

    # Fast gusher -> fast
    assert classify_shot(40.0, 2.0, 14.0, 2.85, 3.2, False).tag == "fast"
    # Slow extraction -> slow
    assert classify_shot(36.0, 7.0, 39.0, 0.92, 1.2, False).tag == "slow"
    # Choked extraction -> choked
    assert classify_shot(22.0, 14.0, 48.0, 0.46, 0.7, False).tag == "choked"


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


def _record_real_bbw_shot(
    session: BridgeSession,
    now: list[float],
    *,
    start_t: float,
    target_g: float = 36.0,
    cut_g: float = 33.8,
    final_g: float = 35.3,
) -> None:
    now[0] = start_t
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    now[0] = start_t + 0.3
    session.on_mini_write(acaia.encode_frame(acaia.MSG_TARE, b"\x00"))
    now[0] = start_t + 0.8
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))
    for step in range(1, 24):
        now[0] = start_t + 3.0 + step
        g = round((cut_g / 23.0) * step, 2)
        session.update_bookoo_measurement(bookoo.BookooMeasurement(g, step * 1000, 80, 1.9))
    now[0] = start_t + 27.0
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    now[0] = start_t + 28.5
    session.update_bookoo_measurement(bookoo.BookooMeasurement(final_g, 24000, 80, 0.1))
    now[0] = start_t + 31.5
    session.update_bookoo_measurement(bookoo.BookooMeasurement(final_g, 24000, 80, 0.0))


@pytest.mark.asyncio
async def test_experimental_bbt_gate_target_dose_parsing_and_reference_curve(tmp_path) -> None:
    from datetime import datetime, timezone
    from bookoo_lm_pi.shot_tracker import ShotTracker
    from bookoo_lm_pi.web_server import PORTAL_HTML, PortalCallbacks, WebPortalServer

    now = [100.0]
    n_wall = [0]

    def wall() -> datetime:
        n_wall[0] += 1
        return datetime(2026, 12, 10, 8, n_wall[0], 0, tzinfo=timezone.utc)

    tracker = ShotTracker(shots_file=tmp_path / "shots.json", clock=lambda: now[0], wall_clock=wall)
    session = BridgeSession(clock=lambda: now[0], shot_tracker=tracker)
    session.on_mini_subscribed()
    session.on_mini_write(acaia.encode_frame(acaia.MSG_IDENTIFY, b"---------------"))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EVENT, b"\x09\x00\x01\x01\x02\x02\x05\x03\x04"))

    # 1) LM_DISPLAY_CONFIG [5, 1, 104] -> 0x0168 = 36.0 g; LM_MODE_CONFIG [2,0,0] clears it
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, bytes([5, 1, 104])))
    assert session.target_dose_g == pytest.approx(36.0)
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, bytes([2, 0, 0])))
    assert session.target_dose_g is None
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, bytes([5, 1, 104])))
    assert session.target_dose_g == pytest.approx(36.0)

    # 2) Gate blocks enabling BBT before 3 real BBW shots
    with pytest.raises(ValueError, match="0/3 real BBW shots"):
        session.set_brew_by_time_enabled(True)
    assert session.brew_by_time_enabled is False

    # Collect 2 real BBW shots -> still blocked (2/3)
    _record_real_bbw_shot(session, now, start_t=100.0)
    _record_real_bbw_shot(session, now, start_t=200.0)
    assert tracker.last_shot is not None
    assert tracker.last_shot.target_dose_g == pytest.approx(36.0)
    assert tracker.last_shot.yield_error_g == pytest.approx(-0.7)
    assert tracker.last_shot.brew_mode == "bbw"
    with pytest.raises(ValueError, match="2/3 real BBW shots"):
        session.set_brew_by_time_enabled(True)

    # 3rd real BBW shot unlocks BBT!
    _record_real_bbw_shot(session, now, start_t=300.0)
    ref = session.bbt_reference_profile()
    assert ref.ready is True
    assert ref.reference_shots == 3

    # Flow-slope-aware cutoff adapts cleanly between short (16s) and long (40s) target times
    from bookoo_lm_pi.shot_tracker import BbtCurveSynthesizer

    synth_fast = BbtCurveSynthesizer(clock=lambda: now[0])
    synth_fast.start(36.0, 16.0, False, True, ref)
    synth_slow = BbtCurveSynthesizer(clock=lambda: now[0])
    synth_slow.start(36.0, 40.0, False, True, ref)
    assert synth_fast.expected_cut_g < synth_slow.expected_cut_g
    assert synth_fast.cut_flow_gps > synth_slow.cut_flow_gps
    assert (36.0 - synth_slow.expected_cut_g) == pytest.approx(
        ref.median_lead_time_s * synth_slow.cut_flow_gps, abs=0.15
    )

    assert session.set_brew_by_time_enabled(True) is True
    assert session.set_brew_by_time_sec(25.0) == pytest.approx(25.0)

    # 3) Run an Experimental BBT shot (25.0s target, 36.0g active Dose):
    #    Mini receives synthetic reference-shaped curve; BOOKOO real weight stays separate!
    now[0] = 400.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    assert session.brew_by_time_active is True
    now[0] = 400.5
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))

    # Midway through shot (t=12.5s): real BOOKOO says 12.0g, synthetic streams rising curve
    now[0] = 412.5
    session.update_bookoo_measurement(bookoo.BookooMeasurement(12.0, 12500, 80, 1.1))
    mid_frames = session.next_stream_frames()
    assert len(mid_frames) == 1
    mid_g = int.from_bytes(mid_frames[0][5:9], "little") / 100.0
    assert 5.0 < mid_g < 34.0

    # At t=25.0s: synthetic hits learned expected cutoff (~33.8g); Mini sends TIMER_STOP
    now[0] = 425.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(29.0, 25000, 80, 1.2))
    cut_frames = session.next_stream_frames()
    cut_g = int.from_bytes(cut_frames[0][5:9], "little") / 100.0
    assert 31.0 <= cut_g <= 35.5
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))

    # 1.6s after TIMER_STOP: synthetic drip-tail lands on exact target_dose_g (36.0g, 0.0g error!)
    now[0] = 426.6
    settle_frames = session.next_stream_frames()
    settle_g = int.from_bytes(settle_frames[0][5:9], "little") / 100.0
    assert settle_g == pytest.approx(36.0, abs=0.05)

    # After 4s real settle, ShotTracker records the REAL BOOKOO yield tagged brew_mode="bbt"
    # and does NOT add it to the BBW reference pool (still 3 real BBW shots!)
    now[0] = 429.5
    session.update_bookoo_measurement(bookoo.BookooMeasurement(30.4, 25000, 80, 0.0))
    assert tracker.last_shot is not None
    assert tracker.last_shot.brew_mode == "bbt"
    assert tracker.last_shot.final_weight_g == pytest.approx(30.4)
    assert session.bbt_reference_profile().reference_shots == 3

    # 4) Web Portal disclaimer + HTTP 400 gate test
    assert "EXPERIMENTAL" in PORTAL_HTML
    assert "bbtEnableCheck" in PORTAL_HTML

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

    async def _reject_bbt(_enabled: bool) -> bool:
        raise ValueError("Gathering BBW data (1/3 real BBW shots)")

    server = WebPortalServer(
        callbacks=PortalCallbacks(
            get_status=lambda: {"bookoo": {}, "mini": {}},
            scan_bookoo=_ret_list,
            bind_bookoo=_noop,
            forget_bookoo=_noop,
            tare_bookoo=_ret_bool,
            set_advertise_name=_ret_str,
            set_keepalive_when_off=_ret_bool,
            start_pairing=_ret_int,
            stop_pairing=_noop,
            clear_logs=lambda: None,
            set_brew_by_time_enabled=_reject_bbt,
        ),
        port=0,
    )
    status, _, body = await server._dispatch("POST", "/api/config", b'{"brew_by_time_enabled": true}')
    assert status == "400 Bad Request"
    assert b"1/3 real BBW shots" in body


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


def test_shot_tracker_10hz_physical_flow_regression_and_legacy_fallback(tmp_path) -> None:
    from bookoo_lm_pi.shot_tracker import ShotTracker, _derive_flow_series, render_shot_svg

    now = [0.0]
    tracker = ShotTracker(shots_file=tmp_path / "shots.json", clock=lambda: now[0])
    tracker.on_valve_open(first_drop_threshold_g=0.3)

    # 3.0s pre-infusion at 0.0g (10 Hz)
    for step in range(30):
        now[0] = step * 0.1
        tracker.on_sample(0.0, 0.0)

    # 18.0s steady 1.8 g/s extraction with 0.1 g scale quantization & noisy raw BOOKOO flow
    for step in range(30, 211):
        now[0] = step * 0.1
        t_ext = now[0] - 3.0
        quantized_g = round(t_ext * 1.8, 1)
        noisy_raw_flow = 0.08 if (step % 2 == 0) else 3.6
        tracker.on_sample(quantized_g, noisy_raw_flow)

    tracker.on_valve_close()
    # 4.2s settling drip tail (+1.0 g tapering off)
    base_g = round(18.0 * 1.8, 1)
    for step in range(1, 43):
        now[0] = 21.0 + step * 0.1
        drip = round(1.0 * (1.0 - (0.5 ** (step * 0.1 / 0.5))), 1)
        rec = tracker.on_sample(base_g + drip, 0.1)
        if rec is not None:
            break

    shot = tracker.last_shot
    assert shot is not None
    assert shot.flow_source == "10hz_reg"
    assert shot.channeling_detected is False
    assert shot.peak_flow_gps < 2.2  # 3.6 g/s raw BOOKOO spikes must not pollute physical peak

    # Mid-shot 10 Hz regression flow stays tightly centered on true 1.8 g/s despite 0.1 g quantization
    mid_flows = [pt[2] for pt in shot.curve if 5.0 <= pt[0] <= 19.0]
    assert len(mid_flows) >= 20
    assert all(1.65 <= f <= 1.95 for f in mid_flows), f"unexpected mid-shot flows: {mid_flows}"

    # Direct pass-through when flow_source == "10hz_reg" (no extra smoothing)
    times = [pt[0] for pt in shot.curve]
    raw_w = [pt[1] for pt in shot.curve]
    raw_f = [pt[2] for pt in shot.curve]
    assert _derive_flow_series(times, raw_w, raw_f, shot.first_drop_s, shot.valve_time_s, "10hz_reg") == raw_f

    # Legacy fallback (flow_source=None) still recovers ~1.8 g/s via ±1.0s OLS without extra smoothing
    legacy_f = _derive_flow_series(times, raw_w, [0.0] * len(times), shot.first_drop_s, shot.valve_time_s, None)
    legacy_mid = [f for t, f in zip(times, legacy_f) if 5.0 <= t <= 19.0]
    assert all(1.65 <= f <= 1.95 for f in legacy_mid)

    svg = render_shot_svg(shot.to_dict())
    assert "<svg" in svg and "1st" in svg and "Cut" in svg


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
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs Linux-only select.epoll")
async def test_run_probe_cmd_provides_epollable_stdin_and_strips_ansi() -> None:
    import sys
    from bookoo_lm_pi.diagnostics import _run_probe_cmd

    # Mirrors BlueZ btmgmt's bt_shell_attach(0): epoll_ctl(ADD, stdin) fails with
    # EPERM on /dev/null but succeeds on an open stdin pipe.
    probe_script = (
        "import select, sys; "
        "ep = select.epoll(); ep.register(0, select.EPOLLIN); ep.close(); "
        "sys.stdout.write('\\x1b[0;94mhci0: Primary controller\\x1b[0m\\n')"
    )
    out = await _run_probe_cmd([sys.executable, "-c", probe_script], timeout_sec=2.0)
    assert out == "hci0: Primary controller"

    timed_out = await _run_probe_cmd([sys.executable, "-c", "import time; time.sleep(5)"], timeout_sec=0.1)
    assert timed_out is None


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


def test_hci_monitor_parsing_and_diagnostics() -> None:
    import struct
    from bookoo_lm_pi.bookoo_client import BookooBleClient
    from bookoo_lm_pi.diagnostics import build_diagnostics_bundle
    from bookoo_lm_pi.hci_monitor import HciDisconnectMonitor, hci_reason_label

    now = [100.0]
    mon = HciDisconnectMonitor(
        adapter="hci0",
        bookoo_mac_getter=lambda: "AA:BB:CC:11:22:33",
        clock=lambda: now[0],
    )
    bookoo_mac_le = bytes.fromhex("33 22 11 CC BB AA")
    mini_mac_le = bytes.fromhex("66 55 44 33 22 11")

    # 1) LE Connection Complete (0x01) for BOOKOO
    conn_pkt = (
        bytes([0x04, 0x3E, 19, 0x01, 0x00])
        + struct.pack("<H", 0x0040)
        + bytes([0x00, 0x01])
        + bookoo_mac_le
        + struct.pack("<HHH", 24, 0, 400)
        + bytes([0x00])
    )
    assert mon.feed_packet(conn_pkt) is None

    # 2) LE Connection Update Complete (0x03)
    upd_pkt = bytes([0x04, 0x3E, 10, 0x03, 0x00]) + struct.pack("<HHHH", 0x0040, 12, 0, 200)
    assert mon.feed_packet(upd_pkt) is None

    # 3) HCI Disconnection Complete (0x05) with 0x08 (Supervision Timeout)
    now[0] = 133.4
    disc_pkt = bytes([0x04, 0x05, 4, 0x00]) + struct.pack("<H", 0x0040) + bytes([0x08])
    evt = mon.feed_packet(disc_pkt)
    assert evt is not None
    assert evt.mac == "AA:BB:CC:11:22:33"
    assert evt.peer_label == "BOOKOO"
    assert evt.role == "central"
    assert evt.reason_code == 0x08
    assert "Supervision Timeout" in evt.reason_name
    assert evt.duration_s == pytest.approx(33.4, abs=0.05)
    assert evt.interval_ms == pytest.approx(15.0, abs=0.01)
    assert evt.sup_timeout_ms == 2000

    recent = mon.recent_disconnect_for("aa:bb:cc:11:22:33", max_age_sec=5.0)
    assert recent is not None and recent.reason_code == 0x08
    now[0] = 140.0
    assert mon.recent_disconnect_for("AA:BB:CC:11:22:33", max_age_sec=5.0) is None

    # 4) LE Enhanced Connection Complete (0x0A) for Linea Mini + 0x13 disconnect
    enh_pkt = (
        bytes([0x04, 0x3E, 31, 0x0A, 0x00])
        + struct.pack("<H", 0x0041)
        + bytes([0x01, 0x00])
        + mini_mac_le
        + bytes(12)
        + struct.pack("<HHH", 36, 0, 500)
        + bytes([0x00])
    )
    assert mon.feed_packet(enh_pkt) is None
    now[0] = 145.0
    disc_mini = bytes([0x04, 0x05, 4, 0x00]) + struct.pack("<H", 0x0041) + bytes([0x13])
    evt2 = mon.feed_packet(disc_mini)
    assert evt2 is not None
    assert evt2.mac == "11:22:33:44:55:66"
    assert evt2.peer_label == "Linea Mini / BLE Central"
    assert evt2.reason_code == 0x13
    assert "Remote User Terminated" in hci_reason_label(0x13)

    # 5) Diagnostics bundle exposes hci_monitor_active and hci_disconnects
    bundle = build_diagnostics_bundle(
        status={"bookoo": {}, "mini": {}, "logs": []},
        uptime_s=145,
        adapter="hci0",
        notify_eagain_count=0,
        state_file_data={},
        recent_shots=[],
        bluetooth_probe={},
        hci_monitor_active=True,
        hci_disconnects=mon.recent_events(),
    )
    assert bundle["bluetooth"]["hci_monitor_active"] is True
    assert len(bundle["bluetooth"]["hci_disconnects"]) == 2
    assert bundle["bluetooth"]["hci_disconnects"][0]["reason_code"] == "0x08"
    assert bundle["bluetooth"]["hci_disconnects"][1]["reason_code"] == "0x13"

    # 6) BookooBleClient hot reconnect window check
    client = BookooBleClient(BridgeSession(), pinned_mac="AA:BB:CC:11:22:33", hci_monitor=mon)
    assert client._in_hot_reconnect_window(now=100.0) is False
    client._unexpected_drop_at = 100.0
    assert client._in_hot_reconnect_window(now=150.0) is True
    assert client._in_hot_reconnect_window(now=225.0) is False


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


def test_shot_tracker_separates_initial_surge_from_steady_peak_flow(tmp_path) -> None:
    from bookoo_lm_pi.shot_tracker import ShotRecord, ShotTracker, render_shots_csv

    now = [0.0]
    tracker = ShotTracker(shots_file=tmp_path / "shots.json", clock=lambda: now[0])
    tracker.on_valve_open(first_drop_threshold_g=0.3)

    # 3.0s pre-infusion at 0.0g (10 Hz)
    for step in range(30):
        now[0] = step * 0.1
        tracker.on_sample(0.0, 0.0)

    # 1.2s initial gush (~4.0 g/s -> +4.8g by t=4.2s)
    grams = 0.0
    for step in range(30, 42):
        now[0] = step * 0.1
        grams += 0.40
        tracker.on_sample(round(grams, 2), 4.0)

    # 3.0s post-gush fines settle (~0.5 g/s -> +1.5g by t=7.2s)
    for step in range(42, 72):
        now[0] = step * 0.1
        grams += 0.05
        tracker.on_sample(round(grams, 2), 0.5)

    # 16.0s steady extraction ramping smoothly from 1.2 to 2.1 g/s (t=7.2s..23.2s)
    for step in range(72, 232):
        now[0] = step * 0.1
        frac = (step - 72) / 160.0
        rate = 1.2 + 0.9 * frac
        grams += rate * 0.1
        tracker.on_sample(round(grams, 2), rate)

    tracker.on_valve_close()
    for step in range(1, 45):
        now[0] = 23.2 + step * 0.1
        rec = tracker.on_sample(round(grams + 1.0, 2), 0.0)
        if rec is not None:
            break

    shot = tracker.last_shot
    assert shot is not None
    assert shot.initial_surge_gps is not None
    assert shot.initial_surge_gps >= 3.2  # preserves real initial gush signal
    assert 1.8 <= shot.peak_flow_gps <= 2.4  # steady extraction peak excludes initial gush
    assert shot.channeling_detected is False

    # Persists & reloads cleanly, and exports initial_surge_gps column in CSV
    reloaded = ShotRecord.from_dict(shot.to_dict())
    assert reloaded is not None
    assert reloaded.initial_surge_gps == shot.initial_surge_gps
    csv_text = render_shots_csv([shot.to_dict()])
    assert "initial_surge_gps" in csv_text.splitlines()[0]

    # Legacy records without initial_surge_gps still load cleanly with None
    legacy_raw = shot.to_dict()
    legacy_raw.pop("initial_surge_gps", None)
    legacy = ShotRecord.from_dict(legacy_raw)
    assert legacy is not None
    assert legacy.initial_surge_gps is None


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


@pytest.mark.asyncio
async def test_portal_access_lock_challenge_response_hmac_and_replay_protection(tmp_path) -> None:
    import json
    import secrets
    import socket
    import stat
    from bookoo_lm_pi.portal_auth import (
        PortalAuthManager,
        build_hmac_header,
        compute_login_proof,
        compute_password_change_proof,
        compute_password_remove_proof,
        derive_pbkdf2,
        derive_session_key,
    )
    from bookoo_lm_pi.web_server import PortalCallbacks, WebPortalServer

    now_mono = [1000.0]
    now_wall = [1_798_185_000.0]
    auth = PortalAuthManager(
        state_dir=tmp_path,
        clock=lambda: now_mono[0],
        wall_clock=lambda: now_wall[0],
        iterations=10_000,
    )
    assert auth.is_enabled is False

    async def _noop(*_a, **_kw):
        return True

    cb = PortalCallbacks(
        get_status=lambda: {"bookoo": {"connected": True}, "mini": {}, "logs": ["secret-log-line"]},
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
    srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=0, auth=auth)

    # 1. Open LAN by default (no password set)
    st, _, raw = await srv._dispatch("GET", "/api/status", b"")
    assert st == "200 OK"
    assert json.loads(raw.decode())["auth"] == {"enabled": False}
    st, _, raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
    assert st == "200 OK"
    ch0 = json.loads(raw.decode())
    assert ch0["enabled"] is False
    assert ch0["iterations"] == 10_000

    # Plaintext password setup is rejected
    st, _, _ = await srv._dispatch(
        "POST", "/api/auth/password", json.dumps({"new_password": "espresso-secret"}).encode()
    )
    assert st == "400 Bad Request"

    # 2. Setting initial password via PBKDF2 verifier (no plaintext on wire)
    salt1 = secrets.token_hex(16)
    key1 = derive_pbkdf2("espresso-secret", bytes.fromhex(salt1), 10_000)
    cn_setup = secrets.token_hex(16)
    st, _, raw, hdrs = await srv._dispatch_full(
        "POST",
        "/api/auth/password",
        json.dumps(
            {
                "new_salt": salt1,
                "new_digest": key1.hex(),
                "new_iterations": 10_000,
                "client_nonce": cn_setup,
            }
        ).encode(),
    )
    assert st == "200 OK"
    setup_resp = json.loads(raw.decode())
    sid1 = setup_resp["sid"]
    sess_key1 = derive_session_key(key1, sid1, "setup", cn_setup)
    assert auth.is_enabled is True
    assert any("Set-Cookie: bookoo_session=" in h and "HttpOnly" in h and "SameSite=Strict" in h for h in hdrs)
    saved_text = auth.auth_file.read_text(encoding="utf-8")
    assert "espresso-secret" not in saved_text
    assert '"scheme": "pbkdf2_sha256"' in saved_text
    assert stat.S_IMODE(auth.auth_file.stat().st_mode) == 0o600

    # Reload from disk verifies persistence without plaintext
    auth_reloaded = PortalAuthManager(
        state_dir=tmp_path,
        clock=lambda: now_mono[0],
        wall_clock=lambda: now_wall[0],
        iterations=10_000,
    )
    assert auth_reloaded.is_enabled is True
    assert auth_reloaded.verify_password("espresso-secret") is True
    assert auth_reloaded.verify_password("wrong") is False

    # 3. Unauthenticated requests blocked; cookie alone ONLY unlocks GET / shell, NEVER /api/*
    st, ct, html_raw = await srv._dispatch("GET", "/", b"")
    assert st == "200 OK" and ct.startswith("text/html")
    assert b"Unlock Portal" in html_raw
    assert b"BK_AUTH" in html_raw
    assert b"secret-log-line" not in html_raw
    assert b"Software Update (OTA)" not in html_raw

    cookie_val = next(h for h in hdrs if h.startswith("Set-Cookie:")).split(":", 1)[1].split(";", 1)[0].strip()
    st, _, shell_raw = await srv._dispatch("GET", "/", b"", headers={"cookie": cookie_val})
    assert st == "200 OK" and b"Software Update (OTA)" in shell_raw
    # Stolen cookie alone cannot access /api/status!
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"cookie": cookie_val})
    assert st == "401 Unauthorized"
    # Plaintext Bearer token is rejected!
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": "Bearer espresso-secret"})
    assert st == "401 Unauthorized"
    # Plaintext login body is rejected!
    st, _, _ = await srv._dispatch(
        "POST", "/api/auth/login", json.dumps({"password": "espresso-secret"}).encode()
    )
    assert st == "400 Bad Request"

    # 4. Session-signed Bookoo-HMAC unlocks /api/*, blocks replay, body tampering, and stale timestamps
    signed_hdr = build_hmac_header(
        sess_key1, "GET", "/api/status", int(now_wall[0]), secrets.token_hex(16), b"", sid=sid1
    )
    st, _, raw = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": signed_hdr})
    assert st == "200 OK"
    assert json.loads(raw.decode())["auth"] == {"enabled": True}
    # Replaying the exact same signed header is rejected!
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": signed_hdr})
    assert st == "401 Unauthorized"

    # Tampered POST body fails signature check
    post_body = b'{"ble_debug":true}'
    post_hdr = build_hmac_header(
        sess_key1, "POST", "/api/bookoo/tare", int(now_wall[0]), secrets.token_hex(16), post_body, sid=sid1
    )
    st, _, _ = await srv._dispatch("POST", "/api/bookoo/tare", b'{"ble_debug":false}', headers={"authorization": post_hdr})
    assert st == "401 Unauthorized"
    # Original untampered body still succeeds (nonce wasn't burned by failed verification)
    st, _, _ = await srv._dispatch("POST", "/api/bookoo/tare", post_body, headers={"authorization": post_hdr})
    assert st == "200 OK"

    # Stale timestamp (>60s skew) rejected
    stale_hdr = build_hmac_header(
        sess_key1, "GET", "/api/status", int(now_wall[0]) - 120, secrets.token_hex(16), b"", sid=sid1
    )
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": stale_hdr})
    assert st == "401 Unauthorized"

    # 5. Master-key Bookoo-HMAC (HA integration) works on REST & live SSE, rejects replay
    master_hdr = build_hmac_header(key1, "GET", "/api/status", int(now_wall[0]), secrets.token_hex(16))
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": master_hdr})
    assert st == "200 OK"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
    live_srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=free_port, auth=auth)
    await live_srv.start()
    try:
        # Unauthenticated SSE rejected
        r, w = await asyncio.open_connection("127.0.0.1", free_port)
        w.write(b"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        await w.drain()
        first_line = await asyncio.wait_for(r.readline(), timeout=3.0)
        assert b"401 Unauthorized" in first_line
        w.close()
        await w.wait_closed()

        # Signed master-key SSE accepted
        sse_hdr = build_hmac_header(key1, "GET", "/api/events", int(now_wall[0]), secrets.token_hex(16))
        r, w = await asyncio.open_connection("127.0.0.1", free_port)
        w.write(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: {sse_hdr}\r\n\r\n".encode())
        await w.drain()
        first_line = await asyncio.wait_for(r.readline(), timeout=3.0)
        assert b"200 OK" in first_line
        w.close()
        await w.wait_closed()

        # Replaying the exact same SSE Authorization header rejected
        r, w = await asyncio.open_connection("127.0.0.1", free_port)
        w.write(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: {sse_hdr}\r\n\r\n".encode())
        await w.drain()
        first_line = await asyncio.wait_for(r.readline(), timeout=3.0)
        assert b"401 Unauthorized" in first_line
        w.close()
        await w.wait_closed()
    finally:
        await live_srv.stop()

    # 6. Challenge-response login + single-use challenge + brute-force lockout
    for _ in range(5):
        _, _, ch_raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
        ch = json.loads(ch_raw.decode())["challenge"]
        st, _, _ = await srv._dispatch(
            "POST",
            "/api/auth/login",
            json.dumps({"challenge": ch, "client_nonce": secrets.token_hex(16), "proof": "0" * 64}).encode(),
            client_ip="10.0.0.9",
        )
        assert st == "401 Unauthorized"

    _, _, ch_raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
    ch_locked = json.loads(ch_raw.decode())["challenge"]
    cn_locked = secrets.token_hex(16)
    st, _, _ = await srv._dispatch(
        "POST",
        "/api/auth/login",
        json.dumps(
            {
                "challenge": ch_locked,
                "client_nonce": cn_locked,
                "proof": compute_login_proof(key1, ch_locked, cn_locked),
            }
        ).encode(),
        client_ip="10.0.0.9",
    )
    assert st == "429 Too Many Requests"

    now_mono[0] += 61.0
    _, _, ch_raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
    ch_ok = json.loads(ch_raw.decode())["challenge"]
    cn_ok = secrets.token_hex(16)
    login_body = json.dumps(
        {
            "challenge": ch_ok,
            "client_nonce": cn_ok,
            "proof": compute_login_proof(key1, ch_ok, cn_ok),
        }
    ).encode()
    st, _, raw, login_hdrs = await srv._dispatch_full(
        "POST", "/api/auth/login", login_body, client_ip="10.0.0.9"
    )
    assert st == "200 OK"
    assert any("Set-Cookie: bookoo_session=" in h for h in login_hdrs)
    login_sid = json.loads(raw.decode())["sid"]
    login_sess_key = derive_session_key(key1, login_sid, ch_ok, cn_ok)
    # Replaying the exact same login payload fails (single-use challenge consumed)
    st, _, _ = await srv._dispatch("POST", "/api/auth/login", login_body, client_ip="10.0.0.9")
    assert st == "401 Unauthorized"

    # 7. Rotating password requires bound challenge-response proof and invalidates old sessions
    salt2 = secrets.token_hex(16)
    key2 = derive_pbkdf2("new-pass-2", bytes.fromhex(salt2), 10_000)
    _, _, ch_raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
    ch_rot = json.loads(ch_raw.decode())["challenge"]
    cn_rot = secrets.token_hex(16)
    # Tampering new_digest with proof computed for a different digest fails with 403
    bad_rot_body = json.dumps(
        {
            "challenge": ch_rot,
            "client_nonce": cn_rot,
            "current_proof": compute_password_change_proof(key1, ch_rot, cn_rot, salt2, "f" * 64),
            "new_salt": salt2,
            "new_digest": key2.hex(),
            "new_iterations": 10_000,
        }
    ).encode()
    rot_hdr = build_hmac_header(
        login_sess_key, "POST", "/api/auth/password", int(now_wall[0]), secrets.token_hex(16), bad_rot_body, sid=login_sid
    )
    st, _, _ = await srv._dispatch("POST", "/api/auth/password", bad_rot_body, headers={"authorization": rot_hdr})
    assert st == "403 Forbidden"

    _, _, ch_raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
    ch_rot2 = json.loads(ch_raw.decode())["challenge"]
    cn_rot2 = secrets.token_hex(16)
    good_rot_body = json.dumps(
        {
            "challenge": ch_rot2,
            "client_nonce": cn_rot2,
            "current_proof": compute_password_change_proof(key1, ch_rot2, cn_rot2, salt2, key2.hex()),
            "new_salt": salt2,
            "new_digest": key2.hex(),
            "new_iterations": 10_000,
        }
    ).encode()
    rot_hdr2 = build_hmac_header(
        login_sess_key, "POST", "/api/auth/password", int(now_wall[0]), secrets.token_hex(16), good_rot_body, sid=login_sid
    )
    st, _, raw, _ = await srv._dispatch_full(
        "POST", "/api/auth/password", good_rot_body, headers={"authorization": rot_hdr2}
    )
    assert st == "200 OK"
    sid2 = json.loads(raw.decode())["sid"]
    sess_key2 = derive_session_key(key2, sid2, ch_rot2, cn_rot2)

    # Old session key & old master key are now invalidated
    old_hdr = build_hmac_header(
        login_sess_key, "GET", "/api/status", int(now_wall[0]), secrets.token_hex(16), b"", sid=login_sid
    )
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": old_hdr})
    assert st == "401 Unauthorized"
    # New session key works
    new_hdr = build_hmac_header(
        sess_key2, "GET", "/api/status", int(now_wall[0]), secrets.token_hex(16), b"", sid=sid2
    )
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": new_hdr})
    assert st == "200 OK"

    # 8. Removing password requires valid current_proof, wipes auth.json, re-opens LAN
    _, _, ch_raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
    ch_rm = json.loads(ch_raw.decode())["challenge"]
    cn_rm = secrets.token_hex(16)
    rm_body = json.dumps(
        {
            "remove": True,
            "challenge": ch_rm,
            "client_nonce": cn_rm,
            "current_proof": compute_password_remove_proof(key2, ch_rm, cn_rm),
        }
    ).encode()
    rm_hdr = build_hmac_header(
        sess_key2, "POST", "/api/auth/password", int(now_wall[0]), secrets.token_hex(16), rm_body, sid=sid2
    )
    st, _, _ = await srv._dispatch("POST", "/api/auth/password", rm_body, headers={"authorization": rm_hdr})
    assert st == "200 OK"
    assert auth.is_enabled is False
    assert not auth.auth_file.exists()
    st, _, _ = await srv._dispatch("GET", "/api/status", b"")
    assert st == "200 OK"


def test_hacs_hmac_client_interoperates_with_portal_auth(tmp_path) -> None:
    import importlib.util
    import secrets
    import sys
    import types
    from pathlib import Path
    from bookoo_lm_pi.portal_auth import PortalAuthManager, derive_pbkdf2

    # Load custom_components/bookoo_lm_pi/auth.py directly without needing homeassistant installed
    auth_path = Path(__file__).resolve().parents[1] / "custom_components" / "bookoo_lm_pi" / "auth.py"
    pkg_name = "_test_bookoo_cc"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(auth_path.parent)]
    const_mod = types.ModuleType(f"{pkg_name}.const")
    const_mod.AUTH_CHALLENGE_PATH = "/api/auth/challenge"
    const_mod.HTTP_TIMEOUT_SECONDS = 10
    aiohttp_stub = types.ModuleType("aiohttp")
    aiohttp_stub.ClientSession = object
    aiohttp_stub.ClientTimeout = object
    sys.modules[pkg_name] = pkg
    sys.modules[f"{pkg_name}.const"] = const_mod
    orig_aiohttp = sys.modules.get("aiohttp")
    if orig_aiohttp is None:
        sys.modules["aiohttp"] = aiohttp_stub
    try:
        spec = importlib.util.spec_from_file_location(f"{pkg_name}.auth", auth_path)
        assert spec and spec.loader
        cc_auth = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cc_auth)
    finally:
        sys.modules.pop(pkg_name, None)
        sys.modules.pop(f"{pkg_name}.const", None)
        if orig_aiohttp is None:
            sys.modules.pop("aiohttp", None)

    now_wall = 1_798_185_500.0
    mgr = PortalAuthManager(state_dir=tmp_path, wall_clock=lambda: now_wall, iterations=10_000)
    salt_hex = secrets.token_hex(16)
    digest = derive_pbkdf2("latte-pass", bytes.fromhex(salt_hex), 10_000)
    mgr.set_verifier(salt_hex, digest.hex(), 10_000, secrets.token_hex(16))

    key = cc_auth.derive_master_key("latte-pass", salt_hex, 10_000)
    assert key == digest
    body = b'{"ble_debug":true}'
    hdr = cc_auth.build_bookoo_hmac_header(key, "POST", "/api/config", body, ts=int(now_wall))
    assert mgr.verify_hmac_request("POST", "/api/config", body, {"authorization": hdr}) is True
    # Replay rejected
    assert mgr.verify_hmac_request("POST", "/api/config", body, {"authorization": hdr}) is False


def test_pure_js_auth_crypto_matches_python_pbkdf2_and_hmac(tmp_path) -> None:
    import json
    import secrets
    import shutil
    import subprocess
    from bookoo_lm_pi.portal_auth import (
        PortalAuthManager,
        compute_login_proof,
        derive_pbkdf2,
        derive_session_key,
    )
    from bookoo_lm_pi.web_server import _JS_AUTH_CRYPTO

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed locally; verified in GitHub Actions CI")

    salt_hex = "0123456789abcdef0123456789abcdef"
    pw_short = "espresso-test-123!"
    pw_long = "L" * 80  # > 64 bytes exercises HMAC key pre-hashing branch
    challenge = "fedcba9876543210fedcba9876543210"
    client_nonce = "11223344556677889900aabbccddeeff"
    now_wall = 1_798_186_000
    body_str = '{"ble_debug":true}'

    script = f"""
const vm = require("vm");
globalThis.window = {{ isSecureContext: false }};
const store = new Map();
globalThis.localStorage = {{
  getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k)
}};
{_JS_AUTH_CRYPTO}
(async () => {{
  const kShort = await BK_AUTH.pbkdf2Hex({json.dumps(pw_short)}, {json.dumps(salt_hex)}, 10000);
  const kLong = await BK_AUTH.pbkdf2Hex({json.dumps(pw_long)}, {json.dumps(salt_hex)}, 1000);
  const proof = BK_AUTH.hmacHex(kShort, `login\\n{challenge}\\n{client_nonce}`);
  const sid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
  const sessKey = BK_AUTH.hmacHex(kShort, `session\\n${{sid}}\\n{challenge}\\n{client_nonce}`);
  const offset = {now_wall} - Math.floor(Date.now() / 1000);
  const hdr = BK_AUTH.buildHeader({{ sid, key: sessKey, offset }}, "POST", "/api/config?x=1", {json.dumps(body_str)});
  // Also exercise pure browser <script> semantics (no CommonJS module/exports, global window.sha256)
  const sandbox = {{
    TextEncoder, Uint8Array, Uint32Array, Int32Array, Math, Number, String, JSON, Date, Error,
    crypto: globalThis.crypto
  }};
  sandbox.window = sandbox;
  sandbox.window.isSecureContext = false;
  vm.runInNewContext({json.dumps(_JS_AUTH_CRYPTO)} + "\\nthis._BK_AUTH = BK_AUTH;", sandbox);
  const kBrowser = await sandbox._BK_AUTH.pbkdf2Hex({json.dumps(pw_short)}, {json.dumps(salt_hex)}, 10000);
  const browserProof = sandbox._BK_AUTH.hmacHex(kBrowser, `login\\n{challenge}\\n{client_nonce}`);
  console.log(JSON.stringify({{ kShort, kLong, proof, sessKey, hdr, kBrowser, browserProof }}));
}})();
"""
    res = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, f"node failed (rc={res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    out = json.loads(res.stdout.strip())

    py_short = derive_pbkdf2(pw_short, bytes.fromhex(salt_hex), 10_000)
    py_long = derive_pbkdf2(pw_long, bytes.fromhex(salt_hex), 1_000)
    assert out["kShort"] == py_short.hex()
    assert out["kLong"] == py_long.hex()
    assert out["kBrowser"] == py_short.hex()
    assert out["proof"] == compute_login_proof(py_short, challenge, client_nonce)
    assert out["browserProof"] == out["proof"]
    py_sess = derive_session_key(py_short, "a" * 32, challenge, client_nonce)
    assert out["sessKey"] == py_sess.hex()

    # Verify JS-built Bookoo-HMAC header passes server verification & replay check
    mgr = PortalAuthManager(state_dir=tmp_path, wall_clock=lambda: float(now_wall), iterations=10_000)
    mgr.set_verifier(salt_hex, py_short.hex(), 10_000, secrets.token_hex(16))
    mgr._sessions["a" * 32] = (mgr._clock() + 3600, py_sess)
    assert mgr.verify_hmac_request("POST", "/api/config?x=1", body_str.encode("utf-8"), {"authorization": out["hdr"]}) is True
    assert mgr.verify_hmac_request("POST", "/api/config?x=1", body_str.encode("utf-8"), {"authorization": out["hdr"]}) is False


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

    expected = {"portal.html", "portal.css", "portal.js", "unlock.html", "auth.js", "fast-sha256.min.js"}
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
        for js_name in ("fast-sha256.min.js", "auth.js", "portal.js"):
            proc = subprocess.run([node, "--check", str(ws._STATIC_DIR / js_name)], text=True, capture_output=True)
            assert proc.returncode == 0, f"{js_name} syntax error:\n{proc.stderr}"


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










