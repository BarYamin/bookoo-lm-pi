"""Tests for the generic multi-scale driver architecture (scale_base.py & scale_registry.py)."""

from __future__ import annotations

import asyncio
import inspect
import json
from types import SimpleNamespace
from typing import Optional

import pytest

from bookoo_lm_pi import acaia_protocol as acaia
from bookoo_lm_pi import bluez_recovery
from bookoo_lm_pi import bookoo_protocol as bookoo
from bookoo_lm_pi import main, scale_base, scale_registry, web_server
from bookoo_lm_pi.bookoo_client import BOOKOO_CAPABILITIES, BookooBleClient
from bookoo_lm_pi.scale_base import (
    BaseScaleClient,
    ScaleCapabilities,
    ScaleDriver,
    ScaleFlowEstimator,
    ScaleMeasurement,
    is_virtual_bridge_name,
)
from bookoo_lm_pi.state_machine import BridgeSession

BOOKOO_MAC = "E4:31:B9:1E:6A:58"
MOCK_MAC = "AA:BB:CC:11:22:33"


def _adv(name: Optional[str], address: str, uuids: tuple[str, ...] = (), rssi: int = -60):
    return (
        SimpleNamespace(address=address, name=name),
        SimpleNamespace(local_name=name, service_uuids=list(uuids), rssi=rssi),
    )


class _DummyScaleClient(BaseScaleClient):
    """Minimal 2nd scale driver verifying BaseScaleClient requires ~15 lines of protocol code."""

    SCALE_TYPE = "dummy_scale"
    DISPLAY_NAME = "DummyScale"
    SCALE_LABEL = "DummyScale"
    CAPABILITIES = ScaleCapabilities(tare=True, timer=True, power_off=False, buzzer=False, modes=False)

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.written: list[tuple[str, bytes]] = []

    def matches_advertisement(self, device, adv, bound_mac: Optional[str] = None) -> bool:
        if is_virtual_bridge_name(adv.local_name or device.name):
            return False
        if bound_mac:
            return (device.address or "").upper() == bound_mac.upper()
        return "DUMMYSCALE" in (adv.local_name or device.name or "").upper()

    def _encode_tare(self) -> Optional[bytes]:
        return b"T"

    def _encode_timer(self, action: acaia.TimerAction) -> Optional[bytes]:
        return {
            acaia.TimerAction.START: b"R",
            acaia.TimerAction.STOP: b"S",
            acaia.TimerAction.RESET: b"C",
        }.get(action)

    async def _write_command(self, client, label: str, payload: bytes) -> None:
        self.written.append((label, payload))


@pytest.fixture
def dummy_driver(monkeypatch):
    """Temporarily registers a second scale driver without polluting global registry across tests."""
    scale_registry._ensure_builtins_loaded()
    snapshot = dict(scale_registry._DRIVERS)
    driver = ScaleDriver(
        scale_type=_DummyScaleClient.SCALE_TYPE,
        display_name=_DummyScaleClient.DISPLAY_NAME,
        default_label=_DummyScaleClient.SCALE_LABEL,
        capabilities=_DummyScaleClient.CAPABILITIES,
        client_cls=_DummyScaleClient,
        matches_advertisement=lambda dev, adv, bm=None: (
            not is_virtual_bridge_name(adv.local_name or dev.name)
            and (
                (dev.address or "").upper() == bm.upper()
                if bm
                else "DUMMYSCALE" in (adv.local_name or dev.name or "").upper()
            )
        ),
    )
    scale_registry.register_driver(driver)
    try:
        yield driver
    finally:
        scale_registry._DRIVERS.clear()
        scale_registry._DRIVERS.update(snapshot)


def test_scale_measurement_alias_and_capabilities() -> None:
    assert bookoo.BookooMeasurement is ScaleMeasurement
    m = ScaleMeasurement(18.5, 12000, 88, 1.4)
    assert (m.grams, m.timer_ms, m.battery_percent, m.flow_gps) == (18.5, 12000, 88, 1.4)
    caps_dict = BOOKOO_CAPABILITIES.to_dict()
    assert caps_dict["tare"] is True
    assert caps_dict["power_off"] is True
    assert caps_dict["touch_guard"] is True
    assert caps_dict["firmware_check"] is True
    minimal = ScaleCapabilities().to_dict()
    assert minimal["tare"] is True and minimal["power_off"] is False and minimal["buzzer"] is False


