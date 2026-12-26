"""Generic BLE scale abstractions, capability model, flow estimator, and shared client lifecycle.

New scale backends (e.g. Felicita, legacy Acaia, Timemore) should subclass ``BaseScaleClient``,
declare their ``ScaleCapabilities``, and register a ``ScaleDriver`` in ``scale_registry.py``.
All radio-agnostic plumbing — binding & ``state.json`` persistence, BlueZ stale-link recovery,
event-driven BLE discovery/reconnect, 5-min app release, command pacing/debouncing, and session
updates — lives here once.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional, Sequence

try:
    from bleak import BleakClient, BleakScanner
    from bleak.backends.device import BLEDevice
    from bleak.backends.scanner import AdvertisementData
except ImportError:  # pragma: no cover - allows importing pure protocol types without bleak
    BleakClient = Any  # type: ignore[misc,assignment]
    BleakScanner = Any  # type: ignore[misc,assignment]
    BLEDevice = Any  # type: ignore[misc,assignment]
    AdvertisementData = Any  # type: ignore[misc,assignment]

from . import acaia_protocol as acaia
from . import bluez_recovery

if TYPE_CHECKING:
    from .state_machine import BridgeSession

log = logging.getLogger(__name__)

SCAN_WINDOW_SEC = 3.0
SCAN_PAUSE_SEC = 2.0
RECONNECT_DELAY_SEC = 1.5
DIRECT_CONNECT_AFTER_MISSES = 2
DIRECT_CONNECT_BACKOFF_SEC = 30.0
DIRECT_CONNECT_TIMEOUT_SEC = 6.0
HOT_RECONNECT_LOG_WINDOW_SEC = 120.0
SHUTDOWN_GRACE_SEC = 15.0
TARE_DEBOUNCE_SEC = 1.8
TIMER_START_DEBOUNCE_SEC = 2.0
MIN_WRITE_SPACING_SEC = 0.08
POST_TARE_QUIET_SEC = 0.45
DEFAULT_RELEASE_SEC = 300.0
MAX_RELEASE_SEC = 1800.0

VIRTUAL_SCALE_NAME_PREFIXES = ("LMZ-", "LUNAR-", "ACAIA")


def is_virtual_bridge_name(name: Optional[str]) -> bool:
    """Returns True for virtual La Marzocco / Acaia peripheral names that must never be bound."""
    clean = (name or "").strip().upper()
    return clean.startswith(VIRTUAL_SCALE_NAME_PREFIXES)


@dataclass(frozen=True)
class ScaleMeasurement:
    """Normalized live weight/timer/flow/battery sample produced by any scale driver."""

    grams: float
    timer_ms: int = 0
    battery_percent: int = 100
    flow_gps: float | None = 0.0
    standby_minutes: int | None = None
    buzzer_level: int | None = None
    flow_smoothing: bool | None = None


@dataclass(frozen=True)
class ScaleCapabilities:
    """Declarative hardware/protocol capabilities exposed to the Web Portal and Home Assistant."""

    tare: bool = True
    timer: bool = True
    power_off: bool = False
    buzzer: bool = False
    standby_minutes: bool = False
    flow_smoothing: bool = False
    modes: bool = False
    auto_compatible_mode: bool = False
    fast_startup: bool = False
    touch_guard: bool = False
    ultra_settings: bool = False
    firmware_check: bool = False
    ready_chime: bool = False
    tap_chime: bool = False
    auto_shutdown_on_standby: bool = False
    native_flow: bool = False
    native_timer: bool = False
    release_for_app: bool = True

    def to_dict(self) -> dict[str, bool]:
        return {k: bool(v) for k, v in asdict(self).items()}


@dataclass(frozen=True)
class ScaleDriver:
    """Registry entry describing a supported physical BLE scale backend."""

    scale_type: str
    display_name: str
    default_label: str
    capabilities: ScaleCapabilities
    client_cls: type[BaseScaleClient]
    matches_advertisement: Callable[[BLEDevice, AdvertisementData, Optional[str]], bool]


class ScaleFlowEstimator:
    """Least-squares flow-rate estimator (g/s) for scales that do not report flow natively."""

    def __init__(
        self,
        window_sec: float = 0.8,
        min_samples: int = 3,
        reset_jump_g: float = 5.0,
    ) -> None:
        self._window_sec = float(window_sec)
        self._min_samples = max(2, int(min_samples))
        self._reset_jump_g = float(reset_jump_g)
        self._samples: deque[tuple[float, float]] = deque()

    def reset(self) -> None:
        self._samples.clear()

    def feed(self, now: float, grams: float) -> float:
        if self._samples and abs(grams - self._samples[-1][1]) > self._reset_jump_g:
            self._samples.clear()
        self._samples.append((now, grams))
        while self._samples and (now - self._samples[0][0]) > self._window_sec:
            self._samples.popleft()
        n = len(self._samples)
        if n < self._min_samples:
            return 0.0
        mean_t = sum(t for t, _ in self._samples) / n
        mean_g = sum(g for _, g in self._samples) / n
        var_t = sum((t - mean_t) ** 2 for t, _ in self._samples)
        if var_t <= 0.0:
            return 0.0
        cov = sum((t - mean_t) * (g - mean_g) for t, g in self._samples)
        return cov / var_t


class BaseScaleClient:
    """Generic auto-reconnecting BLE Central client shared by all physical scale drivers."""

    SCALE_TYPE: str = "generic"
    DISPLAY_NAME: str = "Scale"
    SCALE_LABEL: str = "BLE Scale"
    CAPABILITIES: ScaleCapabilities = ScaleCapabilities()

    def __init__(
        self,
        session: BridgeSession,
        adapter: str = "hci0",
        pinned_mac: Optional[str] = None,
        state_file: Optional[Path] = None,
        on_battery_changed: Optional[Callable[[int], None]] = None,
        hci_monitor: Optional[Any] = None,
        scan_types: Optional[Sequence[str]] = None,
    ) -> None:
        self._session = session
        self._adapter = adapter
        self._pinned_mac = pinned_mac.strip().upper() if pinned_mac else None
        self._state_file = state_file
        self.on_battery_changed: Optional[Callable[[int], None]] = on_battery_changed
        self._hci_monitor = hci_monitor
        self._scan_types: tuple[str, ...] = tuple(scan_types or (self.SCALE_TYPE,))
        self._scan_seen_types: dict[str, str] = {}
        self.on_scale_type_changed: Optional[Callable[[str], None]] = None
        self.on_firmware_updated: Optional[Callable[[Optional[str], Optional[int], Optional[str]], None]] = None
        self.on_live_update: Optional[Callable[[], None]] = None

        saved_mac, saved_name = self._load_saved_scale()
        if is_virtual_bridge_name(saved_name):
            log.info("Ignoring previously auto-bound virtual scale '%s' (%s)", saved_name, saved_mac)
            saved_mac, saved_name = None, None
            self._save_scale(None, None)
        self._bound_mac: Optional[str] = self._pinned_mac or saved_mac
        self._bound_name: Optional[str] = saved_name
        self._persisted_battery: Optional[int] = self._load_saved_battery() if self._bound_mac else None
        if self._persisted_battery is not None:
            self._session.set_battery_percent(self._persisted_battery)

        self._client: Optional[BleakClient] = None
        self._stale_guard = bluez_recovery.StaleDiscoveryGuard()
        self._cmd_queue: asyncio.Queue[tuple[str, bytes, float]] = asyncio.Queue(maxsize=16)
        self._running = False
        self._scanning = False
        self._scan_paused_until = 0.0
        self._released_until = 0.0
        self._scan_lock = asyncio.Lock()
        self._loop_task: Optional[asyncio.Task] = None
        self._writer_task: Optional[asyncio.Task] = None
        self._last_scale_timer_ms: Optional[int] = None
        self._scale_timer_advanced_at: float = 0.0
        self._last_tare_tx_at: float = 0.0
        self._last_tare_written_at: float = 0.0
        self._last_timer_start_tx_at: float = 0.0
        self._last_write_at: float = 0.0
        self._scan_misses: int = 0
        self._last_direct_connect_at: float = 0.0
        self._prefer_direct_reconnect: bool = False
        self._last_scan_total: int = 0
        self._last_rssi: Optional[int] = None
        self._unexpected_drop_at: Optional[float] = None
        self._reconnect_attempt_num: int = 0
        self._scan_pause_logged_until: float = 0.0
        self._shutdown_requested_at: float = 0.0

    # ---- properties & lifecycle -----------------------------------------------------------

    @property
    def bound_mac(self) -> Optional[str]:
        return self._bound_mac

    @property
    def bound_name(self) -> Optional[str]:
        return self._bound_name

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    @property
    def is_scanning(self) -> bool:
        return self._scanning

    def start(self) -> None:
        self._running = True
        self._loop_task = asyncio.create_task(self._connection_loop(), name=f"{self.SCALE_TYPE}-loop")
        self._writer_task = asyncio.create_task(self._writer_loop(), name=f"{self.SCALE_TYPE}-writer")

    async def stop(self) -> None:
        self._running = False
        for task in (self._loop_task, self._writer_task):
            if task and not task.done():
                task.cancel()
        await self._disconnect_quietly()
        self._session.mark_bookoo_disconnected()

    # ---- subclass hooks (override in concrete scale drivers) ------------------------------

    def _scanner_cls(self) -> Any:
        return BleakScanner

    def matches_advertisement(
        self,
        device: BLEDevice,
        adv: AdvertisementData,
        bound_mac: Optional[str] = None,
    ) -> bool:
        """Default bound-MAC match excluding virtual Acaia/LM bridge peripherals."""
        if is_virtual_bridge_name(adv.local_name or device.name):
            return False
        if bound_mac:
            return (device.address or "").upper() == bound_mac.upper()
        return False

    def _encode_tare(self) -> Optional[bytes]:
        return None

    def _encode_tare_and_start(self) -> Optional[bytes]:
        return None

    def _encode_timer(self, action: acaia.TimerAction) -> Optional[bytes]:
        return None

    def _should_skip_queued_command(self, label: str) -> bool:
        return False

    async def _write_command(self, client: BleakClient, label: str, payload: bytes) -> None:
        raise NotImplementedError

    def _on_command_written(self, label: str, payload: bytes, written_at: float) -> None:
        self._last_write_at = written_at
        if label in ("TARE", "AUTO_TARE"):
            self._last_tare_written_at = written_at

    def _enqueue_ready_chime(self, beeps: int) -> bool:
        return False

    def _enqueue_tap_chime(self, beeps: int) -> bool:
        return False

    async def _connect_and_stream_once(self, device: BLEDevice | str, *, direct: bool = False) -> None:
        raise NotImplementedError

    # ---- core commands (shared debouncing & pacing) ---------------------------------------

    async def send_tare(self, force: bool = False, now: Optional[float] = None) -> bool:
        payload = self._encode_tare()
        if payload is None:
            return False
        ts = time.monotonic() if now is None else now
        if not force and self._last_tare_tx_at > 0.0:
            elapsed = ts - self._last_tare_tx_at
            if 0.0 <= elapsed < TARE_DEBOUNCE_SEC:
                log.debug("Debouncing duplicate %s TARE (%.0fms since last)", self.DISPLAY_NAME, elapsed * 1000.0)
                return True
        queued = self._enqueue("TARE", payload, 0.0)
        if queued:
            self._last_tare_tx_at = ts
        return queued

    async def send_tare_and_start(self) -> bool:
        combined = self._encode_tare_and_start()
        if combined is not None:
            return self._enqueue("TARE_START", combined, 0.0)
        tare_pl = self._encode_tare()
        start_pl = self._encode_timer(acaia.TimerAction.START)
        if tare_pl is None:
            return False
        ok = self._enqueue("TARE", tare_pl, 0.0)
        if ok and start_pl is not None:
            self._enqueue("TIMER_START", start_pl, 0.0)
        return ok

    def _observe_scale_timer(self, timer_ms: int, now: Optional[float] = None) -> None:
        ts = time.monotonic() if now is None else now
        if self._last_scale_timer_ms is not None:
            delta = (timer_ms - self._last_scale_timer_ms) & 0xFFFFFF
            if 0 < delta < 0x800000:
                self._scale_timer_advanced_at = ts
        self._last_scale_timer_ms = timer_ms

    def _is_scale_timer_ticking(self, now: Optional[float] = None) -> bool:
        ts = time.monotonic() if now is None else now
        return self._scale_timer_advanced_at > 0.0 and 0.0 <= (ts - self._scale_timer_advanced_at) <= 0.45

    async def send_timer(
        self,
        action: acaia.TimerAction,
        reset_before_start: bool = False,
        now: Optional[float] = None,
    ) -> None:
        start_pl = self._encode_timer(acaia.TimerAction.START)
        stop_pl = self._encode_timer(acaia.TimerAction.STOP)
        reset_pl = self._encode_timer(acaia.TimerAction.RESET)
        ts = time.monotonic() if now is None else now
        ticking = self._is_scale_timer_ticking(now=ts)
        if action == acaia.TimerAction.START:
            if start_pl is None:
                return
            if self._last_timer_start_tx_at > 0.0:
                elapsed = ts - self._last_timer_start_tx_at
                if 0.0 <= elapsed < TIMER_START_DEBOUNCE_SEC:
                    log.debug("Debouncing duplicate %s TIMER_START (%.0fms since last)", self.DISPLAY_NAME, elapsed * 1000.0)
                    return
            initial_delay = 0.0
            if self._last_tare_tx_at > 0.0:
                since_tare = ts - self._last_tare_tx_at
                if 0.0 <= since_tare < POST_TARE_QUIET_SEC:
                    initial_delay = round(POST_TARE_QUIET_SEC - since_tare, 3)
            if ticking and stop_pl is not None and reset_pl is not None:
                queued = self._enqueue("TIMER_STOP", stop_pl, initial_delay)
                self._enqueue("TIMER_RESET", reset_pl, 0.08)
                self._enqueue("TIMER_START", start_pl, 0.08)
                self._scale_timer_advanced_at = 0.0
            elif reset_before_start and reset_pl is not None:
                queued = self._enqueue("TIMER_RESET", reset_pl, initial_delay)
                self._enqueue("TIMER_START", start_pl, 0.08)
            else:
                queued = self._enqueue("TIMER_START", start_pl, initial_delay)
            if queued:
                self._last_timer_start_tx_at = ts
        elif action == acaia.TimerAction.STOP:
            if stop_pl is not None:
                self._enqueue("TIMER_STOP", stop_pl, 0.0)
            self._scale_timer_advanced_at = 0.0
            self._last_timer_start_tx_at = 0.0
        elif action == acaia.TimerAction.RESET:
            if ticking and stop_pl is not None and reset_pl is not None:
                self._enqueue("TIMER_STOP", stop_pl, 0.0)
                self._enqueue("TIMER_RESET", reset_pl, 0.08)
            elif reset_pl is not None:
                self._enqueue("TIMER_RESET", reset_pl, 0.0)
            self._scale_timer_advanced_at = 0.0
            self._last_timer_start_tx_at = 0.0

    # ---- optional scale-specific controls (safe defaults for drivers without them) --------

    async def send_beep_level(self, level: int) -> bool:
        return False

    async def send_auto_off_minutes(self, minutes: int) -> bool:
        return False

    async def send_flow_smoothing(self, enabled: bool) -> bool:
        return False

    async def send_fast_startup(self, enabled: bool) -> bool:
        return False

    async def send_touch_guard(self, enabled: bool) -> bool:
        return False

    async def send_shutdown(self) -> bool:
        return False

    async def send_reset_standby(self) -> bool:
        return False

    async def request_mode_config(self) -> bool:
        return False

    async def send_switch_mode(self, mode: int, submode: int | None = None) -> bool:
        return False

    async def send_mode_visibility(self, arg1: int, arg2: int = 0) -> bool:
        return False

    async def set_mode_enabled(self, mode: int, enabled: bool) -> bool:
        return False

    async def ensure_compatible_mode(self) -> bool:
        return False

    async def send_ultra_weight_limit(self, code: int) -> bool:
        return False

    async def send_ultra_body_color(self, code: int) -> bool:
        return False

    async def send_ultra_auto_stop(self, condition: int, target_mode: int = 1) -> bool:
        return False

    # ---- release window, scan & bind ------------------------------------------------------

    def is_released(self, now: Optional[float] = None) -> bool:
        ts = time.monotonic() if now is None else now
        return self._released_until > ts

    def release_remaining_sec(self, now: Optional[float] = None) -> int:
        ts = time.monotonic() if now is None else now
        rem = self._released_until - ts
        return int(rem) if rem > 0 else 0

    async def release_scale(
        self,
        duration_sec: float = DEFAULT_RELEASE_SEC,
        now: Optional[float] = None,
    ) -> int:
        """Disconnects the scale and pauses auto-reconnect so the official mobile app can connect."""
        ts = time.monotonic() if now is None else now
        dur = max(10.0, min(MAX_RELEASE_SEC, float(duration_sec)))
        self._released_until = ts + dur
        log.info("Released %s scale for %ds (official app / firmware update window)", self.DISPLAY_NAME, int(dur))
        await self._disconnect_quietly()
        self._session.mark_bookoo_disconnected()
        if self.on_live_update is not None:
            self.on_live_update()
        return self.release_remaining_sec(now=ts)

    async def resume_scale(self) -> None:
        """Cancels an active release pause and resumes scale auto-reconnect immediately."""
        if self.is_released():
            log.info("Resumed %s auto-reconnect (release window cancelled)", self.DISPLAY_NAME)
        self._released_until = 0.0

    async def scan_nearby(self, timeout: float = 5.0) -> list[dict[str, object]]:
        """On-demand discovery scan for the Web Portal across all enabled scale drivers."""
        from . import scale_registry

        scanner_cls = self._scanner_cls()
        async with self._scan_lock:
            self._scanning = True
            try:
                found = await scanner_cls.discover(
                    timeout=timeout,
                    return_adv=True,
                    adapter=self._adapter,
                )
            finally:
                self._scanning = False

        scales: list[dict[str, object]] = []
        for device, adv in found.values():
            driver = scale_registry.detect_advertisement_driver(device, adv, allowed_types=self._scan_types)
            if driver is None:
                continue
            address = (device.address or "").upper()
            self._scan_seen_types[address] = driver.scale_type
            scales.append(
                {
                    "name": adv.local_name or device.name or driver.default_label,
                    "address": address,
                    "rssi": adv.rssi if adv.rssi is not None else -100,
                    "type": driver.scale_type,
                    "display_name": driver.display_name,
                }
            )
        scales.sort(key=lambda item: int(item["rssi"]), reverse=True)
        return scales

    async def bind_scale(self, address: str, name: str = "", scale_type: Optional[str] = None) -> None:
        clean_mac = address.strip().upper()
        clean_name = name.strip() or self.SCALE_LABEL
        resolved_type = (scale_type or "").strip().lower() or self._scan_seen_types.get(clean_mac, self.SCALE_TYPE)
        changed = clean_mac != self._bound_mac
        self._bound_mac = clean_mac
        self._bound_name = clean_name
        self._released_until = 0.0
        self._save_scale(clean_mac, clean_name, resolved_type)
        log.info("Bound %s scale via portal: %s (%s)", resolved_type, clean_name, clean_mac)
        if changed:
            self._persisted_battery = None
            self._save_battery(None)
            self._session.reset_battery_percent()
            await self._disconnect_quietly()
        if resolved_type != self.SCALE_TYPE and self.on_scale_type_changed is not None:
            log.info("Bound scale is type '%s' (active backend '%s'); switching backend", resolved_type, self.SCALE_TYPE)
            self.on_scale_type_changed(resolved_type)

    async def forget_scale(self) -> None:
        self._bound_mac = None
        self._bound_name = None
        self._released_until = 0.0
        self._persisted_battery = None
        self._save_scale(None, None)
        self._session.reset_battery_percent()
        log.info("Cleared bound %s scale — use Scan in portal to pair", self.DISPLAY_NAME)
        await self._disconnect_quietly()

    # ---- command queue & writer loop ------------------------------------------------------

    def _enqueue(self, label: str, payload: bytes, delay_sec: float) -> bool:
        if self._client is None or not self._client.is_connected:
            log.debug("Skipping %s %s (scale offline)", self.DISPLAY_NAME, label)
            return False
        if self._cmd_queue.full():
            try:
                self._cmd_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self._cmd_queue.put_nowait((label, payload, delay_sec))
        return True

    async def _writer_loop(self) -> None:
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
            if self._should_skip_queued_command(label):
                continue
            client = self._client
            if client is None or not client.is_connected:
                continue
            try:
                await self._write_command(client, label, payload)
                written_at = time.monotonic()
                self._on_command_written(label, payload, written_at)
            except Exception as exc:
                log.warning("%s TX %s failed: %s", self.DISPLAY_NAME, label, exc)

    # ---- discovery, reconnect & BlueZ stale-link recovery ---------------------------------

    def pause_scanning(self, seconds: float = 20.0) -> None:
        """Briefly pauses background scale discovery scans so the Pi radio stays on LM advertising."""
        if self.is_connected:
            return
        self._scan_paused_until = max(self._scan_paused_until, time.monotonic() + max(0.0, seconds))
        log.debug("Paused %s background scanning for %.0fs", self.DISPLAY_NAME, seconds)

    def _in_hot_reconnect_window(self, now: Optional[float] = None) -> bool:
        if self._unexpected_drop_at is None:
            return False
        ts = time.monotonic() if now is None else now
        return 0.0 <= (ts - self._unexpected_drop_at) <= HOT_RECONNECT_LOG_WINDOW_SEC

    def _should_try_direct_connect(self, now: Optional[float] = None) -> bool:
        if not self._bound_mac:
            return False
        if self._prefer_direct_reconnect:
            return True
        ts = time.monotonic() if now is None else now
        return (
            self._scan_misses >= DIRECT_CONNECT_AFTER_MISSES
            and (self._last_direct_connect_at == 0.0 or (ts - self._last_direct_connect_at) >= DIRECT_CONNECT_BACKOFF_SEC)
        )

    def _is_intentional_poweroff(
        self, hci_reason_code: Optional[int], now: Optional[float] = None
    ) -> bool:
        """Returns True when the disconnect was caused by scale power-off (HCI 0x15 or our shutdown cmd)."""
        if hci_reason_code == 0x15:
            return True
        ts = time.monotonic() if now is None else now
        return self._shutdown_requested_at > 0.0 and 0.0 <= (ts - self._shutdown_requested_at) <= SHUTDOWN_GRACE_SEC

    async def _discover_once(self) -> Optional[BLEDevice]:
        """Event-driven BLE discovery: returns immediately the millisecond the bound scale advertises."""
        if not self._bound_mac:
            return None
        found_evt = asyncio.Event()
        matched_device: Optional[BLEDevice] = None
        matched_rssi: Optional[int] = None
        seen_addrs: set[str] = set()

        def _on_detect(device: BLEDevice, adv: AdvertisementData) -> None:
            nonlocal matched_device, matched_rssi
            if device.address:
                seen_addrs.add(device.address.upper())
            if matched_device is None and self.matches_advertisement(device, adv, self._bound_mac):
                matched_device = device
                matched_rssi = adv.rssi if adv.rssi is not None else -100
                found_evt.set()

        scanner_cls = self._scanner_cls()
        async with self._scan_lock:
            self._scanning = True
            try:
                async with scanner_cls(detection_callback=_on_detect, adapter=self._adapter):
                    try:
                        await asyncio.wait_for(found_evt.wait(), timeout=SCAN_WINDOW_SEC)
                    except asyncio.TimeoutError:
                        pass
            finally:
                self._scanning = False
        self._last_scan_total = len(seen_addrs)
        if matched_device is not None:
            self._last_rssi = matched_rssi
        return matched_device

    def _handle_measurement(self, m: ScaleMeasurement) -> bool:
        """Processes a normalized scale measurement, persisting battery and returning 1st-drop trigger."""
        self._observe_scale_timer(m.timer_ms)
        prev_batt = self._session.battery_percent
        triggered_first_drop = self._session.update_bookoo_measurement(m)
        new_batt = self._session.battery_percent
        if new_batt != self._persisted_battery:
            self._persisted_battery = new_batt
            self._save_battery(new_batt)
        if new_batt != prev_batt and self.on_battery_changed is not None:
            self.on_battery_changed(new_batt)
        chime_beeps = self._session.consume_ready_chime()
        if chime_beeps > 0:
            self._enqueue_ready_chime(chime_beeps)
        tap_chime_beeps = self._session.consume_tap_chime()
        if tap_chime_beeps > 0:
            self._enqueue_tap_chime(tap_chime_beeps)
        if self._session.consume_auto_tare():
            tare_pl = self._encode_tare()
            if tare_pl is not None and self._enqueue("AUTO_TARE", tare_pl, 0.0):
                self._last_tare_tx_at = time.monotonic()
        if self.on_live_update is not None:
            self.on_live_update()
        return triggered_first_drop

    async def _connect_and_stream(self, device: BLEDevice | str, *, direct: bool = False) -> None:
        """One connect/stream cycle, guarded against BlueZ's stale Connected state (bluez_recovery.py)."""
        addr = device.address if isinstance(device, BLEDevice) else str(device)
        live = self._client
        if live is None or not live.is_connected:
            try:
                await bluez_recovery.clear_stale_connection(self._adapter, addr)
            except Exception as exc:
                log.warning("BlueZ stale-connection check for %s failed: %s: %s", addr, type(exc).__name__, exc)
        try:
            await self._connect_and_stream_once(device, direct=direct)
        except Exception as exc:
            try:
                await self._stale_guard.on_error(exc, self._adapter, addr)
            except Exception as cleanup_exc:
                log.warning("BlueZ recovery for %s failed: %s: %s", addr, type(cleanup_exc).__name__, cleanup_exc)
            raise
        else:
            self._stale_guard.reset()
        finally:
            self._client = None

    async def _connection_loop(self) -> None:
        log.info(
            "%s listener active (%s)",
            self.DISPLAY_NAME,
            f"bound={self._bound_mac}" if self._bound_mac else "manual pairing — waiting for portal selection",
        )
        while self._running:
            try:
                if not self._bound_mac:
                    await asyncio.sleep(0.5)
                    continue

                pause_until = max(self._scan_paused_until, self._released_until)
                pause_rem = pause_until - time.monotonic()
                if pause_rem > 0:
                    if self._in_hot_reconnect_window() and pause_until > self._scan_pause_logged_until + 0.1:
                        self._scan_pause_logged_until = pause_until
                        why = "released" if self._released_until >= self._scan_paused_until else "scan_paused"
                        log.info(
                            "%s reconnect waiting %.1fs (%s) before scanning for %s",
                            self.DISPLAY_NAME,
                            pause_rem,
                            why,
                            self._bound_mac,
                        )
                    await asyncio.sleep(min(pause_rem, 1.0))
                    continue

                device = await self._discover_once()
                if device is None:
                    self._scan_misses += 1
                    now = time.monotonic()
                    hot = self._in_hot_reconnect_window(now)
                    will_direct = self._should_try_direct_connect(now)
                    if hot:
                        self._reconnect_attempt_num += 1
                        elapsed = now - (self._unexpected_drop_at or now)
                        log.info(
                            "%s reconnect #%d (+%.1fs): not in %.0fs BLE scan (%d nearby BLE device(s)) — %s",
                            self.DISPLAY_NAME,
                            self._reconnect_attempt_num,
                            elapsed,
                            SCAN_WINDOW_SEC,
                            self._last_scan_total,
                            "trying direct connect" if will_direct else f"retrying scan in {SCAN_PAUSE_SEC:.0f}s",
                        )
                    if will_direct:
                        self._prefer_direct_reconnect = False
                        self._last_direct_connect_at = now
                        try:
                            await self._connect_and_stream(self._bound_mac, direct=True)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            if hot:
                                log.info(
                                    "%s direct-connect fallback (%s) failed: %s: %s",
                                    self.DISPLAY_NAME,
                                    self._bound_mac,
                                    type(exc).__name__,
                                    exc,
                                )
                            else:
                                log.debug(
                                    "%s direct-connect fallback (%s) did not connect: %s",
                                    self.DISPLAY_NAME,
                                    self._bound_mac,
                                    exc,
                                )
                    else:
                        await asyncio.sleep(SCAN_PAUSE_SEC)
                    continue

                self._scan_misses = 0
                self._prefer_direct_reconnect = False
                await self._connect_and_stream(device, direct=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("%s connection cycle error (%s): %s: %s", self.DISPLAY_NAME, self._bound_mac, type(exc).__name__, exc)
            finally:
                self._session.mark_bookoo_disconnected()

            if self._running:
                await asyncio.sleep(RECONNECT_DELAY_SEC)

    async def _disconnect_quietly(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass

    # ---- state.json persistence -----------------------------------------------------------

    def _load_saved_scale(self) -> tuple[Optional[str], Optional[str]]:
        if not self._state_file or not self._state_file.exists():
            return None, None
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            mac = str(data.get("bookoo_mac") or "").strip().upper() or None
            name = str(data.get("bookoo_name") or "").strip() or None
            return mac, name
        except Exception:
            return None, None

    def _load_saved_battery(self) -> Optional[int]:
        if not self._state_file or not self._state_file.exists():
            return None
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            raw = data.get("last_battery_percent")
            if raw is None or isinstance(raw, bool):
                return None
            val = int(raw)
            return val if 0 <= val <= 100 else None
        except Exception:
            return None

    def _save_battery(self, percent: Optional[int]) -> None:
        if not self._state_file:
            return
        try:
            existing: dict[str, object] = {}
            if self._state_file.exists():
                existing = json.loads(self._state_file.read_text(encoding="utf-8"))
            if percent is not None:
                existing["last_battery_percent"] = max(0, min(100, int(percent)))
            else:
                existing.pop("last_battery_percent", None)
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        except Exception as exc:
            log.debug("Could not persist last scale battery to %s: %s", self._state_file, exc)

    def _save_scale(self, mac: Optional[str], name: Optional[str], scale_type: Optional[str] = None) -> None:
        if not self._state_file:
            return
        try:
            existing: dict[str, object] = {}
            if self._state_file.exists():
                existing = json.loads(self._state_file.read_text(encoding="utf-8"))
            if mac:
                existing["bookoo_mac"] = mac
                existing["bookoo_name"] = name or self.DISPLAY_NAME
                existing["scale_type"] = scale_type or self.SCALE_TYPE
            else:
                existing.pop("bookoo_mac", None)
                existing.pop("bookoo_name", None)
                existing.pop("scale_type", None)
                existing.pop("last_battery_percent", None)
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        except Exception as exc:
            log.debug("Could not persist bound scale MAC to %s: %s", self._state_file, exc)
