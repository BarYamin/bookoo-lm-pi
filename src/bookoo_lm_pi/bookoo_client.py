"""Radio-friendly BLE Central client for physical BOOKOO Mini / Ultra scales."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Optional

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from . import acaia_protocol as acaia
from . import bookoo_protocol as bookoo
from .state_machine import BridgeSession

log = logging.getLogger(__name__)

SCAN_WINDOW_SEC = 3.0
SCAN_PAUSE_SEC = 2.0
RECONNECT_DELAY_SEC = 1.5


def is_bookoo_advertisement(
    device: BLEDevice,
    adv: AdvertisementData,
    bound_mac: Optional[str] = None,
) -> bool:
    """Returns True if the BLE scan result matches the bound MAC or a BOOKOO scale."""
    addr = (device.address or "").upper()
    if bound_mac:
        return addr == bound_mac.upper()
    uuids = [u.lower() for u in (adv.service_uuids or [])]
    if bookoo.SERVICE_UUID in uuids:
        return True
    name = (adv.local_name or device.name or "").upper()
    return any(tag in name for tag in ("BOOKOO", "THEMIS", "BK-"))


class BookooBleClient:
    """Always-on auto-reconnecting BOOKOO Mini/Ultra client designed for Pi Zero 2 W."""

    def __init__(
        self,
        session: BridgeSession,
        adapter: str = "hci0",
        pinned_mac: Optional[str] = None,
        state_file: Optional[Path] = None,
    ) -> None:
        self._session = session
        self._adapter = adapter
        self._pinned_mac = pinned_mac.strip().upper() if pinned_mac else None
        self._state_file = state_file
        self._bound_mac: Optional[str] = self._pinned_mac or self._load_saved_mac()

        self._parser = bookoo.BookooStreamParser()
        self._client: Optional[BleakClient] = None
        self._cmd_queue: asyncio.Queue[tuple[str, bytes, float]] = asyncio.Queue(maxsize=16)
        self._running = False
        self._loop_task: Optional[asyncio.Task] = None
        self._writer_task: Optional[asyncio.Task] = None

    @property
    def bound_mac(self) -> Optional[str]:
        return self._bound_mac

    def start(self) -> None:
        self._running = True
        self._loop_task = asyncio.create_task(self._connection_loop(), name="bookoo-loop")
        self._writer_task = asyncio.create_task(self._writer_loop(), name="bookoo-writer")

    async def stop(self) -> None:
        self._running = False
        for task in (self._loop_task, self._writer_task):
            if task and not task.done():
                task.cancel()
        await self._disconnect_quietly()
        self._session.mark_bookoo_disconnected()

    async def send_tare(self) -> None:
        self._enqueue("TARE", bookoo.cmd_tare(), 0.0)

    async def send_timer(self, action: acaia.TimerAction, reset_before_start: bool = False) -> None:
        if action == acaia.TimerAction.START:
            if reset_before_start:
                self._enqueue("TIMER_RESET", bookoo.cmd_timer_reset(), 0.0)
                self._enqueue("TIMER_START", bookoo.cmd_timer_start(), 0.08)
            else:
                self._enqueue("TIMER_START", bookoo.cmd_timer_start(), 0.0)
        elif action == acaia.TimerAction.STOP:
            self._enqueue("TIMER_STOP", bookoo.cmd_timer_stop(), 0.0)
        elif action == acaia.TimerAction.RESET:
            self._enqueue("TIMER_RESET", bookoo.cmd_timer_reset(), 0.0)

    def _enqueue(self, label: str, payload: bytes, delay_sec: float) -> None:
        if self._client is None or not self._client.is_connected:
            log.debug("Skipping BOOKOO %s (scale offline)", label)
            return
        if self._cmd_queue.full():
            try:
                self._cmd_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self._cmd_queue.put_nowait((label, payload, delay_sec))

    async def _writer_loop(self) -> None:
        while self._running:
            label, payload, delay_sec = await self._cmd_queue.get()
            if delay_sec > 0:
                await asyncio.sleep(delay_sec)
            client = self._client
            if client is None or not client.is_connected:
                continue
            try:
                await client.write_gatt_char(bookoo.CHAR_WRITE_UUID, payload, response=False)
                log.info("BOOKOO TX %s (%s)", label, payload.hex(" ").upper())
            except Exception as exc:
                log.warning("BOOKOO TX %s failed: %s", label, exc)

    async def _connection_loop(self) -> None:
        log.info(
            "BOOKOO listener active (%s)",
            f"bound={self._bound_mac}" if self._bound_mac else "auto-discovering first BOOKOO scale",
        )
        while self._running:
            try:
                device = await self._discover_once()
                if device is None:
                    await asyncio.sleep(SCAN_PAUSE_SEC)
                    continue

                if not self._bound_mac:
                    self._bound_mac = device.address.upper()
                    self._save_mac(self._bound_mac, device.name or "BOOKOO")
                    log.info("Auto-bound BOOKOO scale: %s (%s)", device.name or "BOOKOO", self._bound_mac)

                await self._connect_and_stream(device)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("BOOKOO connection cycle error: %s", exc)
            finally:
                self._session.mark_bookoo_disconnected()

            if self._running:
                await asyncio.sleep(RECONNECT_DELAY_SEC)

    async def _discover_once(self) -> Optional[BLEDevice]:
        found = await BleakScanner.discover(
            timeout=SCAN_WINDOW_SEC,
            return_adv=True,
            adapter=self._adapter,
        )
        best_device: Optional[BLEDevice] = None
        best_rssi = -999
        for device, adv in found.values():
            if is_bookoo_advertisement(device, adv, self._bound_mac):
                rssi = adv.rssi if adv.rssi is not None else -100
                if rssi > best_rssi:
                    best_rssi = rssi
                    best_device = device
        return best_device

    async def _connect_and_stream(self, device: BLEDevice) -> None:
        disconnected = asyncio.Event()

        def _on_disconnect(_: BleakClient) -> None:
            log.info("BOOKOO disconnected (%s)", device.address)
            self._session.mark_bookoo_disconnected()
            disconnected.set()

        def _on_notify(_: object, data: bytearray) -> None:
            for m in self._parser.feed(bytes(data)):
                self._session.update_bookoo_measurement(m)

        self._parser.reset()
        log.info("Connecting to BOOKOO '%s' (%s)...", device.name or "BOOKOO", device.address)
        async with BleakClient(
            device,
            disconnected_callback=_on_disconnect,
            adapter=self._adapter,
            timeout=10.0,
        ) as client:
            self._client = client
            await client.start_notify(bookoo.CHAR_NOTIFY_UUID, _on_notify)
            log.info("BOOKOO connected & streaming weight (%s)", device.address)
            while self._running and not disconnected.is_set() and client.is_connected:
                await asyncio.sleep(0.5)
        self._client = None

    async def _disconnect_quietly(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass

    def _load_saved_mac(self) -> Optional[str]:
        if not self._state_file or not self._state_file.exists():
            return None
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            mac = str(data.get("bookoo_mac") or "").strip().upper()
            return mac or None
        except Exception:
            return None

    def _save_mac(self, mac: str, name: str) -> None:
        if not self._state_file:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(
                json.dumps({"bookoo_mac": mac, "bookoo_name": name}, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            log.debug("Could not persist bound BOOKOO MAC to %s: %s", self._state_file, exc)
