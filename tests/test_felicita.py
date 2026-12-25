"""Tests for the Felicita backend: frame decoding, scan matching, command mapping and the connect hook."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from bookoo_lm_pi import acaia_protocol as acaia
from bookoo_lm_pi import felicita_protocol as felicita
from bookoo_lm_pi.felicita_client import FelicitaBleClient
from bookoo_lm_pi.state_machine import BridgeSession


def felicita_frame(centigrams: int, battery_raw: int | None = None, unit: bytes = b"g ") -> bytes:
    sign = b"-" if centigrams < 0 else b"+"
    body = b"\x01\x02" + sign + f"{abs(centigrams):06d}".encode() + unit
    if battery_raw is None:
        return body + b"\r\n"
    return body + b"\x00\x00\x00\x00" + bytes([battery_raw]) + b"\r\n"  # 18 bytes, battery at [15]


# ---- protocol ---------------------------------------------------------------------------------


def test_parse_frame_weight_sign_unit_and_battery() -> None:
    r = felicita.parse_frame(felicita_frame(1500, battery_raw=160))
    assert r is not None and r.grams == 15.0 and r.unit == "g" and r.battery_percent == 100
    neg = felicita.parse_frame(felicita_frame(-150))
    assert neg is not None and neg.grams == -1.5 and neg.battery_percent is None
    # 11-byte frame (weight only, no unit or battery bytes)
    assert felicita.parse_frame(bytes([1, 2, ord("+")]) + b"001500" + b"\r\n").grams == 15.0


@pytest.mark.parametrize(
    "data",
    [b"", b"\x01\x02+00150", b"\x01\x02*001500", b"\x01\x02+0015a0", b"\x03\x0b+001500"],
)
def test_parse_frame_rejects_non_weight_frames(data: bytes) -> None:
    assert felicita.parse_frame(data) is None


def test_battery_scaling_is_clamped() -> None:
    assert felicita.battery_percent_from_raw(120) == 0
    assert felicita.battery_percent_from_raw(136) == 0
    assert felicita.battery_percent_from_raw(146) == 43
    assert felicita.battery_percent_from_raw(159) == 100  # both values seen right after charging
    assert felicita.battery_percent_from_raw(160) == 100
    assert felicita.battery_percent_from_raw(200) == 100


def test_flow_estimator_slope_and_jump_reset() -> None:
    est = felicita.FlowEstimator()
    flows = [est.feed(i * 0.1, 2.0 * i * 0.1) for i in range(10)]  # 2 g/s ramp at 10 Hz
    assert flows[0] == 0.0 and flows[1] == 0.0  # fewer than 3 samples
    assert flows[-1] == pytest.approx(2.0, abs=1e-6)
    assert est.feed(1.0, 40.0) == 0.0  # cup placed: window cleared
    steady = felicita.FlowEstimator()
    for i in range(10):
        last = steady.feed(i * 0.1, 18.3)
    assert last == 0.0


def _adv(name: str | None, address: str) -> tuple[SimpleNamespace, SimpleNamespace]:
    return SimpleNamespace(name=name, address=address), SimpleNamespace(local_name=name, service_uuids=[])


def test_advertisement_matching_excludes_virtual_scales() -> None:
    assert felicita.is_felicita_advertisement(*_adv("FELICITA", "E0:FF:F1:41:05:11"))
    assert felicita.is_felicita_advertisement(*_adv("Felicita Arc", "AA:BB:CC:DD:EE:FF"))
    assert not felicita.is_felicita_advertisement(*_adv("LUNAR-C", "AA:BB:CC:DD:EE:FF"))
    assert not felicita.is_felicita_advertisement(*_adv("BOOKOO_SC", "AA:BB:CC:DD:EE:FF"))
    assert felicita.is_felicita_advertisement(*_adv(None, "e0:ff:f1:41:05:11"), bound_mac="E0:FF:F1:41:05:11")
    assert not felicita.is_felicita_advertisement(*_adv("FELICITA", "11:22:33:44:55:66"), bound_mac="E0:FF:F1:41:05:11")


# ---- client -----------------------------------------------------------------------------------


class FakeBleakClient:
    is_connected = True

    def __init__(self) -> None:
        self.writes: list[tuple[str, bytes, bool]] = []

    async def write_gatt_char(self, uuid: str, payload: bytes, response: bool = False) -> None:
        self.writes.append((uuid, payload, response))


def make_client(tmp_path) -> tuple[FelicitaBleClient, BridgeSession]:
    session = BridgeSession()
    client = FelicitaBleClient(session=session, adapter="hci0", state_file=tmp_path / "state.json")
    client._client = FakeBleakClient()
    return client, session


def queued(client: FelicitaBleClient) -> list[tuple[str, bytes]]:
    items = []
    while not client._cmd_queue.empty():
        label, payload, _delay = client._cmd_queue.get_nowait()
        items.append((label, payload))
    return items


async def test_supported_commands_map_to_felicita_bytes(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    assert await client.send_tare(force=True)
    assert await client.send_tare_and_start()
    await client.send_timer(acaia.TimerAction.START, reset_before_start=True, now=100.0)
    await client.send_timer(acaia.TimerAction.STOP)
    await client.send_timer(acaia.TimerAction.RESET)
    assert queued(client) == [
        ("TARE", b"T"),
        ("TARE", b"T"),
        ("TIMER_START", b"R"),
        ("TIMER_RESET", b"C"),
        ("TIMER_START", b"R"),
        ("TIMER_STOP", b"S"),
        ("TIMER_RESET", b"C"),
    ]


async def test_bookoo_only_commands_are_dropped(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    assert not await client.send_shutdown()
    assert not await client.send_beep_level(3)
    assert not await client.send_flow_smoothing(False)
    assert not await client.send_auto_off_minutes(10)
    assert not await client.request_mode_config()
    assert not await client.send_switch_mode(1)
    assert not await client.ensure_compatible_mode()
    assert queued(client) == []


async def test_commands_are_skipped_while_scale_offline(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    client._client = None
    assert not await client.send_tare(force=True)
    assert queued(client) == []


async def test_writer_writes_ffe1_and_paces_timer_after_tare(tmp_path) -> None:
    client, _ = make_client(tmp_path)
    fake = client._client
    client._running = True
    task = asyncio.create_task(client._writer_loop())
    try:
        await client.send_tare_and_start()
        for _ in range(50):
            if len(fake.writes) == 2:
                break
            await asyncio.sleep(0.05)
    finally:
        client._running = False
        task.cancel()
    assert fake.writes == [(felicita.CHAR_UUID, b"T", False), (felicita.CHAR_UUID, b"R", False)]
    assert client._last_tare_written_at > 0.0


def test_measurement_feeds_session_and_keeps_battery_when_unknown(tmp_path) -> None:
    client, session = make_client(tmp_path)
    session.set_battery_percent(77)
    m = client._measurement_from_frame(felicita_frame(1830), now=1.0)
    assert m is not None and m.grams == 18.3 and m.battery_percent == 77 and m.flow_gps == 0.0
    client._handle_measurement(m)
    assert session.weight_grams == 18.3 and session.is_weight_fresh()
    m2 = client._measurement_from_frame(felicita_frame(1830, battery_raw=146), now=1.1)
    assert m2.battery_percent == 43
    assert client._measurement_from_frame(b"\x00\x01garbage", now=1.2) is None


# ---- hook points & overrides ------------------------------------------------------------------


async def test_felicita_connect_runs_bluez_precheck(monkeypatch) -> None:
    """BookooBleClient's stale-BlueZ recovery also guards the Felicita connect cycle."""
    from bookoo_lm_pi import bluez_recovery

    calls = []

    async def fake_clear(adapter, address):
        calls.append(("precheck", adapter, address))
        return False

    monkeypatch.setattr(bluez_recovery, "clear_stale_connection", fake_clear)
    client = FelicitaBleClient(BridgeSession(), adapter="hci0")

    async def once(device, *, direct=False):
        calls.append(("felicita", device))

    monkeypatch.setattr(client, "_connect_and_stream_once", once)
    await client._connect_and_stream("E0:FF:F1:41:05:11")
    assert calls == [("precheck", "hci0", "E0:FF:F1:41:05:11"), ("felicita", "E0:FF:F1:41:05:11")]
