"""Radio-friendly BLE Central driver for physical BOOKOO Mini / Ultra scales."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from . import acaia_protocol as acaia
from . import bluez_recovery  # noqa: F401 - kept for backwards-compatible imports/monkeypatching
from . import bookoo_protocol as bookoo
from .scale_base import (
    DEFAULT_RELEASE_SEC,
    DIRECT_CONNECT_AFTER_MISSES,
    DIRECT_CONNECT_BACKOFF_SEC,
    DIRECT_CONNECT_TIMEOUT_SEC,
    HOT_RECONNECT_LOG_WINDOW_SEC,
    MAX_RELEASE_SEC,
    MIN_WRITE_SPACING_SEC,
    POST_TARE_QUIET_SEC,
    RECONNECT_DELAY_SEC,
    SCAN_PAUSE_SEC,
    SCAN_WINDOW_SEC,
    SHUTDOWN_GRACE_SEC,
    TARE_DEBOUNCE_SEC,
    TIMER_START_DEBOUNCE_SEC,
    BaseScaleClient,
    ScaleCapabilities,
    ScaleDriver,
    is_virtual_bridge_name,
)
from .state_machine import BridgeSession

log = logging.getLogger(__name__)

STANDBY_KEEPALIVE_INTERVAL_SEC = 60.0
READY_CHIME_GAP_SEC = 0.25

BOOKOO_CAPABILITIES = ScaleCapabilities(
    tare=True,
    timer=True,
    power_off=True,
    buzzer=True,
    standby_minutes=True,
    flow_smoothing=True,
    modes=True,
    auto_compatible_mode=True,
    fast_startup=True,
    touch_guard=True,
    ultra_settings=True,
    firmware_check=True,
    ready_chime=True,
    tap_chime=True,
    auto_shutdown_on_standby=True,
    native_flow=True,
    native_timer=True,
    release_for_app=True,
)


def is_bookoo_advertisement(
    device: BLEDevice,
    adv: AdvertisementData,
    bound_mac: Optional[str] = None,
) -> bool:
    """Returns True if the BLE scan result matches the bound MAC or a real BOOKOO scale."""
    name = (adv.local_name or device.name or "").strip().upper()
    if is_virtual_bridge_name(name):
        return False

    addr = (device.address or "").upper()
    if bound_mac:
        return addr == bound_mac.upper()

    uuids = [u.lower() for u in (adv.service_uuids or [])]
    if bookoo.SERVICE_UUID in uuids:
        return True
    return name.startswith(("BOOKOO", "THEMIS", "BK-"))


class BookooBleClient(BaseScaleClient):
    """Always-on auto-reconnecting BOOKOO Mini/Ultra driver built on BaseScaleClient."""

    SCALE_TYPE = "bookoo"
    DISPLAY_NAME = "BOOKOO"
    SCALE_LABEL = "BOOKOO Scale"
    CAPABILITIES = BOOKOO_CAPABILITIES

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
        super().__init__(
            session=session,
            adapter=adapter,
            pinned_mac=pinned_mac,
            state_file=state_file,
            on_battery_changed=on_battery_changed,
            hci_monitor=hci_monitor,
            scan_types=scan_types,
        )
        self._parser = bookoo.BookooStreamParser(
            on_non_weight_frame=lambda frame: self._handle_cmd_notify(frame, source="0xFF11")
        )
        self._auto_mode_attempts: int = 0
        self._ultra_feature_probed: bool = False
        self._sn_probed: bool = False
        self._fast_startup_probed: bool = False
        self._last_standby_keepalive_at: float = 0.0
        self._mode_info_seq: int = 0
        self._mode_poll_after_seq: int = -1

    # ---- BaseScaleClient protocol hooks ---------------------------------------------------

    def _scanner_cls(self) -> Any:
        return BleakScanner

    def matches_advertisement(
        self,
        device: BLEDevice,
        adv: AdvertisementData,
        bound_mac: Optional[str] = None,
    ) -> bool:
        return is_bookoo_advertisement(device, adv, bound_mac=bound_mac)

    def _encode_tare(self) -> Optional[bytes]:
        return bookoo.cmd_tare()

    def _encode_tare_and_start(self) -> Optional[bytes]:
        return bookoo.cmd_tare_and_start()

    def _encode_timer(self, action: acaia.TimerAction) -> Optional[bytes]:
        if action == acaia.TimerAction.START:
            return bookoo.cmd_timer_start()
        if action == acaia.TimerAction.STOP:
            return bookoo.cmd_timer_stop()
        if action == acaia.TimerAction.RESET:
            return bookoo.cmd_timer_reset()
        return None

    def _should_skip_queued_command(self, label: str) -> bool:
        if label == "AUTO_GUARD_GET_MODE(0x0F)" and self._mode_info_seq > self._mode_poll_after_seq:
            log.debug("Skipping redundant %s (scale already pushed fresh MODE_INFO)", label)
            return True
        return False

    async def _write_command(self, client: BleakClient, label: str, payload: bytes) -> None:
        await client.write_gatt_char(bookoo.CHAR_WRITE_UUID, payload, response=False)
        if label.startswith("RESET_STANDBY"):
            log.debug("BOOKOO TX %s (%s)", label, payload.hex(" ").upper())
        else:
            log.info("BOOKOO TX %s (%s)", label, payload.hex(" ").upper())

    # ---- BOOKOO-specific 0xFF12 hardware controls -----------------------------------------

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

    async def send_touch_guard(self, enabled: bool) -> bool:
        """Sets BOOKOO Mini v1.5.1+ touch guard (0x10: guards short-hold mode switch & power-off)."""
        flag = bool(enabled)
        ok = self._enqueue(
            f"TOUCH_GUARD({'ON' if flag else 'OFF'})",
            bookoo.cmd_set_touch_guard(flag),
            0.0,
        )
        if ok:
            self._session.bookoo_touch_guard = flag
            self._enqueue("GET_FW_VERSION(0x0A)", bookoo.cmd_get_firmware_version(), 0.15)
        return ok

    async def send_shutdown(self) -> bool:
        self._shutdown_requested_at = time.monotonic()
        model = self._session.bookoo_model
        fw = self._session.bookoo_firmware_raw
        if model == "mini" and fw == 142:
            return self._enqueue("SHUTDOWN_V142(0x11)", bookoo.cmd_shutdown_legacy(), 0.0)
        if model == "ultra" or (model == "mini" and fw is not None and fw >= 143):
            return self._enqueue("SHUTDOWN(0x15)", bookoo.cmd_shutdown(), 0.0)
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

    # ---- BOOKOO notification decoding & BLE stream loop -----------------------------------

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
                "BOOKOO %s MODE_INFO: mode=%d (%s), mask=0x%02X%s, bbw_ok=%s [%dB: %s]",
                source,
                mode_info.current_mode,
                self._session.bookoo_current_mode_label or "unknown",
                mode_info.enabled_mask,
                sub_desc,
                self._session.is_bbw_compatible_mode(),
                len(raw),
                hex_str,
            )
            if self._session.is_bbw_compatible_mode() is True:
                self._auto_mode_attempts = 0
            else:
                self._maybe_enforce_compatible_mode()
            return
        fw_info = bookoo.parse_firmware_version(raw)
        if fw_info is not None:
            self._session.update_bookoo_firmware_info(fw_info, source=source)
            if self.on_firmware_updated is not None:
                try:
                    self.on_firmware_updated(
                        fw_info.model_family if fw_info.model_family != "unknown" else None,
                        fw_info.raw_u16,
                        fw_info.version or None,
                    )
                except Exception:
                    pass
            extra_desc = f", extra='{fw_info.extra_ascii}'" if fw_info.extra_ascii else ""
            log.info(
                "BOOKOO %s FW_INFO: model=%s, version=%s (raw=%d/0x%04X, cap=%d%s) [%dB: %s]",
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
                "BOOKOO %s ULTRA_FEATURE: color=%s, weight_limit=%s, stop_timing=%s, stop_ratio=%s [%dB: %s]",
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
                log.info("BOOKOO %s PRODUCTION_SN='%s' [%dB: %s]", source, full_sn, len(raw), hex_str)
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
            if self.on_live_update is not None:
                self.on_live_update()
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
        self._fast_startup_probed = False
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


BOOKOO_DRIVER = ScaleDriver(
    scale_type=BookooBleClient.SCALE_TYPE,
    display_name=BookooBleClient.DISPLAY_NAME,
    default_label=BookooBleClient.SCALE_LABEL,
    capabilities=BOOKOO_CAPABILITIES,
    client_cls=BookooBleClient,
    matches_advertisement=is_bookoo_advertisement,
)

__all__ = [
    "BOOKOO_CAPABILITIES",
    "BOOKOO_DRIVER",
    "BookooBleClient",
    "DEFAULT_RELEASE_SEC",
    "DIRECT_CONNECT_AFTER_MISSES",
    "DIRECT_CONNECT_BACKOFF_SEC",
    "DIRECT_CONNECT_TIMEOUT_SEC",
    "HOT_RECONNECT_LOG_WINDOW_SEC",
    "MAX_RELEASE_SEC",
    "MIN_WRITE_SPACING_SEC",
    "POST_TARE_QUIET_SEC",
    "READY_CHIME_GAP_SEC",
    "RECONNECT_DELAY_SEC",
    "SCAN_PAUSE_SEC",
    "SCAN_WINDOW_SEC",
    "SHUTDOWN_GRACE_SEC",
    "STANDBY_KEEPALIVE_INTERVAL_SEC",
    "TARE_DEBOUNCE_SEC",
    "TIMER_START_DEBOUNCE_SEC",
    "is_bookoo_advertisement",
]
