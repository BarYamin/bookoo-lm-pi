"""Unit tests for BOOKOO/Acaia protocols, BlueZ GATT/Adv, AcquireNotify, and HCI monitor."""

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
