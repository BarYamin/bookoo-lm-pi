"""Tests for the stale BlueZ connection recovery (bluez_recovery.py) and its BookooBleClient hook."""

import pytest
from bleak.exc import BleakError
from dbus_fast import Message, MessageType, Variant

from bookoo_lm_pi import bluez_recovery
from bookoo_lm_pi.bookoo_client import BookooBleClient
from bookoo_lm_pi.state_machine import BridgeSession

STALE = BleakError("failed to discover services, device disconnected")
ADDR = "E4:31:B9:1E:6A:58"


def test_object_paths():
    assert bluez_recovery.device_object_path(None, "e4:31:b9:1e:6a:58") == "/org/bluez/hci0/dev_E4_31_B9_1E_6A_58"
    assert bluez_recovery.device_object_path("hci1", "AA:BB:CC:DD:EE:FF") == "/org/bluez/hci1/dev_AA_BB_CC_DD_EE_FF"
    assert bluez_recovery.adapter_object_path("hci1") == "/org/bluez/hci1"


def test_stale_error_detection():
    assert bluez_recovery.is_stale_discovery_error(STALE)
    assert not bluez_recovery.is_stale_discovery_error(BleakError("Device with address X was not found."))


def _reply(body=None, error=None):
    if error:
        return Message(message_type=MessageType.ERROR, error_name=error, reply_serial=1, signature="s", body=["x"])
    return Message(message_type=MessageType.METHOD_RETURN, reply_serial=1, signature="v", body=body or [])


@pytest.fixture
def bus(monkeypatch):
    """Fake D-Bus: replies keyed by method member; records every call."""
    state = {"connected": True, "calls": [], "remove_error": None, "get_error": None}

    async def fake_call(message):
        state["calls"].append((message.member, message.path, list(message.body)))
        if message.member == "Get":
            if state["get_error"]:
                return _reply(error=state["get_error"])
            return _reply(body=[Variant("b", state["connected"])])
        if message.member == "RemoveDevice":
            if state["remove_error"]:
                return _reply(error=state["remove_error"])
            state["connected"] = False
            return _reply()
        raise AssertionError(message.member)

    monkeypatch.setattr(bluez_recovery, "_call", fake_call)
    return state


async def test_reports_connected_reads_device1_property(bus):
    assert await bluez_recovery.bluez_reports_connected("hci0", ADDR) is True
    member, path, body = bus["calls"][0]
    assert (member, path, body) == ("Get", "/org/bluez/hci0/dev_E4_31_B9_1E_6A_58", ["org.bluez.Device1", "Connected"])
    bus["connected"] = False
    assert await bluez_recovery.bluez_reports_connected("hci0", ADDR) is False


async def test_unknown_device_is_not_connected(bus):
    bus["get_error"] = "org.freedesktop.DBus.Error.UnknownObject"
    assert await bluez_recovery.bluez_reports_connected(None, ADDR) is False
    assert await bluez_recovery.clear_stale_connection(None, ADDR) is False
    assert [c[0] for c in bus["calls"]] == ["Get", "Get"]


async def test_clear_stale_connection_removes_only_when_marked_connected(bus):
    assert await bluez_recovery.clear_stale_connection("hci0", ADDR) is True
    assert bus["calls"][1] == ("RemoveDevice", "/org/bluez/hci0", ["/org/bluez/hci0/dev_E4_31_B9_1E_6A_58"])
    bus["calls"].clear()
    assert await bluez_recovery.clear_stale_connection("hci0", ADDR) is False
    assert [c[0] for c in bus["calls"]] == ["Get"]


async def test_remove_error_reply_returns_false(bus):
    bus["remove_error"] = "org.bluez.Error.Failed"
    assert await bluez_recovery.remove_bluez_device(None, ADDR) is False


@pytest.fixture
def removed(monkeypatch):
    calls = []

    async def fake_remove(adapter, address):
        calls.append((adapter, address))
        return True

    monkeypatch.setattr(bluez_recovery, "remove_bluez_device", fake_remove)
    return calls


