"""BLE central for Felicita scales (Arc / Incline / Parallel), selected with SCALE_TYPE.

FelicitaBleClient subclasses BookooBleClient so pairing, persistence, bound-MAC discovery,
reconnect/backoff, BlueZ recovery, release, TARE/TIMER debouncing, auto-tare and 1st-drop logic are
shared. Only the radio-facing parts differ: the notify/write characteristic, frame decoding and
command bytes.

BookooBleClient queues commands with a label (`_enqueue("TARE", ...)`). `_enqueue` here maps the
labels the Felicita supports to its ASCII commands and drops every other (BOOKOO-only) command.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from bleak import BleakClient
from bleak.backends.device import BLEDevice

from . import acaia_protocol as acaia
from . import felicita_protocol as felicita
from .bookoo_client import (
    DIRECT_CONNECT_TIMEOUT_SEC,
    MIN_WRITE_SPACING_SEC,
    POST_TARE_QUIET_SEC,
    BookooBleClient,
)
from .bookoo_protocol import BookooMeasurement

log = logging.getLogger(__name__)

# Upstream command label -> Felicita command bytes. Labels not listed are BOOKOO-only.
LABEL_TO_COMMAND: dict[str, bytes] = {
    "TARE": felicita.CMD_TARE,
    "AUTO_TARE": felicita.CMD_TARE,
    "TIMER_START": felicita.CMD_TIMER_START,
    "TIMER_STOP": felicita.CMD_TIMER_STOP,
    "TIMER_RESET": felicita.CMD_TIMER_RESET,
}
TARE_LABELS = ("TARE", "AUTO_TARE")


class FelicitaBleClient(BookooBleClient):
    """Auto-reconnecting Felicita client with the BookooBleClient interface used by main.py."""

    SCALE_TYPE = "felicita"
    SCALE_LABEL = "Felicita Scale"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._flow = felicita.FlowEstimator()
        self._write_with_response = False
        self._warned_unit: Optional[str] = None

    # ---- commands -------------------------------------------------------------------------

    def _enqueue(self, label: str, payload: bytes, delay_sec: float) -> bool:
        if label == "TARE_START":
            ok = super()._enqueue("TARE", felicita.CMD_TARE, delay_sec)
            if ok:
                super()._enqueue("TIMER_START", felicita.CMD_TIMER_START, 0.0)
            return ok
        command = LABEL_TO_COMMAND.get(label)
        if command is None:
            log.debug("Felicita: ignoring BOOKOO-only command %s", label)
            return False
        return super()._enqueue(label, command, delay_sec)

    async def _writer_loop(self) -> None:
        # Same pacing as upstream (post-tare quiet, min spacing), but writes to Felicita FFE1.
        while self._running:
            label, payload, delay_sec = await self._cmd_queue.get()
            if delay_sec > 0:
                await asyncio.sleep(delay_sec)
            now = time.monotonic()
            if label.startswith("TIMER_") and self._last_tare_written_at > 0.0:
                since_tare = now - self._last_tare_written_at
                if 0.0 <= since_tare < POST_TARE_QUIET_SEC:
                    await asyncio.sleep(POST_TARE_QUIET_SEC - since_tare)
                    now = time.monotonic()
            if self._last_write_at > 0.0:
                since_write = now - self._last_write_at
                if 0.0 <= since_write < MIN_WRITE_SPACING_SEC:
                    await asyncio.sleep(MIN_WRITE_SPACING_SEC - since_write)
            client = self._client
            if client is None or not client.is_connected:
                continue
            try:
                await client.write_gatt_char(felicita.CHAR_UUID, payload, response=self._write_with_response)
                written_at = time.monotonic()
                self._last_write_at = written_at
                if label in TARE_LABELS:
                    self._last_tare_written_at = written_at
                    self._flow.reset()
                log.info("Felicita TX %s (%r)", label, payload)
            except Exception as exc:
                log.warning("Felicita TX %s failed: %s", label, exc)

    # ---- measurements ---------------------------------------------------------------------

    def _measurement_from_frame(self, raw: bytes, now: float) -> Optional[BookooMeasurement]:
        reading = felicita.parse_frame(raw)
        if reading is None:
            return None
        if reading.unit and "g" not in reading.unit and reading.unit != self._warned_unit:
            self._warned_unit = reading.unit
            log.warning("Felicita reports unit %r: switch the scale to grams for Brew-by-Weight", reading.unit)
        battery = reading.battery_percent
        return BookooMeasurement(
            grams=reading.grams,
            timer_ms=0,
            battery_percent=self._session.battery_percent if battery is None else battery,
            flow_gps=round(self._flow.feed(now, reading.grams), 2),
        )

    def _reset_link_state(self) -> None:
        self._last_scale_timer_ms = None
        self._scale_timer_advanced_at = 0.0
        self._last_tare_tx_at = 0.0
        self._last_tare_written_at = 0.0
        self._last_timer_start_tx_at = 0.0
        self._last_write_at = 0.0
        self._flow.reset()

    async def _connect_and_stream_once(self, device: BLEDevice | str, *, direct: bool = False) -> None:
        disconnected = asyncio.Event()
        connected_ready = False
        connected_at: Optional[float] = None
        rx_frames = 0
        addr = device.address if isinstance(device, BLEDevice) else str(device)
        label_name = (device.name if isinstance(device, BLEDevice) else None) or self._bound_name or "Felicita"

        def _on_disconnect(_: BleakClient) -> None:
            if not connected_ready:
                return
            details = [f"rx={rx_frames} frames"]
            if connected_at is not None:
                details.append(f"dur={max(0.0, time.monotonic() - connected_at):.1f}s")
            hci_evt = self._hci_monitor.recent_disconnect_for(addr) if self._hci_monitor is not None else None
            if hci_evt is not None:
                details.append(f"hci=0x{hci_evt.reason_code:02X} ({hci_evt.reason_name})")
            log.info("Felicita disconnected (%s, %s)", addr, ", ".join(details))
            if rx_frames > 0 and self._running and not self.is_released():
                self._prefer_direct_reconnect = True
                self._last_direct_connect_at = 0.0
                self._unexpected_drop_at = time.monotonic()
                self._reconnect_attempt_num = 0
                self._scan_pause_logged_until = 0.0
            self._reset_link_state()
            self._session.mark_bookoo_disconnected()
            disconnected.set()

        def _on_notify(_: object, data: bytearray) -> None:
            nonlocal rx_frames
            m = self._measurement_from_frame(bytes(data), time.monotonic())
            if m is None:
                log.debug("Felicita RX (not a weight frame): %s", bytes(data).hex(" "))
                return
            rx_frames += 1
            if self._handle_measurement(m):
                asyncio.create_task(self.send_timer(acaia.TimerAction.START, reset_before_start=False))

        self._reset_link_state()
        log.info("Connecting to Felicita '%s' (%s%s)...", label_name, addr, ", direct" if direct else "")
        async with BleakClient(
            device,
            disconnected_callback=_on_disconnect,
            adapter=self._adapter,
            timeout=DIRECT_CONNECT_TIMEOUT_SEC if direct else 10.0,
        ) as client:
            disconnected.clear()
            connected_ready = True
            connected_at = time.monotonic()
            self._scan_misses = 0
            self._prefer_direct_reconnect = False
            self._unexpected_drop_at = None
            self._reconnect_attempt_num = 0
            self._scan_pause_logged_until = 0.0
            char = client.services.get_characteristic(felicita.CHAR_UUID)
            if char is None:
                raise RuntimeError(f"Felicita characteristic {felicita.CHAR_UUID} not found on {addr}")
            self._write_with_response = "write-without-response" not in char.properties
            self._client = client
            await client.start_notify(felicita.CHAR_UUID, _on_notify)
            log.info("Felicita connected & streaming weight (%s)", addr)
            while self._running and not disconnected.is_set() and not self.is_released() and client.is_connected:
                await asyncio.sleep(0.5)
            if not disconnected.is_set():
                reason = "stopping" if not self._running else "released or link lost"
                log.info("Felicita stream ended (%s, reason=%s, rx=%d frames)", addr, reason, rx_frames)
        self._client = None
