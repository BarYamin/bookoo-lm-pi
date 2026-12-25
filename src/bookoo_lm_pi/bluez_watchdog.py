"""Restart the bridge when bluetoothd restarts.

The LM GATT application and the advertisement are registered with bluetoothd once at startup. When
bluetoothd restarts (crash, package upgrade, `systemctl restart bluetooth`), both are gone: the
adapter stops advertising and the Linea Mini can never reconnect, while the process keeps running.
The watchdog follows the owner of the `org.bluez` bus name; when a new bluetoothd takes it, run_daemon
shuts down cleanly and exits with EXIT_CODE, so systemd (Restart=always) starts a fresh bridge that
registers again.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Optional

from dbus_fast import BusType, Message, MessageType
from dbus_fast.aio import MessageBus

log = logging.getLogger(__name__)

BLUEZ_NAME = "org.bluez"
SETTLE_SEC = 2.0  # let the new bluetoothd power the adapter before the bridge restarts
EXIT_CODE = 75  # EX_TEMPFAIL: makes the restart visible as a failure in systemd/journal
MATCH_RULE = (
    "type='signal',sender='org.freedesktop.DBus',interface='org.freedesktop.DBus',"
    f"member='NameOwnerChanged',arg0='{BLUEZ_NAME}'"
)


class BluezOwnerTracker:
    """Decides from NameOwnerChanged signals whether bluetoothd was replaced since the bridge started."""

    def __init__(self, initial_owner: Optional[str]) -> None:
        # No bluetoothd yet (boot: the Pi's UART controller appears late): the bridge cannot have
        # registered anything, so the first bluetoothd that appears is the baseline, not a restart.
        self.owner = initial_owner or None
        self.lost = False

    def on_owner_changed(self, old_owner: str, new_owner: str) -> bool:
        """Returns True when a different bluetoothd now owns org.bluez (the bridge must restart)."""
        if not new_owner:
            if self.owner is not None and not self.lost:
                log.warning("bluetoothd left the system bus; waiting for it to come back")
                self.lost = True
            return False
        if self.owner is None:
            self.owner = new_owner
            return False
        replaced = self.lost or new_owner != self.owner
        self.owner = new_owner
        self.lost = False
        return replaced


async def _get_owner(bus: MessageBus) -> Optional[str]:
    reply = await bus.call(
        Message(
            destination="org.freedesktop.DBus",
            path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus",
            member="GetNameOwner",
            signature="s",
            body=[BLUEZ_NAME],
        )
    )
    if reply.message_type == MessageType.ERROR:
        return None  # org.freedesktop.DBus.Error.NameHasNoOwner
    return str(reply.body[0])


async def watch(on_restart: Callable[[], None], settle_sec: float = SETTLE_SEC) -> None:
    """Runs until cancelled; calls on_restart once after bluetoothd was replaced."""
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    replaced = asyncio.Event()
    try:
        tracker = BluezOwnerTracker(None)

        def handler(msg: Message) -> None:
            if msg.member != "NameOwnerChanged" or not msg.body or msg.body[0] != BLUEZ_NAME:
                return
            if tracker.on_owner_changed(str(msg.body[1]), str(msg.body[2])):
                replaced.set()

        bus.add_message_handler(handler)
        await bus.call(
            Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="AddMatch",
                signature="s",
                body=[MATCH_RULE],
            )
        )
        # Subscribe first, then read the owner: a restart in between cannot go unnoticed.
        owner = await _get_owner(bus)
        if tracker.owner is None and owner:
            tracker.owner = owner
        await replaced.wait()
        log.warning(
            "bluetoothd restarted: the LM GATT service and advertisement are gone; restarting the bridge in %.0fs",
            settle_sec,
        )
        await asyncio.sleep(settle_sec)
        on_restart()
    finally:
        bus.disconnect()


class BluezRestartWatch:
    """Runs watch() next to the daemon; `restarted` tells run_daemon to exit with EXIT_CODE."""

    def __init__(
        self,
        on_restart: Callable[[], None],
        watch_fn: Callable[[Callable[[], None]], Awaitable[None]] = watch,
    ) -> None:
        self._on_restart = on_restart
        self._watch_fn = watch_fn
        self._task: Optional[asyncio.Task] = None
        self.restarted = False

    def start(self) -> None:
        self._task = asyncio.create_task(self._watch_fn(self._fire), name="bluez-watchdog")
        self._task.add_done_callback(self._log_failure)

    def _fire(self) -> None:
        self.restarted = True
        self._on_restart()

    @staticmethod
    def _log_failure(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            exc = task.exception()
            log.warning("bluetoothd watchdog stopped: %s: %s", type(exc).__name__, exc)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