async def test_guard_removes_only_at_threshold(removed):
    guard = bluez_recovery.StaleDiscoveryGuard(threshold=2)
    assert await guard.on_error(STALE, None, ADDR) is False
    assert removed == []
    assert await guard.on_error(STALE, None, ADDR) is True
    assert removed == [(None, ADDR)]
    assert guard.failures == 0  # counting restarts after a removal


async def test_other_errors_and_success_reset_the_count(removed):
    guard = bluez_recovery.StaleDiscoveryGuard(threshold=2)
    await guard.on_error(STALE, None, "A")
    await guard.on_error(BleakError("not found"), None, "A")
    await guard.on_error(STALE, None, "A")
    assert removed == []
    guard.reset()
    await guard.on_error(STALE, None, "A")
    assert removed == []


def _client(adapter="hci0"):
    return BookooBleClient(BridgeSession(), adapter=adapter)


@pytest.fixture
def prechecks(monkeypatch):
    calls = []

    async def fake_clear(adapter, address):
        calls.append((adapter, address))
        return False

    monkeypatch.setattr(bluez_recovery, "clear_stale_connection", fake_clear)
    return calls


async def test_client_prechecks_before_every_connect(monkeypatch, prechecks):
    client = _client()
    order = []

    async def ok_once(device, *, direct=False):
        order.append("connect")
        client._client = object()  # a session that ends normally

    monkeypatch.setattr(client, "_connect_and_stream_once", ok_once)
    await client._connect_and_stream(ADDR)
    await client._connect_and_stream(ADDR)
    assert prechecks == [("hci0", ADDR), ("hci0", ADDR)]
    assert order == ["connect", "connect"]
    assert client._client is None


async def test_client_precheck_runs_again_after_mid_session_exception(monkeypatch, prechecks):
    client = _client()

    async def crash_with_client_set(device, *, direct=False):
        client._client = object()  # e.g. start_notify raised inside the session
        raise BleakError("notify failed")

    monkeypatch.setattr(client, "_connect_and_stream_once", crash_with_client_set)
    for _ in range(2):
        with pytest.raises(BleakError):
            await client._connect_and_stream(ADDR)
    assert len(prechecks) == 2
    assert client._client is None


async def test_client_precheck_failure_does_not_block_connect(monkeypatch):
    async def broken_clear(adapter, address):
        raise OSError("no system bus")

    monkeypatch.setattr(bluez_recovery, "clear_stale_connection", broken_clear)
    client = _client()
    connected = []

    async def ok_once(device, *, direct=False):
        connected.append(device)

    monkeypatch.setattr(client, "_connect_and_stream_once", ok_once)
    await client._connect_and_stream(ADDR)
    assert connected == [ADDR]


async def test_client_connect_drops_device_on_first_stale_error(monkeypatch, prechecks, removed):
    """Device1.Connected can already read false while bluetoothd still holds the stale link."""
    client = _client()

    async def failing_once(device, *, direct=False):
        raise STALE

    monkeypatch.setattr(client, "_connect_and_stream_once", failing_once)
    with pytest.raises(BleakError):
        await client._connect_and_stream(ADDR)
    assert removed == [("hci0", ADDR)]


async def test_client_other_errors_never_drop_the_device(monkeypatch, prechecks, removed):
    client = _client()

    async def not_found(device, *, direct=False):
        raise BleakError("Device with address E4:31:B9:1E:6A:58 was not found.")

    monkeypatch.setattr(client, "_connect_and_stream_once", not_found)
    for _ in range(3):
        with pytest.raises(BleakError):
            await client._connect_and_stream(ADDR)
    assert removed == []


async def test_cleanup_failure_never_masks_connect_error(monkeypatch, prechecks):
    async def broken_remove(adapter, address):
        raise OSError("no system bus")

    monkeypatch.setattr(bluez_recovery, "remove_bluez_device", broken_remove)
    client = _client(adapter=None)

    async def failing_once(device, *, direct=False):
        raise STALE

    monkeypatch.setattr(client, "_connect_and_stream_once", failing_once)
    for _ in range(2):
        with pytest.raises(BleakError, match="failed to discover services"):
            await client._connect_and_stream(ADDR)
