"""Recover a scale from a stale BlueZ connection state.

Failure mode (BlueZ 5.66, observed on a Pi Zero W):
  bluetoothd keeps the scale's Device1 object marked Connected after the link is gone. Seen after a
  supervision timeout (HCI 0x08, e.g. the scale falls asleep) and after bluetoothd restarts while the
  scale is connected. Every new link then logs
      device_add_connection() Device XX is already connected
      No matching connection for device
  GATT discovery never runs on the new link and bleak raises "failed to discover services, device
  disconnected" on every attempt, forever.

Fix: before connecting, ask BlueZ whether it still considers the device connected while the bridge
holds no link; if so, remove the device object (RemoveDevice drops the stale connection and the
cached attributes, not the bridge's own binding). BlueZ can also hold the stale link internally while
Device1.Connected already reads false (seen right after a bluetoothd restart), so the first
stale-discovery failure removes the device object as well; removal only costs a GATT re-discovery.
"""

from __future__ import annotations

import logging
from typing import Optional

from dbus_fast import BusType, Message, MessageType, Variant
from dbus_fast.aio import MessageBus

log = logging.getLogger(__name__)

STALE_DISCOVERY_MARKER = "failed to discover services"
STALE_DISCOVERY_THRESHOLD = 1  # consecutive stale-discovery failures before the device object is dropped


def is_stale_discovery_error(exc: BaseException) -> bool:
    return STALE_DISCOVERY_MARKER in str(exc).lower()


def adapter_object_path(adapter: Optional[str]) -> str:
    return f"/org/bluez/{adapter or 'hci0'}"


def device_object_path(adapter: Optional[str], address: str) -> str:
    return f"{adapter_object_path(adapter)}/dev_{address.upper().replace(':', '_')}"


async def _call(message: Message) -> Message:
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        return await bus.call(message)
    finally:
        bus.disconnect()


async def bluez_reports_connected(adapter: Optional[str], address: str) -> bool:
    """True when BlueZ's Device1.Connected is set; False when unset or BlueZ has no such device."""
    reply = await _call(
        Message(
            destination="org.bluez",
            path=device_object_path(adapter, address),
            interface="org.freedesktop.DBus.Properties",
            member="Get",
            signature="ss",
            body=["org.bluez.Device1", "Connected"],
        )
    )
    if reply.message_type == MessageType.ERROR:
        return False  # org.freedesktop.DBus.Error.UnknownObject: BlueZ does not know the device
    value = reply.body[0]
    return bool(value.value if isinstance(value, Variant) else value)


async def remove_bluez_device(adapter: Optional[str], address: str) -> bool:
    """Calls org.bluez.Adapter1.RemoveDevice; returns True when BlueZ removed the device."""
    reply = await _call(
        Message(
            destination="org.bluez",
            path=adapter_object_path(adapter),
            interface="org.bluez.Adapter1",
            member="RemoveDevice",
            signature="o",
            body=[device_object_path(adapter, address)],
        )
    )
    if reply.message_type == MessageType.ERROR:
        log.warning("BlueZ RemoveDevice(%s) failed: %s %s", address, reply.error_name, reply.body)
        return False
    return True


async def clear_stale_connection(adapter: Optional[str], address: str) -> bool:
    """Pre-connect check: drop the device object if BlueZ claims a link the bridge does not hold.

    Call only while the bridge has no live client for `address`. Returns True when it removed one.
    """
    if not await bluez_reports_connected(adapter, address):
        return False
    removed = await remove_bluez_device(adapter, address)
    if removed:
        log.warning("BlueZ still marked %s connected without a live link; removed the stale device object", address)
    return removed


class StaleDiscoveryGuard:
    """Second line of defence: drop the device object after repeated stale-discovery failures."""

    def __init__(self, threshold: int = STALE_DISCOVERY_THRESHOLD) -> None:
        self.threshold = threshold
        self.failures = 0

    def reset(self) -> None:
        self.failures = 0

    async def on_error(self, exc: BaseException, adapter: Optional[str], address: str) -> bool:
        """Returns True when the device object was removed."""
        if not is_stale_discovery_error(exc):
            self.failures = 0
            return False
        self.failures += 1
        if self.failures < self.threshold:
            return False
        self.failures = 0
        removed = await remove_bluez_device(adapter, address)
        if removed:
            log.warning("Removed BlueZ device object for %s after repeated service-discovery failures", address)
        return removed
