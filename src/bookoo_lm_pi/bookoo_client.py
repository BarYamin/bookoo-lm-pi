"""Radio-friendly BLE Central client for physical BOOKOO Mini / Ultra scales."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from . import acaia_protocol as acaia
from . import bluez_recovery
from . import bookoo_protocol as bookoo
from . import felicita_protocol as felicita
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
STANDBY_KEEPALIVE_INTERVAL_SEC = 60.0
TARE_DEBOUNCE_SEC = 1.8
TIMER_START_DEBOUNCE_SEC = 2.0
MIN_WRITE_SPACING_SEC = 0.08
POST_TARE_QUIET_SEC = 0.45
READY_CHIME_GAP_SEC = 0.25
DEFAULT_RELEASE_SEC = 300.0
MAX_RELEASE_SEC = 1800.0


def is_bookoo_advertisement(
    device: BLEDevice,
    adv: AdvertisementData,
    bound_mac: Optional[str] = None,
) -> bool:
    """Returns True if the BLE scan result matches the bound MAC or a real BOOKOO scale."""
    name = (adv.local_name or device.name or "").strip().upper()
    # Never bind to virtual La Marzocco / Acaia bridge peripherals (e.g. LMZ-BOOKOO on another phone)
    if name.startswith(("LMZ-", "LUNAR-", "ACAIA")):
        return False

    addr = (device.address or "").upper()
    if bound_mac:
        return addr == bound_mac.upper()

    uuids = [u.lower() for u in (adv.service_uuids or [])]
    if bookoo.SERVICE_UUID in uuids:
        return True
    return name.startswith(("BOOKOO", "THEMIS", "BK-"))


def scale_type_of_advertisement(device: BLEDevice, adv: AdvertisementData) -> Optional[str]:
    """Supported scale type of an (unbound) scan result: "bookoo", "felicita" or None."""
    if is_bookoo_advertisement(device, adv):
        return "bookoo"
    if felicita.is_felicita_advertisement(device, adv):
        return "felicita"
    return None


class BookooBleClient:
    """Always-on auto-reconnecting BOOKOO Mini/Ultra client designed for Pi Zero 2 W."""

    SCALE_TYPE = "bookoo"  # backend this client speaks; subclasses for other scales override it
    SCALE_LABEL = "BOOKOO Scale"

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
        # Scale types the portal scan lists. A bind to another type than SCALE_TYPE calls
        # on_scale_type_changed(new_type) so the daemon can restart with the matching backend.
        self._scan_types: tuple[str, ...] = tuple(scan_types or (self.SCALE_TYPE,))
        self._scan_seen_types: dict[str, str] = {}
        self.on_scale_type_changed: Optional[Callable[[str], None]] = None
        self._session = session
        self._adapter = adapter
        self._pinned_mac = pinned_mac.strip().upper() if pinned_mac else None
        self._state_file = state_file
        self.on_battery_changed: Optional[Callable[[int], None]] = on_battery_changed
        self._hci_monitor = hci_monitor
        saved_mac, saved_name = self._load_saved_scale()
        if saved_name and saved_name.strip().upper().startswith(("LMZ-", "LUNAR-", "ACAIA")):
            log.info("Ignoring previously auto-bound virtual scale '%s' (%s)", saved_name, saved_mac)
            saved_mac, saved_name = None, None
            self._save_scale(None, None)
        self._bound_mac: Optional[str] = self._pinned_mac or saved_mac
        self._bound_name: Optional[str] = saved_name
        self._persisted_battery: Optional[int] = self._load_saved_battery() if self._bound_mac else None
        if self._persisted_battery is not None:
            self._session.set_battery_percent(self._persisted_battery)

        self._parser = bookoo.BookooStreamParser(
            on_non_weight_frame=lambda frame: self._handle_cmd_notify(frame, source="0xFF11")
        )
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
        self._auto_mode_attempts: int = 0
        self._ultra_feature_probed: bool = False
        self._sn_probed: bool = False
        self._fast_startup_probed: bool = False
        self._scan_misses: int = 0
        self._last_direct_connect_at: float = 0.0
        self._prefer_direct_reconnect: bool = False
        self._last_scan_total: int = 0
        self._last_rssi: Optional[int] = None
        self._unexpected_drop_at: Optional[float] = None
        self._reconnect_attempt_num: int = 0
        self._scan_pause_logged_until: float = 0.0
        self._shutdown_requested_at: float = 0.0
        self._last_standby_keepalive_at: float = 0.0
        self._mode_info_seq: int = 0
        self._mode_poll_after_seq: int = -1
        self.on_firmware_updated: Optional[Callable[[Optional[str], Optional[int], Optional[str]], None]] = None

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
        self._loop_task = asyncio.create_task(self._connection_loop(), name="bookoo-loop")
        self._writer_task = asyncio.create_task(self._writer_loop(), name="bookoo-writer")

    async def stop(self) -> None:
        self._running = False
        for task in (self._loop_task, self._writer_task):
            if task and not task.done():
                task.cancel()
        await self._disconnect_quietly()
        self._session.mark_bookoo_disconnected()

    async def send_tare(self, force: bool = False, now: Optional[float] = None) -> bool:
        ts = time.monotonic() if now is None else now
        if not force and self._last_tare_tx_at > 0.0:
            elapsed = ts - self._last_tare_tx_at
            if 0.0 <= elapsed < TARE_DEBOUNCE_SEC:
                log.debug("Debouncing duplicate BOOKOO TARE (%.0fms since last)", elapsed * 1000.0)
                return True
        queued = self._enqueue("TARE", bookoo.cmd_tare(), 0.0)
        if queued:
            self._last_tare_tx_at = ts
        return queued

    async def send_tare_and_start(self) -> bool:
        return self._enqueue("TARE_START", bookoo.cmd_tare_and_start(), 0.0)

    def _max_beep_level(self) -> int:
        if self._session.bookoo_model == "ultra" and (self._session.bookoo_firmware_raw or 0) >= 400:
            return 3
        return 5

    async def send_beep_level(self, level: int) -> bool:
        clamped = max(0, min(self._max_beep_level(), int(level)))
        return self._enqueue(f"BEEP({clamped})", bookoo.cmd_beep_level(clamped), 0.0)

    def _enqueue_ready_chime(self, beeps: int) -> bool:
        lvl = self._session.buzzer_level
        if beeps <= 0 or lvl is None or lvl <= 0:
            return False
        clamped_lvl = max(1, min(self._max_beep_level(), int(lvl)))
        clamped_beeps = max(1, min(3, int(beeps)))
        mode_label = (self._session.ready_mode or "bbw").upper()
        ok = False
        for i in range(clamped_beeps):
            delay = 0.0 if i == 0 else READY_CHIME_GAP_SEC
            queued = self._enqueue(
                f"READY_CHIME({mode_label} {i + 1}/{clamped_beeps},vol={clamped_lvl})",
                bookoo.cmd_beep_level(clamped_lvl),
                delay,
            )
            ok = ok or queued
        if ok:
            log.info(
                "Ready chime (%s): %d beep(s) at BOOKOO volume %d",
                mode_label,
                clamped_beeps,
                clamped_lvl,
            )
        return ok

    def _enqueue_tap_chime(self, beeps: int) -> bool:
        lvl = self._session.buzzer_level
        if beeps <= 0 or lvl is None or lvl <= 0:
            return False
        clamped_lvl = max(1, min(self._max_beep_level(), int(lvl)))
        clamped_beeps = max(1, min(3, int(beeps)))
        ok = False
        for i in range(clamped_beeps):
            delay = 0.0 if i == 0 else 0.22
            queued = self._enqueue(
                f"TAP_CHIME(TRIPLE_TAP {i + 1}/{clamped_beeps},vol={clamped_lvl})",
                bookoo.cmd_beep_level(clamped_lvl),
                delay,
            )
            ok = ok or queued
        if ok:
            log.info(
                "Tap gesture chime: %d beep(s) at BOOKOO volume %d",
                clamped_beeps,
                clamped_lvl,
            )
        return ok

    async def send_auto_off_minutes(self, minutes: int) -> bool:
        clamped = max(5, min(30, int(minutes)))
        return self._enqueue(f"AUTO_OFF({clamped}m)", bookoo.cmd_auto_off_minutes(clamped), 0.0)

    async def send_flow_smoothing(self, enabled: bool) -> bool:
        flag = bool(enabled)
        return self._enqueue(
            f"SMOOTHING({'ON' if flag else 'OFF'})",
            bookoo.cmd_flow_smoothing(flag),
            0.0,
        )

    async def send_fast_startup(self, enabled: bool) -> bool:
        """Sets BOOKOO Mini v1.5.1+ power-on press mode (True=short press, False=long press)."""
        flag = bool(enabled)
        return self._enqueue(
            f"FAST_STARTUP({'SHORT' if flag else 'LONG'})",
            bookoo.cmd_set_fast_startup(flag),
            0.0,
        )

    async def send_shutdown(self) -> bool:
        self._shutdown_requested_at = time.monotonic()
        model = self._session.bookoo_model
        fw = self._session.bookoo_firmware_raw
        if model == "mini" and fw == 142:
            return self._enqueue("SHUTDOWN_V142(0x11)", bookoo.cmd_shutdown_legacy(), 0.0)
        if model == "ultra" or (model == "mini" and fw is not None and fw >= 143):
            return self._enqueue("SHUTDOWN(0x15)", bookoo.cmd_shutdown(), 0.0)
        # Firmware unknown: send v1.4.3+ (0x15) first, then v1.4.2 legacy (0x11) fallback
        ok = self._enqueue("SHUTDOWN(0x15)", bookoo.cmd_shutdown(), 0.0)
        if ok:
            self._enqueue("SHUTDOWN_V142(0x11)", bookoo.cmd_shutdown_legacy(), 0.08)
        return ok

    async def send_reset_standby(self) -> bool:
        model = self._session.bookoo_model
        fw = self._session.bookoo_firmware_raw
        if model == "mini" and fw == 142:
            return self._enqueue("RESET_STANDBY_V142(0x12)", bookoo.cmd_reset_standby_countdown_legacy(), 0.0)
        if model == "ultra" or (model == "mini" and fw is not None and fw >= 143):
            return self._enqueue("RESET_STANDBY(0x25)", bookoo.cmd_reset_standby_countdown(), 0.0)
        ok = self._enqueue("RESET_STANDBY(0x25)", bookoo.cmd_reset_standby_countdown(), 0.0)
        if ok:
            self._enqueue("RESET_STANDBY_V142(0x12)", bookoo.cmd_reset_standby_countdown_legacy(), 0.06)
        return ok

    async def request_mode_config(self) -> bool:
        """Read-only probe: requests firmware version (0x0A), mode config (0x0F), and Ultra feature info if Ultra."""
        ok_fw = self._enqueue("GET_FW_VERSION(0x0A)", bookoo.cmd_get_firmware_version(), 0.0)
        ok_mode = self._enqueue("GET_MODE_CONFIG(0x0F)", bookoo.cmd_get_mode_config(), 0.12)
        ok_extra = False
        if self._session.is_ultra_modern:
            ok_extra = self._enqueue("GET_ULTRA_FEATURE(0x14)", bookoo.cmd_get_ultra_feature_info(), 0.12)
        return ok_fw or ok_mode or ok_extra

    async def send_switch_mode(self, mode: int, submode: int | None = None) -> bool:
        """Sends 03 0A 0C <mode> <submode> and reads back 0x0F mode config."""
        m = max(0, min(255, int(mode)))
        if submode is None:
            sub = 1 if (self._session.is_ultra_modern and m in (1, 2)) else 0
        else:
            sub = max(0, min(255, int(submode)))
        ok = self._enqueue(f"SWITCH_MODE({m},{sub})", bookoo.cmd_switch_mode(m, sub), 0.0)
        if ok:
            self._enqueue("GET_MODE_CONFIG(0x0F)", bookoo.cmd_get_mode_config(), 0.25)
        return ok

    async def send_mode_visibility(self, arg1: int, arg2: int = 0) -> bool:
        """Low-level 03 0A 0E <arg1> <arg2> write followed by 0x0F read-back."""
        a1 = max(0, min(255, int(arg1)))
        a2 = max(0, min(255, int(arg2)))
        ok = self._enqueue(f"MODE_VISIBILITY(0x{a1:02X},0x{a2:02X})", bookoo.cmd_set_mode_visibility(a1, a2), 0.0)
        if ok:
            self._enqueue("GET_MODE_CONFIG(0x0F)", bookoo.cmd_get_mode_config(), 0.25)
        return ok

    async def set_mode_enabled(self, mode: int, enabled: bool) -> bool:
        """High-level mode visibility toggle (automatically uses Mini/Ultra-legacy vs Ultra-modern 0x0E format)."""
        m = max(0, min(7, int(mode)))
        flag = bool(enabled)
        cur_mask = self._session.bookoo_enabled_modes_mask
        bit = 1 << m
        if cur_mask is not None:
            new_mask = (cur_mask | bit) if flag else (cur_mask & ~bit)
            if new_mask == 0:
                raise ValueError("At least one scale mode must remain enabled")
        else:
            new_mask = bit if flag else 0x02
        if self._session.is_ultra_modern:
            ok = self._enqueue(
                f"MODE_MASK(0x{new_mask:02X})",
                bookoo.cmd_set_mode_visibility(new_mask, 0x00),
                0.0,
            )
        else:
            ok = self._enqueue(
                f"MODE_VISIBILITY(mode={m},en={int(flag)})",
                bookoo.cmd_set_mode_visibility(m, 1 if flag else 0),
                0.0,
            )
        if ok:
            self._enqueue("GET_MODE_CONFIG(0x0F)", bookoo.cmd_get_mode_config(), 0.25)
        return ok

    def _enqueue_compatible_mode_switch(self) -> bool:
        """Ensures Timing mode (0x01) is visible and active for BBW compatibility."""
        mask = self._session.bookoo_enabled_modes_mask
        delay = 0.0
        if mask is not None and (mask & 0x02) == 0:
            if self._session.is_ultra_modern:
                new_mask = mask | 0x02
                self._enqueue(
                    f"AUTO_GUARD_ENABLE_TIMING(mask=0x{new_mask:02X})",
                    bookoo.cmd_set_mode_visibility(new_mask, 0x00),
                    0.0,
                )
            else:
                self._enqueue(
                    "AUTO_GUARD_ENABLE_TIMING(mode=1,en=1)",
                    bookoo.cmd_set_mode_visibility(1, 1),
                    0.0,
                )
            delay = 0.2
        submode = 1 if self._session.is_ultra_modern else 0
        ok = self._enqueue(
            f"AUTO_GUARD_SWITCH_TIMING(1,{submode})",
            bookoo.cmd_switch_mode(1, submode),
            delay,
        )
        if ok:
            self._mode_poll_after_seq = self._mode_info_seq
            self._enqueue("AUTO_GUARD_GET_MODE(0x0F)", bookoo.cmd_get_mode_config(), 0.35)
        return ok

    async def ensure_compatible_mode(self) -> bool:
        """Enforces BBW-compatible Timing mode if connected, idle, and currently incompatible."""
        if (
            not self._session.auto_compatible_mode
            or self._session.valve_is_open
            or self._session.is_bbw_compatible_mode() is not False
        ):
            return False
        self._auto_mode_attempts = 0
        return self._maybe_enforce_compatible_mode()

    def _maybe_enforce_compatible_mode(self) -> bool:
        if (
            not self._session.auto_compatible_mode
            or self._session.valve_is_open
            or self._session.is_bbw_compatible_mode() is not False
            or self._auto_mode_attempts >= 2
        ):
            return False
        self._auto_mode_attempts += 1
        log.info(
            "BBW Auto-Guard: BOOKOO in incompatible mode (%s, id=%s) -> switching to Timing mode (attempt %d/2)",
            self._session.bookoo_current_mode_label or "unknown",
            self._session.bookoo_current_mode,
            self._auto_mode_attempts,
        )
        return self._enqueue_compatible_mode_switch()

    async def send_ultra_weight_limit(self, code: int) -> bool:
        c = 1 if int(code) == 1 else 2
        ok = self._enqueue(f"ULTRA_WEIGHT_LIMIT({c})", bookoo.cmd_set_ultra_weight_limit(c), 0.0)
        if ok and self._session.is_ultra_modern:
            self._enqueue("GET_ULTRA_FEATURE(0x14)", bookoo.cmd_get_ultra_feature_info(), 0.25)
        return ok

    async def send_ultra_body_color(self, code: int) -> bool:
        c = 1 if int(code) == 1 else 2
        ok = self._enqueue(f"ULTRA_BODY_COLOR({c})", bookoo.cmd_set_ultra_body_color(c), 0.0)
        if ok and self._session.is_ultra_modern:
            self._enqueue("GET_ULTRA_FEATURE(0x14)", bookoo.cmd_get_ultra_feature_info(), 0.25)
        return ok

    async def send_ultra_auto_stop(self, condition: int, target_mode: int = 1) -> bool:
        fw = self._session.bookoo_firmware_raw or 0
        if fw >= 400:
            m = 1 if int(target_mode) == 1 else 2
            c = max(0, min(2, int(condition)))
            ok = self._enqueue(
                f"ULTRA_AUTO_STOP(mode={m},cond={c})",
                bookoo.cmd_set_auto_stop_modern(m, c),
                0.0,
            )
        else:
            c = max(0, min(1, int(condition)))
            ok = self._enqueue(
                f"ULTRA_AUTO_STOP_LEGACY(cond={c})",
                bookoo.cmd_set_auto_stop_legacy(c),
                0.0,
            )
        if ok and self._session.is_ultra_modern:
            self._enqueue("GET_ULTRA_FEATURE(0x14)", bookoo.cmd_get_ultra_feature_info(), 0.25)
        return ok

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
        """Disconnects BOOKOO and pauses auto-reconnect so the official BOOKOO app can connect."""
        ts = time.monotonic() if now is None else now
        dur = max(10.0, min(MAX_RELEASE_SEC, float(duration_sec)))
        self._released_until = ts + dur
        log.info("Released BOOKOO scale for %ds (official app / firmware update window)", int(dur))
        await self._disconnect_quietly()
        self._session.mark_bookoo_disconnected()
        return self.release_remaining_sec(now=ts)

    async def resume_scale(self) -> None:
        """Cancels an active release pause and resumes BOOKOO auto-reconnect immediately."""
        if self.is_released():
            log.info("Resumed BOOKOO auto-reconnect (release window cancelled)")
        self._released_until = 0.0

    async def scan_nearby(self, timeout: float = 5.0) -> list[dict[str, object]]:
        """On-demand discovery scan for the Web Portal."""
        async with self._scan_lock:
            self._scanning = True
            try:
                found = await BleakScanner.discover(
                    timeout=timeout,
                    return_adv=True,
                    adapter=self._adapter,
                )
            finally:
                self._scanning = False

        scales: list[dict[str, object]] = []
        for device, adv in found.values():
            scale_type = scale_type_of_advertisement(device, adv)
            if scale_type is None or scale_type not in self._scan_types:
                continue
            address = (device.address or "").upper()
            self._scan_seen_types[address] = scale_type
            scales.append(
                {
                    "name": adv.local_name or device.name or ("BOOKOO Scale" if scale_type == "bookoo" else "Felicita Scale"),
                    "address": address,
                    "rssi": adv.rssi if adv.rssi is not None else -100,
                    "type": scale_type,
                }
            )
        scales.sort(key=lambda item: int(item["rssi"]), reverse=True)
        return scales

    async def bind_scale(self, address: str, name: str = "BOOKOO Scale") -> None:
        clean_mac = address.strip().upper()
        clean_name = name.strip() or self.SCALE_LABEL
        scale_type = self._scan_seen_types.get(clean_mac, self.SCALE_TYPE)
        changed = clean_mac != self._bound_mac
        self._bound_mac = clean_mac
        self._bound_name = clean_name
        self._released_until = 0.0
        self._save_scale(clean_mac, clean_name, scale_type)
        log.info("Bound %s scale via portal: %s (%s)", scale_type, clean_name, clean_mac)
        if changed:
            self._persisted_battery = None
            self._save_battery(None)
            self._session.reset_battery_percent()
            await self._disconnect_quietly()
        if scale_type != self.SCALE_TYPE and self.on_scale_type_changed is not None:
            log.info("Bound scale is a %s scale; restarting with the %s backend", scale_type, scale_type)
            self.on_scale_type_changed(scale_type)

    async def forget_scale(self) -> None:
        self._bound_mac = None
        self._bound_name = None
        self._released_until = 0.0
        self._persisted_battery = None
        self._save_scale(None, None)
        self._session.reset_battery_percent()
        log.info("Cleared bound BOOKOO scale — use Scan BOOKOO in portal to pair")
        await self._disconnect_quietly()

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
        ts = time.monotonic() if now is None else now
        ticking = self._is_scale_timer_ticking(now=ts)
        if action == acaia.TimerAction.START:
            if self._last_timer_start_tx_at > 0.0:
                elapsed = ts - self._last_timer_start_tx_at
                if 0.0 <= elapsed < TIMER_START_DEBOUNCE_SEC:
                    log.debug("Debouncing duplicate BOOKOO TIMER_START (%.0fms since last)", elapsed * 1000.0)
                    return
            initial_delay = 0.0
            if self._last_tare_tx_at > 0.0:
                since_tare = ts - self._last_tare_tx_at
                if 0.0 <= since_tare < POST_TARE_QUIET_SEC:
                    initial_delay = round(POST_TARE_QUIET_SEC - since_tare, 3)
            if ticking:
                queued = self._enqueue("TIMER_STOP", bookoo.cmd_timer_stop(), initial_delay)
                self._enqueue("TIMER_RESET", bookoo.cmd_timer_reset(), 0.08)
                self._enqueue("TIMER_START", bookoo.cmd_timer_start(), 0.08)
                self._scale_timer_advanced_at = 0.0
            elif reset_before_start:
                queued = self._enqueue("TIMER_RESET", bookoo.cmd_timer_reset(), initial_delay)
                self._enqueue("TIMER_START", bookoo.cmd_timer_start(), 0.08)
            else:
                queued = self._enqueue("TIMER_START", bookoo.cmd_timer_start(), initial_delay)
            if queued:
                self._last_timer_start_tx_at = ts
        elif action == acaia.TimerAction.STOP:
            self._enqueue("TIMER_STOP", bookoo.cmd_timer_stop(), 0.0)
            self._scale_timer_advanced_at = 0.0
            self._last_timer_start_tx_at = 0.0
        elif action == acaia.TimerAction.RESET:
            if ticking:
                self._enqueue("TIMER_STOP", bookoo.cmd_timer_stop(), 0.0)
                self._enqueue("TIMER_RESET", bookoo.cmd_timer_reset(), 0.08)
            else:
                self._enqueue("TIMER_RESET", bookoo.cmd_timer_reset(), 0.0)
            self._scale_timer_advanced_at = 0.0
            self._last_timer_start_tx_at = 0.0

    def _enqueue(self, label: str, payload: bytes, delay_sec: float) -> bool:
        if self._client is None or not self._client.is_connected:
            log.debug("Skipping BOOKOO %s (scale offline)", label)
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
            if label == "AUTO_GUARD_GET_MODE(0x0F)" and self._mode_info_seq > self._mode_poll_after_seq:
                log.debug("Skipping redundant %s (scale already pushed fresh MODE_INFO)", label)
                continue
            client = self._client
            if client is None or not client.is_connected:
                continue
            try:
                await client.write_gatt_char(bookoo.CHAR_WRITE_UUID, payload, response=False)
                written_at = time.monotonic()
                self._last_write_at = written_at
                if label == "TARE":
                    self._last_tare_written_at = written_at
                if label.startswith("RESET_STANDBY"):
                    log.debug("BOOKOO TX %s (%s)", label, payload.hex(" ").upper())
                else:
                    log.info("BOOKOO TX %s (%s)", label, payload.hex(" ").upper())
            except Exception as exc:
                log.warning("BOOKOO TX %s failed: %s", label, exc)

    def pause_scanning(self, seconds: float = 20.0) -> None:
        """Briefly pauses BOOKOO discovery scans so the Pi radio stays 100% on LMZ-BOOKOO advertising."""
        if self.is_connected:
            return
        self._scan_paused_until = max(self._scan_paused_until, time.monotonic() + max(0.0, seconds))
        log.debug("Paused BOOKOO background scanning for %.0fs", seconds)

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

    async def _connection_loop(self) -> None:
        log.info(
            "BOOKOO listener active (%s)",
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
                            "BOOKOO reconnect waiting %.1fs (%s) before scanning for %s",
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
                            "BOOKOO reconnect #%d (+%.1fs): not in %.0fs BLE scan (%d nearby BLE device(s)) — %s",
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
                                    "BOOKOO direct-connect fallback (%s) failed: %s: %s",
                                    self._bound_mac,
                                    type(exc).__name__,
                                    exc,
                                )
                            else:
                                log.debug(
                                    "BOOKOO direct-connect fallback (%s) did not connect: %s",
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
                log.warning("BOOKOO connection cycle error (%s): %s: %s", self._bound_mac, type(exc).__name__, exc)
            finally:
                self._session.mark_bookoo_disconnected()

            if self._running:
                await asyncio.sleep(RECONNECT_DELAY_SEC)

    def _is_intentional_poweroff(
        self, hci_reason_code: Optional[int], now: Optional[float] = None
    ) -> bool:
        """Returns True when the disconnect was caused by scale power-off (HCI 0x15 or our shutdown cmd)."""
        if hci_reason_code == 0x15:
            return True
        ts = time.monotonic() if now is None else now
        return self._shutdown_requested_at > 0.0 and 0.0 <= (ts - self._shutdown_requested_at) <= SHUTDOWN_GRACE_SEC

    def _should_send_standby_keepalive(self, now: Optional[float] = None) -> bool:
        """Returns True when connected + Linea Mini awake + firmware supports 0x25/0x12 + interval elapsed."""
        if not (self._session.subscribed and self._session.paired):
            return False
        if self._session.valve_is_open or self._session.timer_running or self._session.awaiting_first_drop:
            return False
        model = self._session.bookoo_model
        fw = self._session.bookoo_firmware_raw or 0
        supported = (model == "mini" and fw >= 142) or (model == "ultra" and fw >= 401)
        if not supported:
            return False
        ts = time.monotonic() if now is None else now
        return (ts - self._last_standby_keepalive_at) >= STANDBY_KEEPALIVE_INTERVAL_SEC

    async def _discover_once(self) -> Optional[BLEDevice]:
        """Event-driven BLE discovery: returns immediately the millisecond the bound BOOKOO advertises."""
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
            if matched_device is None and is_bookoo_advertisement(device, adv, self._bound_mac):
                matched_device = device
                matched_rssi = adv.rssi if adv.rssi is not None else -100
                found_evt.set()

        async with self._scan_lock:
            self._scanning = True
            try:
                async with BleakScanner(detection_callback=_on_detect, adapter=self._adapter):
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

    def _handle_measurement(self, m: bookoo.BookooMeasurement) -> bool:
        """Processes a decoded BOOKOO frame, persisting battery changes and returning 1st-drop trigger."""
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
            if self._enqueue("AUTO_TARE", bookoo.cmd_tare(), 0.0):
                self._last_tare_tx_at = time.monotonic()
        return triggered_first_drop

    def _handle_cmd_notify(self, raw: bytes, source: str = "0xFF12") -> None:
        """Processes incoming 0xFF11/0xFF12 non-weight notifications (mode info, FW version, SN, etc.)."""
        if not raw:
            return
        hex_str = raw.hex(" ").upper()
        mode_info = bookoo.parse_mode_info(raw)
        if mode_info is not None:
            self._mode_info_seq += 1
            self._session.update_bookoo_mode_info(mode_info, source=source)
            sub_desc = ""
            if mode_info.flow_submode is not None or mode_info.ratio_submode is not None:
                sub_desc = f", flow_sub={mode_info.flow_submode}, ratio_sub={mode_info.ratio_submode}"
            log.info(
                "BOOKOO %s MODE_INFO: currentMode=%d (%s), enabledMask=0x%02X%s [%dB: %s]",
                source,
                mode_info.current_mode,
                self._session.bookoo_current_mode_label or "?",
                mode_info.enabled_mask,
                sub_desc,
                len(raw),
                hex_str,
            )
            self._maybe_enforce_compatible_mode()
            return
        fw_info = bookoo.parse_firmware_version(raw)
        if fw_info is not None:
            self._session.update_bookoo_firmware_info(fw_info, source=source)
            if self.on_firmware_updated is not None:
                try:
                    self.on_firmware_updated(
                        self._session.bookoo_model,
                        self._session.bookoo_firmware_raw,
                        self._session.bookoo_firmware_version,
                    )
                except Exception:
                    pass
            extra_desc = f", sn/extra='{fw_info.extra_ascii}'" if fw_info.extra_ascii else ""
            log.info(
                "BOOKOO %s FW_VERSION: %s v%s (raw=0x%04X/%d, cap=%d%s) [%dB: %s]",
                source,
                fw_info.model_family,
                fw_info.version,
                fw_info.raw_u16,
                fw_info.raw_u16,
                fw_info.capability_flag,
                extra_desc,
                len(raw),
                hex_str,
            )
            if fw_info.is_ultra_modern and not self._ultra_feature_probed:
                self._ultra_feature_probed = True
                self._enqueue("GET_ULTRA_FEATURE(0x14)", bookoo.cmd_get_ultra_feature_info(), 0.15)
            if fw_info.model_family == "mini" and fw_info.raw_u16 >= 151 and not self._fast_startup_probed:
                self._fast_startup_probed = True
                self._enqueue("GET_FAST_STARTUP(0x27)", bookoo.cmd_get_fast_startup(), 0.18)
            if not self._session.bookoo_serial_number and not self._sn_probed:
                self._sn_probed = True
                self._enqueue("GET_SN_PREFIX(0x23)", bookoo.cmd_get_production_sn_prefix(), 0.15)
                self._enqueue("GET_SN_SUFFIX(0x24)", bookoo.cmd_get_production_sn_suffix(), 0.15)
            return
        ultra_info = bookoo.parse_ultra_feature_info(raw)
        if ultra_info is not None:
            self._session.update_bookoo_ultra_feature_info(ultra_info, source=source)
            log.info(
                "BOOKOO %s ULTRA_FEATURE: color=%s, weight_limit=%s, auto_stop=(%s,%s) [%dB: %s]",
                source,
                ultra_info.body_color_code,
                ultra_info.weight_limit_code,
                ultra_info.auto_stop_timing,
                ultra_info.auto_stop_ratio,
                len(raw),
                hex_str,
            )
            return
        sn_part = bookoo.parse_production_sn_part(raw)
        if sn_part is not None:
            full_sn = self._session.update_bookoo_sn_part(sn_part, source=source)
            kind = "PREFIX" if sn_part.is_prefix else "SUFFIX"
            if full_sn:
                log.info("BOOKOO %s SN_%s='%s' -> full SN=%s", source, kind, sn_part.text, full_sn)
            else:
                log.info("BOOKOO %s SN_%s='%s' [%dB: %s]", source, kind, sn_part.text, len(raw), hex_str)
            return
        fast_startup = bookoo.parse_fast_startup(raw)
        if fast_startup is not None:
            self._session.bookoo_fast_startup = fast_startup
            log.info(
                "BOOKOO %s FAST_STARTUP: %s [%dB: %s]",
                source,
                "short_press" if fast_startup else "long_press",
                len(raw),
                hex_str,
            )
            return
        if len(raw) >= 2 and raw[0] == 0x03 and raw[1] in (13, 15):
            log.debug("BOOKOO %s AUX(0x%02X) [%dB]: %s", source, raw[1], len(raw), hex_str)
            return
        log.info("BOOKOO %s RX [%dB]: %s", source, len(raw), hex_str)

    async def _connect_and_stream(self, device: BLEDevice | str, *, direct: bool = False) -> None:
        """One connect/stream cycle, guarded against BlueZ's stale "Connected" state (bluez_recovery.py)."""
        addr = device.address if isinstance(device, BLEDevice) else str(device)
        live = self._client
        if live is None or not live.is_connected:  # no live link of ours: a BlueZ "Connected" is stale
            try:
                await bluez_recovery.clear_stale_connection(self._adapter, addr)
            except Exception as exc:  # a failed check must never block the connect attempt
                log.warning("BlueZ stale-connection check for %s failed: %s: %s", addr, type(exc).__name__, exc)
        try:
            await self._connect_and_stream_once(device, direct=direct)
        except Exception as exc:
            try:
                await self._stale_guard.on_error(exc, self._adapter, addr)
            except Exception as cleanup_exc:  # never mask the original connect error
                log.warning("BlueZ recovery for %s failed: %s: %s", addr, type(cleanup_exc).__name__, cleanup_exc)
            raise
        else:
            self._stale_guard.reset()
        finally:
            self._client = None  # also after an error mid-session, so the next pre-check runs

    async def _connect_and_stream_once(self, device: BLEDevice | str, *, direct: bool = False) -> None:
        disconnected = asyncio.Event()
        connected_ready = False
        connected_at: Optional[float] = None
        rx_frames = 0
        addr = device.address if isinstance(device, BLEDevice) else str(device)
        label_name = (device.name if isinstance(device, BLEDevice) else None) or self._bound_name or "BOOKOO"

        def _on_disconnect(_: BleakClient) -> None:
            if not connected_ready:
                log.debug("Ignoring transient pre-ready BOOKOO disconnect callback (%s)", addr)
                return
            details = [f"rx={rx_frames} frames"]
            if connected_at is not None:
                details.append(f"dur={max(0.0, time.monotonic() - connected_at):.1f}s")
            if self._last_rssi is not None:
                details.append(f"last_rssi={self._last_rssi}dBm")
            hci_evt = (
                self._hci_monitor.recent_disconnect_for(addr)
                if self._hci_monitor is not None
                else None
            )
            hci_reason = hci_evt.reason_code if hci_evt is not None else None
            if hci_evt is not None:
                details.append(f"hci=0x{hci_evt.reason_code:02X} ({hci_evt.reason_name})")
            now_disc = time.monotonic()
            intentional_off = self._is_intentional_poweroff(hci_reason, now=now_disc)
            log.info("BOOKOO disconnected (%s, %s)", addr, ", ".join(details))
            if intentional_off:
                self._prefer_direct_reconnect = False
                self._unexpected_drop_at = None
                self._reconnect_attempt_num = 0
                self._scan_misses = 0
                self._shutdown_requested_at = 0.0
            elif rx_frames > 0 and self._running and not self.is_released():
                self._prefer_direct_reconnect = True
                self._last_direct_connect_at = 0.0
                self._unexpected_drop_at = now_disc
                self._reconnect_attempt_num = 0
                self._scan_pause_logged_until = 0.0
            self._last_scale_timer_ms = None
            self._scale_timer_advanced_at = 0.0
            self._last_tare_tx_at = 0.0
            self._last_tare_written_at = 0.0
            self._last_timer_start_tx_at = 0.0
            self._last_write_at = 0.0
            self._auto_mode_attempts = 0
            self._ultra_feature_probed = False
            self._sn_probed = False
            self._fast_startup_probed = False
            self._session.mark_bookoo_disconnected()
            disconnected.set()

        def _on_notify(_: object, data: bytearray) -> None:
            nonlocal rx_frames
            raw = bytes(data)
            if len(raw) != 20 and len(raw) >= 6 and raw[0] == 0x03:
                if (
                    bookoo.parse_production_sn_part(raw) is not None
                    or bookoo.parse_mode_info(raw) is not None
                    or bookoo.parse_firmware_version(raw) is not None
                ):
                    self._handle_cmd_notify(raw, source="0xFF11")
                    return
            for m in self._parser.feed(raw):
                rx_frames += 1
                if self._handle_measurement(m):
                    asyncio.create_task(self.send_timer(acaia.TimerAction.START, reset_before_start=False))

        def _on_cmd_notify(_: object, data: bytearray) -> None:
            self._handle_cmd_notify(bytes(data), source="0xFF12")

        self._parser.reset()
        self._last_scale_timer_ms = None
        self._scale_timer_advanced_at = 0.0
        self._last_tare_tx_at = 0.0
        self._last_tare_written_at = 0.0
        self._last_timer_start_tx_at = 0.0
        self._last_write_at = 0.0
        self._auto_mode_attempts = 0
        self._ultra_feature_probed = False
        self._sn_probed = False
        hot_reconnect = self._in_hot_reconnect_window()
        if direct:
            if hot_reconnect:
                log.info("Trying direct BLE connect to BOOKOO '%s' (%s)...", label_name, addr)
            else:
                log.debug("Trying direct BLE connect to BOOKOO '%s' (%s)...", label_name, addr)
        else:
            rssi_note = f", rssi={self._last_rssi}dBm" if self._last_rssi is not None else ""
            log.info("Connecting to BOOKOO '%s' (%s%s)...", label_name, addr, rssi_note)
        async with BleakClient(
            device,
            disconnected_callback=_on_disconnect,
            adapter=self._adapter,
            timeout=DIRECT_CONNECT_TIMEOUT_SEC if direct else 10.0,
        ) as client:
            disconnected.clear()
            connected_ready = True
            connected_at = time.monotonic()
            reconnected_after = (
                connected_at - self._unexpected_drop_at
                if self._unexpected_drop_at is not None
                else None
            )
            self._scan_misses = 0
            self._prefer_direct_reconnect = False
            self._unexpected_drop_at = None
            self._reconnect_attempt_num = 0
            self._scan_pause_logged_until = 0.0
            self._client = client
            await client.start_notify(bookoo.CHAR_NOTIFY_UUID, _on_notify)
            try:
                await client.start_notify(bookoo.CHAR_WRITE_UUID, _on_cmd_notify)
                self._session.bookoo_cmd_notify_subscribed = True
                log.info("BOOKOO 0xFF12 command notifications subscribed (%s)", addr)
            except Exception as exc:
                self._session.bookoo_cmd_notify_subscribed = False
                log.info("BOOKOO 0xFF12 notify not available (%s): %s", addr, exc)
            rec_note = f", recovered in {reconnected_after:.1f}s" if reconnected_after is not None else ""
            log.info(
                "BOOKOO connected%s & streaming weight (%s%s)",
                " via direct fallback" if direct else "",
                addr,
                rec_note,
            )
            self._enqueue("GET_FW_VERSION(0x0A)", bookoo.cmd_get_firmware_version(), 0.25)
            self._enqueue("GET_MODE_CONFIG(0x0F)", bookoo.cmd_get_mode_config(), 0.15)
            self._last_standby_keepalive_at = time.monotonic()
            while (
                self._running
                and not disconnected.is_set()
                and not self.is_released()
                and client.is_connected
            ):
                now_loop = time.monotonic()
                if self._should_send_standby_keepalive(now=now_loop):
                    self._last_standby_keepalive_at = now_loop
                    await self.send_reset_standby()
                await asyncio.sleep(0.5)
            if not disconnected.is_set():
                reason = "stopping" if not self._running else "client.is_connected=False"
                log.info("BOOKOO stream ended (%s, reason=%s, rx=%d frames)", addr, reason, rx_frames)
        self._client = None

    async def _disconnect_quietly(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass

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
            log.debug("Could not persist last BOOKOO battery to %s: %s", self._state_file, exc)

    def _save_scale(self, mac: Optional[str], name: Optional[str], scale_type: Optional[str] = None) -> None:
        if not self._state_file:
            return
        try:
            existing: dict[str, object] = {}
            if self._state_file.exists():
                existing = json.loads(self._state_file.read_text(encoding="utf-8"))
            if mac:
                existing["bookoo_mac"] = mac
                existing["bookoo_name"] = name or "BOOKOO"
                existing["scale_type"] = scale_type or self.SCALE_TYPE
            else:
                existing.pop("bookoo_mac", None)
                existing.pop("bookoo_name", None)
                existing.pop("scale_type", None)
                existing.pop("last_battery_percent", None)
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        except Exception as exc:
            log.debug("Could not persist bound BOOKOO MAC to %s: %s", self._state_file, exc)