def test_flow_estimator_computes_slope_and_resets_on_jumps() -> None:
    est = ScaleFlowEstimator(window_sec=0.8, min_samples=3, reset_jump_g=5.0)
    vals = [est.feed(i * 0.1, 2.5 * i * 0.1) for i in range(10)]
    assert vals[0] == 0.0 and vals[1] == 0.0
    assert vals[-1] == pytest.approx(2.5, abs=1e-6)
    # Cup placement / tare jump clears the regression window
    assert est.feed(1.0, 50.0) == 0.0
    # Flat steady reading reports 0.0 g/s
    for i in range(5):
        steady = est.feed(2.0 + i * 0.1, 36.0)
    assert steady == 0.0


def test_registry_resolution_and_legacy_state_compat(tmp_path, dummy_driver) -> None:
    state = tmp_path / "state.json"
    # Missing state file -> bookoo default
    assert scale_registry.resolve_scale_type("auto", state) == "bookoo"
    # Legacy state.json without scale_type -> bookoo
    state.write_text(json.dumps({"bookoo_mac": BOOKOO_MAC, "bookoo_name": "BOOKOO_SC"}), encoding="utf-8")
    assert scale_registry.resolve_scale_type("auto", state) == "bookoo"
    # Saved custom scale type -> resolves to custom driver
    state.write_text(
        json.dumps({"bookoo_mac": MOCK_MAC, "bookoo_name": "DummyScale", "scale_type": "dummy_scale"}),
        encoding="utf-8",
    )
    assert scale_registry.resolve_scale_type("auto", state) == "dummy_scale"
    # Fixed override wins over saved type
    assert scale_registry.resolve_scale_type("bookoo", state) == "bookoo"
    # Stale type without bound MAC -> ignored
    state.write_text(json.dumps({"scale_type": "dummy_scale"}), encoding="utf-8")
    assert scale_registry.resolve_scale_type("auto", state) == "bookoo"
    # Unknown scale_type in state -> falls back to bookoo
    state.write_text(json.dumps({"bookoo_mac": MOCK_MAC, "scale_type": "unknown"}), encoding="utf-8")
    assert scale_registry.resolve_scale_type("auto", state) == "bookoo"
    # Invalid CLI setting exits
    with pytest.raises(SystemExit):
        scale_registry.resolve_scale_type("not_a_driver", state)
    # Scan types in auto vs fixed mode
    assert set(scale_registry.resolve_scan_types("auto", "bookoo")) >= {"bookoo", "dummy_scale"}
    assert scale_registry.resolve_scan_types("dummy_scale", "dummy_scale") == ("dummy_scale",)


