"""Tests for the bluetoothd restart watchdog (bluez_watchdog.py)."""

import asyncio

import pytest
from dbus_fast import Message, MessageType

from bookoo_lm_pi import bluez_watchdog
from bookoo_lm_pi.bluez_watchdog import BluezOwnerTracker, BluezRestartWatch


def test_same_owner_is_no_restart():
    tracker = BluezOwnerTracker(":1.5")
    assert tracker.on_owner_changed("", ":1.5") is False


def test_new_owner_is_a_restart():
    tracker = BluezOwnerTracker(":1.5")
    assert tracker.on_owner_changed(":1.5", ":1.9") is True


def test_owner_lost_then_back_is_one_restart():
    tracker = BluezOwnerTracker(":1.5")
    assert tracker.on_owner_changed(":1.5", "") is False
    assert tracker.on_owner_changed(":1.5", "") is False
    assert tracker.on_owner_changed("", ":1.9") is True
    assert tracker.on_owner_changed("", ":1.9") is False


def test_bluez_absent_at_start_then_appears_is_the_baseline():
    """Boot order on the Pi Zero: the bridge starts before bluetoothd (observed 2026-12-25)."""
    tracker = BluezOwnerTracker(None)
    assert tracker.on_owner_changed("", ":1.9") is False
    assert tracker.on_owner_changed(":1.9", "") is False
    assert tracker.on_owner_changed("", ":1.12") is True  # a later restart still counts


class FakeBus:
    """Minimal dbus-fast MessageBus: GetNameOwner/AddMatch replies and manual signal emission."""

    instances = []

    def __init__(self, bus_type=None):
        self.owner = ":1.5"
        self.handlers = []
        self.calls = []
        self.disconnected = False
        FakeBus.instances.append(self)

    async def connect(self):
        return self

    async def call(self, msg):
        self.calls.append((msg.member, list(msg.body)))
        if msg.member == "GetNameOwner":
            return Message(message_type=MessageType.METHOD_RETURN, reply_serial=1, signature="s", body=[self.owner])
        return Message(message_type=MessageType.METHOD_RETURN, reply_serial=1)

    def add_message_handler(self, handler):
        self.handlers.append(handler)

    def emit(self, name, old, new):
        sig = Message(
            message_type=MessageType.SIGNAL,
            path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus",
            member="NameOwnerChanged",
            signature="sss",
            body=[name, old, new],
        )
        for handler in self.handlers:
            handler(sig)

    def disconnect(self):
        self.disconnected = True


@pytest.fixture
def fake_bus(monkeypatch):
    FakeBus.instances.clear()
    monkeypatch.setattr(bluez_watchdog, "MessageBus", FakeBus)
    return FakeBus.instances


async def _until(predicate):
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


async def test_watch_fires_once_after_bluetoothd_replaced(fake_bus):
    fired = []
    task = asyncio.create_task(bluez_watchdog.watch(lambda: fired.append(1), settle_sec=0))
    await _until(lambda: fake_bus and fake_bus[0].handlers)
    bus = fake_bus[0]
    assert ("AddMatch", [bluez_watchdog.MATCH_RULE]) in bus.calls
    bus.emit("org.other", ":1.1", ":1.2")  # other names are ignored
    bus.emit("org.bluez", ":1.5", "")  # bluetoothd stopped
    await asyncio.sleep(0.02)
    assert fired == []
    bus.emit("org.bluez", "", ":1.9")  # new bluetoothd
    await asyncio.wait_for(task, 1)
    assert fired == [1]
    assert bus.disconnected


async def test_watch_cancel_disconnects_bus(fake_bus):
    task = asyncio.create_task(bluez_watchdog.watch(lambda: None, settle_sec=0))
    await _until(lambda: fake_bus and fake_bus[0].handlers)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake_bus[0].disconnected


async def test_restart_watch_sets_flag_and_stops_daemon():
    stop = asyncio.Event()

    async def watch(on_restart):
        await asyncio.sleep(0)
        on_restart()

    w = BluezRestartWatch(on_restart=stop.set, watch_fn=watch)
    w.start()
    await asyncio.wait_for(stop.wait(), 1)
    await w.stop()
    assert w.restarted is True


async def test_restart_watch_stop_cancels_running_watch():
    cancelled = asyncio.Event()

    async def watch(on_restart):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    w = BluezRestartWatch(on_restart=lambda: None, watch_fn=watch)
    w.start()
    await asyncio.sleep(0.01)
    await w.stop()
    assert cancelled.is_set() and w.restarted is False


async def test_restart_watch_failure_is_logged_not_raised(caplog):
    async def watch(on_restart):
        raise OSError("no system bus")

    w = BluezRestartWatch(on_restart=lambda: None, watch_fn=watch)
    w.start()
    await asyncio.sleep(0.01)
    await w.stop()  # must not raise
    assert w.restarted is False
    assert "bluetoothd watchdog stopped: OSError" in caplog.text


async def test_watch_subscribes_before_reading_the_owner(fake_bus):
    task = asyncio.create_task(bluez_watchdog.watch(lambda: None, settle_sec=0))
    await _until(lambda: fake_bus and any(c[0] == "GetNameOwner" for c in fake_bus[0].calls))
    members = [c[0] for c in fake_bus[0].calls]
    assert members.index("AddMatch") < members.index("GetNameOwner")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_watch_baseline_from_owner_query_detects_later_restart(fake_bus):
    fired = []
    task = asyncio.create_task(bluez_watchdog.watch(lambda: fired.append(1), settle_sec=0))
    await _until(lambda: fake_bus and any(c[0] == "GetNameOwner" for c in fake_bus[0].calls))
    await asyncio.sleep(0.01)
    fake_bus[0].emit("org.bluez", ":1.5", ":1.7")  # owner :1.5 came from GetNameOwner
    await asyncio.wait_for(task, 1)
    assert fired == [1]


def test_run_daemon_exits_for_systemd_restart_after_bluetoothd_restart():
    import inspect

    from bookoo_lm_pi import main

    source = inspect.getsource(main.run_daemon)
    assert "BluezRestartWatch(on_restart=stop_event.set)" in source
    assert source.index("bluez_watch.start()") < source.index("await lm_server.start()")
    assert "raise SystemExit(bluez_watchdog.EXIT_CODE)" in source


def test_systemd_unit_never_hits_the_start_limit():
    from pathlib import Path

    unit = (Path(__file__).resolve().parents[1] / "systemd" / "bookoo-lm-bridge.service").read_text()
    head, _, service = unit.partition("[Service]")
    assert "StartLimitIntervalSec=0" in head and "Restart=always" in service


def test_installers_restart_bluetoothd_only_with_the_bridge_stopped():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for script in (root / "install.sh", root / "packaging" / "build-deb.sh"):
        text = script.read_text()
        restart_bt = text.index("systemctl restart bluetooth")
        assert text.count("systemctl restart bluetooth") == 1, script.name
        assert text.rindex("systemctl stop bookoo-lm-bridge.service", 0, restart_bt) < restart_bt, script.name