@pytest.mark.asyncio
async def test_mixed_scan_bind_switch_and_forget(monkeypatch, tmp_path, dummy_driver) -> None:
    found = {
        BOOKOO_MAC: _adv("BOOKOO_SC 123456", BOOKOO_MAC, rssi=-55),
        MOCK_MAC: _adv("DummyScale Pro", MOCK_MAC, rssi=-62),
        "AA:AA:AA:AA:AA:01": _adv("LMZ-BOOKOO", "AA:AA:AA:AA:AA:01", rssi=-40),
        "AA:AA:AA:AA:AA:02": _adv("RandomSpeaker", "AA:AA:AA:AA:AA:02", rssi=-45),
    }

    class _FakeScanner:
        @staticmethod
        async def discover(**_kwargs):
            return found

    monkeypatch.setattr(scale_base, "BleakScanner", _FakeScanner)
    from bookoo_lm_pi import bookoo_client

    monkeypatch.setattr(bookoo_client, "BleakScanner", _FakeScanner)

    state = tmp_path / "state.json"
    client = BookooBleClient(BridgeSession(), state_file=state, scan_types=("bookoo", "dummy_scale"))
    switches: list[str] = []
    client.on_scale_type_changed = switches.append

    results = await client.scan_nearby()
    assert [(r["address"], r["type"], r["display_name"]) for r in results] == [
        (BOOKOO_MAC, "bookoo", "BOOKOO"),
        (MOCK_MAC, "dummy_scale", "DummyScale"),
    ]

    # Binding same type does not trigger a backend switch
    await client.bind_scale(BOOKOO_MAC, "BOOKOO_SC 123456")
    assert switches == []
    assert json.loads(state.read_text(encoding="utf-8"))["scale_type"] == "bookoo"

    # Binding another type persists new scale_type and triggers restart callback
    await client.bind_scale(MOCK_MAC, "DummyScale Pro")
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert (saved["bookoo_mac"], saved["scale_type"]) == (MOCK_MAC, "dummy_scale")
    assert switches == ["dummy_scale"]
    assert scale_registry.resolve_scale_type("auto", state) == "dummy_scale"

    # Forgetting clears scale_type as well
    await client.forget_scale()
    assert "scale_type" not in json.loads(state.read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_base_scale_client_commands_pacing_and_bluez_recovery(monkeypatch, tmp_path) -> None:
    session = BridgeSession()
    client = _DummyScaleClient(session=session, adapter="hci0", state_file=tmp_path / "state.json")

    class _Connected:
        is_connected = True

    client._client = _Connected()

    # Optional BOOKOO-only commands return False cleanly on minimal driver
    assert await client.send_beep_level(3) is False
    assert await client.send_shutdown() is False
    assert await client.send_flow_smoothing(False) is False
    assert await client.send_touch_guard(True) is False
    assert await client.send_fast_startup(True) is False
    assert await client.request_mode_config() is False

    # Tare + Start falls back automatically to TARE then TIMER_START
    assert await client.send_tare_and_start() is True
    queued = []
    while not client._cmd_queue.empty():
        lbl, pl, _ = client._cmd_queue.get_nowait()
        queued.append((lbl, pl))
    assert queued == [("TARE", b"T"), ("TIMER_START", b"R")]

    # BlueZ stale-link recovery guards _connect_and_stream automatically for every subclass
    calls: list[str] = []

    async def _fake_clear(adapter, address):
        calls.append(f"clear:{adapter}:{address}")
        return False

    async def _fake_once(device, *, direct=False):
        calls.append(f"connect:{device}")

    monkeypatch.setattr(bluez_recovery, "clear_stale_connection", _fake_clear)
    monkeypatch.setattr(client, "_connect_and_stream_once", _fake_once)
    client._client = None
    await client._connect_and_stream(MOCK_MAC)
    assert calls == [f"clear:hci0:{MOCK_MAC}", f"connect:{MOCK_MAC}"]


@pytest.mark.asyncio
async def test_web_bind_scale_type_and_capability_portal_markup() -> None:
    bound: list[tuple[str, str, Optional[str]]] = []

    async def _bind(addr: str, name: str, scale_type: Optional[str] = None) -> None:
        bound.append((addr, name, scale_type))

    async def _noop(*_a, **_kw):
        return True

    cb = web_server.PortalCallbacks(
        get_status=lambda: {"bookoo": {"connected": False}, "mini": {}, "logs": []},
        scan_bookoo=lambda: asyncio.sleep(0, result=[]),
        bind_bookoo=_bind,
        forget_bookoo=_noop,
        tare_bookoo=_noop,
        set_advertise_name=_noop,
        set_keepalive_when_off=_noop,
        start_pairing=lambda: asyncio.sleep(0, result=180),
        stop_pairing=_noop,
        clear_logs=lambda: None,
    )
    srv = web_server.WebPortalServer(callbacks=cb, host="127.0.0.1", port=0)
    st, _, raw = await srv._dispatch(
        "POST",
        "/api/bookoo/bind",
        json.dumps({"address": MOCK_MAC, "name": "DummyScale", "scale_type": "dummy_scale"}).encode(),
    )
    assert st == "200 OK"
    assert json.loads(raw.decode()) == {
        "ok": True,
        "address": MOCK_MAC,
        "name": "DummyScale",
        "scale_type": "dummy_scale",
    }
    assert bound == [(MOCK_MAC, "DummyScale", "dummy_scale")]

    # Portal HTML carries capability tags for generic multi-scale UI rendering
    for cap in (
        "timer",
        "power_off",
        "flow_smoothing",
        "buzzer",
        "standby_minutes",
        "fast_startup",
        "auto_compatible_mode",
        "modes",
        "ultra_settings",
        "auto_shutdown_on_standby",
        "ready_chime",
        "touch_guard",
    ):
        assert f'data-cap="{cap}"' in web_server.PORTAL_HTML
    assert "syncScaleDriverUi" in web_server.PORTAL_HTML

    # Daemon wires scale_registry cleanly
    src = inspect.getsource(main.run_daemon)
    assert "scale_registry.resolve_scale_type(scale_type_setting, state_file)" in src
    assert "scale_registry.get_driver(scale_type)" in src
    assert "scale_caps.firmware_check" in src
    assert "loop.call_later(0.3, stop_event.set)" in src
