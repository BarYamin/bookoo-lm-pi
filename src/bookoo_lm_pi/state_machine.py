"""Core Acaia <-> BOOKOO bridge session state machine (transport-agnostic)."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from . import acaia_protocol as acaia
from .bookoo_protocol import (
    BookooFirmwareInfo,
    BookooMeasurement,
    BookooModeInfo,
    BookooSnPart,
    BookooUltraFeatureInfo,
    mode_label,
)
from .shot_tracker import (
    BBT_DEFAULT_TIME_SEC,
    BBT_MAX_TIME_SEC,
    BBT_MIN_REFERENCE_SHOTS,
    BBT_MIN_TIME_SEC,
    BbtCurveSynthesizer,
    BbtReferenceProfile,
    ShotTracker,
)
from .tap_detector import CupAutoTareDetector, PlatterTapDetector

log = logging.getLogger(__name__)

FRESH_TIMEOUT_SEC = 1.5
TARE_HOLD_TIMEOUT_SEC = 0.6
TARE_SETTLE_THRESHOLD_G = 0.3
ALREADY_TARED_THRESHOLD_G = 0.05
IDLE_KEEPALIVE_INTERVAL_MS = 200
BREW_CYCLE_MAX_DURATION_SEC = 120.0
EMPTY_FLUSH_MAX_GRAMS = 1.0
EMPTY_FLUSH_MIN_DURATION_SEC = 0.2
EMPTY_FLUSH_MAX_DURATION_SEC = 4.0
DEFAULT_FIRST_DROP_THRESHOLD_G = 0.3
MIN_FIRST_DROP_THRESHOLD_G = 0.1
MAX_FIRST_DROP_THRESHOLD_G = 2.0
DEFAULT_BATTERY_PERCENT = 95
TAP_POST_ACTIVITY_GUARD_SEC = 3.0


@dataclass
class BridgeActions:
    """Frames to notify to Linea Mini + optional commands to relay to BOOKOO."""

    notify_frames: list[bytes] = field(default_factory=list)
    send_bookoo_tare: bool = False
    send_bookoo_timer: acaia.TimerAction | None = None
    reset_before_start: bool = False


class BridgeSession:
    """Manages Linea Mini Acaia protocol session + BOOKOO freshness gating."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        shot_tracker: ShotTracker | None = None,
    ) -> None:
        self._clock = clock
        self._decoder = acaia.AcaiaStreamDecoder()
        self.shot_tracker = shot_tracker

        # Linea Mini session state
        self.subscribed = False
        self.paired = False
        self.streaming_enabled = False
        self.stop_stream_received = False
        self.lm_gateway_mode = False
        self.stream_interval_ms = 100
        self.timer_events_enabled = False
        self.timer_interval_ticks = 5
        self._timer_tick_counter = 0

        # Local virtual timer (for standard Acaia clients)
        self._timer_running = False
        self._timer_accumulated_sec = 0.0
        self._timer_started_at = 0.0

        # Live BOOKOO source state & Smart Standby controls
        self.weight_grams = 0.0
        self.flow_gps = 0.0
        self.battery_percent = DEFAULT_BATTERY_PERCENT
        self.standby_minutes: int | None = None
        self.buzzer_level: int | None = None
        self.flow_smoothing: bool | None = None
        self.bookoo_fast_startup: bool | None = None
        self.bookoo_touch_guard: bool | None = None
        self.bookoo_cmd_notify_subscribed = False
        self.bookoo_cmd_rx_source: str | None = None
        self.bookoo_model: str | None = None
        self.bookoo_firmware_raw: int | None = None
        self.bookoo_firmware_version: str | None = None
        self.bookoo_firmware_capability: int | None = None
        self.bookoo_firmware_extra: str | None = None
        self.bookoo_sn_prefix: str | None = None
        self.bookoo_sn_suffix: str | None = None
        self.bookoo_serial_number: str | None = None
        self.bookoo_current_mode: int | None = None
        self.bookoo_enabled_modes_mask: int | None = None
        self.bookoo_flow_submode: int | None = None
        self.bookoo_ratio_submode: int | None = None
        self.bookoo_mode_raw_hex: str | None = None
        self.bookoo_ultra_body_color: int | None = None
        self.bookoo_ultra_weight_limit: int | None = None
        self.bookoo_ultra_auto_stop_timing: int | None = None
        self.bookoo_ultra_auto_stop_ratio: int | None = None
        self.auto_compatible_mode = True
        self.tap_gestures_enabled = True
        self.auto_tare_on_cup = True
        self._tap_detector = PlatterTapDetector(clock=clock)
        self._cup_tare_detector = CupAutoTareDetector(clock=clock)
        self._tap_event_seq = 0
        self.last_tap_event: dict[str, Any] | None = None
        self._pending_tap_chime = False
        self._pending_auto_tare = False
        self._last_valve_close_at = 0.0
        self._last_tare_at = 0.0
        self.is_stable = True
        self._last_sample_at: float | None = None
        self._tare_hold_until = 0.0
        self.keepalive_when_off = True
        self.auto_shutdown_on_standby = True
        self.ready_chime_enabled = True
        self._last_ready_mode: str | None = None
        self.timer_start_on_first_drop = False
        self.first_drop_threshold_g = DEFAULT_FIRST_DROP_THRESHOLD_G
        self._awaiting_first_drop = False
        self._first_drop_saw_zero = False
        self._valve_open_at: float | None = None
        self._valve_max_grams = 0.0
        self._brew_cycle_tare_done = False
        self.target_dose_g: float | None = None
        self.brew_by_time_enabled = False
        self.brew_by_time_sec = BBT_DEFAULT_TIME_SEC
        self.brew_by_time_from_first_drop = False
        self._bbt_synth = BbtCurveSynthesizer(clock=clock)
        self.ble_debug = False
        self._pairing_until = 0.0

    def start_pairing(self, duration_sec: float = 180.0) -> None:
        self._pairing_until = self._clock() + max(10.0, duration_sec)
        log.info("Pairing / Test mode enabled for %ds (0.00g keepalive)", int(duration_sec))

    def stop_pairing(self) -> None:
        if self.is_pairing_active():
            log.info("Pairing / Test mode stopped")
        self._pairing_until = 0.0

    def is_pairing_active(self) -> bool:
        return self._pairing_until > self._clock()

    def pairing_remaining_sec(self) -> int:
        rem = self._pairing_until - self._clock()
        return int(rem) if rem > 0 else 0

    def should_emit_zero_keepalive(self) -> bool:
        return (not self.is_weight_fresh()) and (self.is_pairing_active() or self.keepalive_when_off)

    def should_advertise(self) -> bool:
        return self.is_weight_fresh() or self.is_pairing_active() or self.keepalive_when_off

    @property
    def timer_running(self) -> bool:
        return self._timer_running

    @property
    def awaiting_first_drop(self) -> bool:
        return self._awaiting_first_drop

    def set_first_drop_threshold(self, grams: float) -> float:
        clamped = round(max(MIN_FIRST_DROP_THRESHOLD_G, min(MAX_FIRST_DROP_THRESHOLD_G, float(grams))), 1)
        self.first_drop_threshold_g = clamped
        return clamped

    def bbt_reference_profile(self) -> BbtReferenceProfile:
        if self.shot_tracker is not None:
            return self.shot_tracker.build_bbt_reference_profile()
        return BbtReferenceProfile(
            reference_shots=0,
            min_required_shots=BBT_MIN_REFERENCE_SHOTS,
            ready=False,
            median_lead_time_s=1.0,
            median_cut_flow_gps=1.8,
            median_drip_tail_g=1.5,
            normalized_curve=[(0.0, 0.0), (1.0, 1.0)],
        )

    def set_brew_by_time_sec(self, seconds: float) -> float:
        clamped = round(max(BBT_MIN_TIME_SEC, min(BBT_MAX_TIME_SEC, float(seconds))), 1)
        self.brew_by_time_sec = clamped
        return clamped

    def set_brew_by_time_enabled(self, enabled: bool) -> bool:
        flag = bool(enabled)
        if flag:
            profile = self.bbt_reference_profile()
            if not profile.ready:
                raise ValueError(profile.to_status_dict()["status_text"])
        self.brew_by_time_enabled = flag
        if not flag:
            self._bbt_synth.reset()
        return self.brew_by_time_enabled

    @property
    def brew_by_time_active(self) -> bool:
        return self._bbt_synth.active

    @property
    def ready_mode(self) -> str | None:
        """Returns 'bbt', 'bbw', or None when machine + scale are fully armed for auto-stop."""
        if (
            not self.paired
            or not self.lm_gateway_mode
            or not self.streaming_enabled
            or self.target_dose_g is None
            or not self.is_weight_fresh()
        ):
            return None
        if self.brew_by_time_enabled and self.bbt_reference_profile().ready:
            return "bbt"
        return "bbw"

    def consume_ready_chime(self) -> int:
        """Returns 1 (BBW ready), 2 (BBT ready), or 0 on ready-state transitions."""
        cur = self.ready_mode
        if cur is None:
            if (
                not self.paired
                or not self.streaming_enabled
                or self.target_dose_g is None
                or self._last_sample_at is None
            ):
                self._last_ready_mode = None
            return 0
        if not self.ready_chime_enabled:
            self._last_ready_mode = cur
            return 0
        if self._timer_running or (self.shot_tracker is not None and self.shot_tracker.is_active):
            self._last_ready_mode = cur
            return 0
        if self.buzzer_level is None:
            return 0
        if cur == self._last_ready_mode:
            return 0
        self._last_ready_mode = cur
        if self.buzzer_level <= 0:
            return 0
        return 2 if cur == "bbt" else 1

    def consume_tap_chime(self) -> int:
        """Returns 2 when a platter triple-tap confirmation chime should play, else 0."""
        if not self._pending_tap_chime:
            return 0
        self._pending_tap_chime = False
        if self.buzzer_level is None or self.buzzer_level <= 0:
            return 0
        return 2

    def consume_auto_tare(self) -> bool:
        """Returns True once when a settled glass/cup triggers automatic pre-BBW tare."""
        if not self._pending_auto_tare:
            return False
        self._pending_auto_tare = False
        return True

    def _is_platter_activity_suppressed(self, now: float) -> bool:
        if (
            self.valve_is_open
            or self._timer_running
            or self._awaiting_first_drop
            or self._tare_hold_until > now
        ):
            return True
        if self.shot_tracker is not None and self.shot_tracker.is_active:
            return True
        if self._last_valve_close_at > 0.0 and 0.0 <= (now - self._last_valve_close_at) < TAP_POST_ACTIVITY_GUARD_SEC:
            return True
        if self._last_tare_at > 0.0 and 0.0 <= (now - self._last_tare_at) < TAP_POST_ACTIVITY_GUARD_SEC:
            return True
        return False

    def _is_tap_suppressed(self, now: float) -> bool:
        return (not self.tap_gestures_enabled) or self._is_platter_activity_suppressed(now)

    def set_battery_percent(self, percent: int) -> int:
        clamped = max(0, min(100, int(percent)))
        self.battery_percent = clamped
        return clamped

    def reset_battery_percent(self) -> None:
        self.battery_percent = DEFAULT_BATTERY_PERCENT

    def build_status_notification_if_paired(self) -> bytes | None:
        """Returns a MSG_STATUS (0x08) frame carrying the current battery % when paired."""
        if not (self.subscribed and self.paired):
            return None
        return acaia.build_gateway_status(
            battery_percent=self.battery_percent,
            timer_running=False if self.lm_gateway_mode else self._timer_running,
        )

    def timer_elapsed_sec(self) -> float:
        total = self._timer_accumulated_sec
        if self._timer_running:
            total += max(0.0, self._clock() - self._timer_started_at)
        return total

    def is_weight_fresh(self) -> bool:
        if self._last_sample_at is None:
            return False
        return (self._clock() - self._last_sample_at) <= FRESH_TIMEOUT_SEC

    def update_bookoo_measurement(self, m: BookooMeasurement) -> bool:
        """Updates live BOOKOO state; returns True when armed 1st-drop detection triggers timer start."""
        now = self._clock()
        self.battery_percent = max(0, min(100, m.battery_percent))
        if m.standby_minutes is not None:
            self.standby_minutes = m.standby_minutes
        if m.buzzer_level is not None:
            self.buzzer_level = m.buzzer_level
        if m.flow_smoothing is not None:
            self.flow_smoothing = m.flow_smoothing
        self._last_sample_at = now
        if self.shot_tracker is not None:
            self.shot_tracker.on_sample(m.grams, m.flow_gps or 0.0)
            if self._bbt_synth.active and self.shot_tracker.first_drop_detected:
                self._bbt_synth.on_first_drop()
        if self._tare_hold_until > 0.0:
            if abs(m.grams) <= TARE_SETTLE_THRESHOLD_G or now >= self._tare_hold_until:
                self._tare_hold_until = 0.0
            else:
                self.weight_grams = 0.0
                self.flow_gps = 0.0
                self.is_stable = True
                return False
        self.weight_grams = m.grams
        if self._valve_open_at is not None and m.grams > self._valve_max_grams:
            self._valve_max_grams = m.grams
        if m.flow_gps is not None:
            self.flow_gps = m.flow_gps
        self.is_stable = abs(m.flow_gps or 0.0) < 0.05

        tap_evt = self._tap_detector.feed(
            m.grams,
            now=now,
            suppressed=self._is_tap_suppressed(now),
        )
        if tap_evt is not None:
            self._tap_event_seq += 1
            peaks = [round(p, 1) for p in tap_evt.peaks_g]
            span_s = round(tap_evt.span_s, 2)
            self.last_tap_event = {
                "seq": self._tap_event_seq,
                "gesture": tap_evt.gesture,
                "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "peaks_g": peaks,
                "span_s": span_s,
            }
            self._pending_tap_chime = True
            log.info(
                "Platter gesture detected: %s (peaks=%s g, span=%.2fs, seq=%d)",
                tap_evt.gesture.upper(),
                peaks,
                span_s,
                self._tap_event_seq,
            )

        cup_evt = self._cup_tare_detector.feed(
            m.grams,
            now=now,
            suppressed=(not self.auto_tare_on_cup) or self._is_platter_activity_suppressed(now),
        )
        if cup_evt is not None:
            self._pending_auto_tare = True
            self._last_tare_at = now
            self._tap_detector.reset()
            log.info(
                "Auto-tare: glass settled (+%.1fg, scale=%.1fg) -> sending TARE to BOOKOO",
                cup_evt.cup_grams,
                cup_evt.settled_grams,
            )

        if self._awaiting_first_drop:
            zero_band = min(0.2, max(0.05, self.first_drop_threshold_g - 0.05))
            if not self._first_drop_saw_zero:
                if abs(m.grams) <= zero_band:
                    self._first_drop_saw_zero = True
            elif m.grams >= self.first_drop_threshold_g:
                self._awaiting_first_drop = False
                self._first_drop_saw_zero = False
                self._apply_timer(acaia.TimerAction.START)
                log.info(
                    "First drop detected (%.2fg >= %.1fg) -> starting BOOKOO timer",
                    m.grams,
                    self.first_drop_threshold_g,
                )
                return True
        return False

    @property
    def valve_is_open(self) -> bool:
        return self._valve_open_at is not None

    @property
    def is_ultra_modern(self) -> bool:
        return self.bookoo_model == "ultra" and (self.bookoo_firmware_raw or 0) >= 320

    @property
    def bookoo_current_mode_label(self) -> str | None:
        return mode_label(self.bookoo_current_mode, self.bookoo_model, self.bookoo_flow_submode)

    def is_bbw_compatible_mode(self) -> bool | None:
        if self.bookoo_current_mode is None:
            return None
        if self.is_ultra_modern:
            return self.bookoo_current_mode == 1 and self.bookoo_flow_submode in (None, 1)
        return self.bookoo_current_mode == 1

    def update_bookoo_mode_info(self, info: BookooModeInfo, source: str | None = None) -> None:
        self.bookoo_current_mode = info.current_mode
        if info.enabled_mask != 0:
            self.bookoo_enabled_modes_mask = info.enabled_mask
        if info.flow_submode is not None:
            self.bookoo_flow_submode = info.flow_submode
        if info.ratio_submode is not None:
            self.bookoo_ratio_submode = info.ratio_submode
        self.bookoo_mode_raw_hex = info.raw_hex or None
        if source:
            self.bookoo_cmd_rx_source = source

    def update_bookoo_firmware_info(self, info: BookooFirmwareInfo, source: str | None = None) -> None:
        self.bookoo_firmware_raw = info.raw_u16
        self.bookoo_firmware_version = info.version or None
        self.bookoo_firmware_capability = info.capability_flag
        self.bookoo_firmware_extra = info.extra_ascii or None
        if info.touch_guard is not None:
            self.bookoo_touch_guard = info.touch_guard
        if info.model_family != "unknown":
            self.bookoo_model = info.model_family
        if info.extra_ascii and len(info.extra_ascii) >= 8 and info.extra_ascii.replace("-", "").isalnum():
            self.bookoo_serial_number = info.extra_ascii
        if source:
            self.bookoo_cmd_rx_source = source

    def update_bookoo_ultra_feature_info(self, info: BookooUltraFeatureInfo, source: str | None = None) -> None:
        self.bookoo_model = "ultra"
        if info.body_color_code is not None:
            self.bookoo_ultra_body_color = info.body_color_code
        if info.weight_limit_code is not None:
            self.bookoo_ultra_weight_limit = info.weight_limit_code
        if info.auto_stop_timing is not None:
            self.bookoo_ultra_auto_stop_timing = info.auto_stop_timing
        if info.auto_stop_ratio is not None:
            self.bookoo_ultra_auto_stop_ratio = info.auto_stop_ratio
        if source:
            self.bookoo_cmd_rx_source = source

    def update_bookoo_sn_part(self, part: BookooSnPart, source: str | None = None) -> str | None:
        if part.is_prefix:
            self.bookoo_sn_prefix = part.text
        else:
            self.bookoo_sn_suffix = part.text
        if source:
            self.bookoo_cmd_rx_source = source
        if self.bookoo_sn_prefix and self.bookoo_sn_suffix:
            self.bookoo_serial_number = f"{self.bookoo_sn_prefix}{self.bookoo_sn_suffix}"
            return self.bookoo_serial_number
        return None

    def mark_bookoo_disconnected(self) -> None:
        self.flow_gps = 0.0
        self._last_sample_at = None
        self._tare_hold_until = 0.0
        self._awaiting_first_drop = False
        self._first_drop_saw_zero = False
        self.standby_minutes = None
        self.buzzer_level = None
        self.flow_smoothing = None
        self.bookoo_fast_startup = None
        self.bookoo_touch_guard = None
        self.bookoo_cmd_notify_subscribed = False
        self.bookoo_cmd_rx_source = None
        self.bookoo_model = None
        self.bookoo_firmware_raw = None
        self.bookoo_firmware_version = None
        self.bookoo_firmware_capability = None
        self.bookoo_firmware_extra = None
        self.bookoo_sn_prefix = None
        self.bookoo_sn_suffix = None
        self.bookoo_serial_number = None
        self.bookoo_current_mode = None
        self.bookoo_enabled_modes_mask = None
        self.bookoo_flow_submode = None
        self.bookoo_ratio_submode = None
        self.bookoo_mode_raw_hex = None
        self.bookoo_ultra_body_color = None
        self.bookoo_ultra_weight_limit = None
        self.bookoo_ultra_auto_stop_timing = None
        self.bookoo_ultra_auto_stop_ratio = None
        self._last_ready_mode = None
        self._pending_tap_chime = False
        self._pending_auto_tare = False
        self._tap_detector.reset()
        self._cup_tare_detector.reset()
        if self.shot_tracker is not None:
            self.shot_tracker.on_scale_disconnected()

    def on_mini_subscribed(self) -> None:
        self.subscribed = True
        self.paired = False
        self.streaming_enabled = False
        self.stop_stream_received = False
        self.lm_gateway_mode = False
        self.stream_interval_ms = 100
        self.timer_events_enabled = False
        self._timer_tick_counter = 0
        self._tare_hold_until = 0.0
        self._awaiting_first_drop = False
        self._first_drop_saw_zero = False
        self._valve_open_at = None
        self._valve_max_grams = 0.0
        self._brew_cycle_tare_done = False
        self.target_dose_g = None
        self._last_ready_mode = None
        self._bbt_synth.reset()
        self._decoder.reset()

    def on_mini_unsubscribed(self) -> None:
        self.subscribed = False
        self.paired = False
        self.streaming_enabled = False
        self.stop_stream_received = False
        self.lm_gateway_mode = False
        self.stream_interval_ms = 100
        self.timer_events_enabled = False
        self._timer_tick_counter = 0
        self._tare_hold_until = 0.0
        self._awaiting_first_drop = False
        self._first_drop_saw_zero = False
        self._valve_open_at = None
        self._valve_max_grams = 0.0
        self._brew_cycle_tare_done = False
        self.target_dose_g = None
        self._last_ready_mode = None
        self._bbt_synth.reset()
        self._decoder.reset()

    def _is_brew_cycle_active(self, now: float) -> bool:
        return (
            self._valve_open_at is not None
            and 0.0 <= (now - self._valve_open_at) < BREW_CYCLE_MAX_DURATION_SEC
        )

    def _current_weight_notify_frame(self) -> bytes | None:
        synth = self._bbt_synth.sample() if self._bbt_synth.active else None
        if synth is not None:
            return acaia.build_weight_event(synth[0], synth[1])
        if self.is_weight_fresh():
            return acaia.build_weight_event(self.weight_grams, self.is_stable)
        if self.should_emit_zero_keepalive():
            return acaia.build_weight_event(0.0, True)
        return None

    def unsolicited_info_if_needed(self) -> bytes | None:
        """Real Lunar 2021 emits MSG_INFO 2.8.4 ~150 ms after subscribe if no IDENTIFY arrived."""
        if self.subscribed and not self.paired:
            return acaia.build_info_frame(2, 8, 4)
        return None

    def on_mini_write(self, payload: bytes) -> BridgeActions:
        actions = BridgeActions()
        for cmd in self._decoder.feed(payload):
            if isinstance(cmd, acaia.CmdIdentify):
                self.paired = True
                self.streaming_enabled = False
                self.stop_stream_received = False
                self.lm_gateway_mode = False
                self.stream_interval_ms = 100
                self.timer_events_enabled = False
                self._timer_tick_counter = 0
                log.info("Linea Mini IDENTIFY (%r) -> STATUS (batt=%d%%)", cmd.identity, self.battery_percent)
                actions.notify_frames.append(
                    acaia.build_gateway_status(self.battery_percent, timer_running=False)
                )

            elif isinstance(cmd, acaia.CmdGetSettings):
                if self.ble_debug:
                    log.info("BLE CMD: GET_SETTINGS (0x06)")
                actions.notify_frames.append(
                    acaia.build_gateway_status(
                        battery_percent=self.battery_percent,
                        timer_running=False if self.lm_gateway_mode else self._timer_running,
                    )
                )

            elif isinstance(cmd, acaia.CmdHeartbeat):
                if self.ble_debug:
                    log.info("BLE CMD: HEARTBEAT (0x00)")

            elif isinstance(cmd, acaia.CmdNotificationRequest):
                self.streaming_enabled = cmd.subscribe_weight
                if cmd.subscribe_weight:
                    self.stop_stream_received = False
                self.timer_events_enabled = cmd.subscribe_timer
                self.timer_interval_ticks = max(1, min(50, cmd.timer_interval_ticks))
                self._timer_tick_counter = 0
                log.info(
                    "Linea Mini NOTIFICATION_REQUEST (weight=%s, %d Hz)",
                    self.streaming_enabled,
                    int(1000 // self.stream_interval_ms),
                )
                if self.streaming_enabled:
                    if self.is_weight_fresh():
                        actions.notify_frames.append(
                            acaia.build_weight_event(self.weight_grams, self.is_stable)
                        )
                    elif self.should_emit_zero_keepalive():
                        actions.notify_frames.append(acaia.build_weight_event(0.0, True))

            elif isinstance(cmd, acaia.CmdTare):
                now = self._clock()
                if not self.is_weight_fresh() and not self.should_emit_zero_keepalive() and not self._bbt_synth.active:
                    log.warning(
                        "BOOKOO offline — ignoring Linea Mini TARE (not ACKing without live scale)"
                    )
                    continue
                if self._is_brew_cycle_active(now) and self._brew_cycle_tare_done:
                    log.info("Ignoring duplicate mid-shot Linea Mini TARE (ACK + current weight only)")
                    actions.notify_frames.append(acaia.build_ack(0x80))
                    weight_frame = self._current_weight_notify_frame()
                    if weight_frame is not None:
                        actions.notify_frames.append(weight_frame)
                    continue
                if self._is_brew_cycle_active(now):
                    self._brew_cycle_tare_done = True
                already_zeroed = (
                    self.is_weight_fresh()
                    and self.is_stable
                    and self._tare_hold_until <= now
                    and abs(self.weight_grams) <= ALREADY_TARED_THRESHOLD_G
                )
                self._last_tare_at = now
                self._tap_detector.reset()
                self._cup_tare_detector.reset()
                if self._valve_open_at is not None:
                    self._valve_max_grams = 0.0
                if self.shot_tracker is not None:
                    self.shot_tracker.on_tare()
                if already_zeroed:
                    log.info(
                        "Skip BOOKOO TARE: scale already at %.2fg (stable) — ACKed Linea Mini",
                        self.weight_grams,
                    )
                else:
                    log.info("Relay: Linea Mini TARE -> BOOKOO")
                    self.weight_grams = 0.0
                    self.flow_gps = 0.0
                    self.is_stable = True
                    self._tare_hold_until = now + TARE_HOLD_TIMEOUT_SEC
                    actions.send_bookoo_tare = True
                actions.notify_frames.append(acaia.build_ack(0x80))
                if self.is_weight_fresh() or self.should_emit_zero_keepalive():
                    actions.notify_frames.append(acaia.build_weight_event(0.0, True))

            elif isinstance(cmd, acaia.CmdTimer):
                if cmd.source.startswith("0x26"):
                    self.lm_gateway_mode = True
                if cmd.action == acaia.TimerAction.START:
                    now = self._clock()
                    if self._is_brew_cycle_active(now):
                        log.info(
                            "Ignoring duplicate mid-shot Linea Mini TIMER START (%s, ACK only)",
                            cmd.source,
                        )
                        actions.notify_frames.append(acaia.build_ack(cmd.action.ack_kind))
                        continue
                    can_bbt_offline = (
                        self.brew_by_time_enabled
                        and self.bbt_reference_profile().ready
                        and self.target_dose_g is not None
                    )
                    if not self.is_weight_fresh() and not self.should_emit_zero_keepalive() and not can_bbt_offline:
                        log.warning(
                            "BOOKOO offline — ignoring Linea Mini TIMER START (%s, not ACKing without live scale)",
                            cmd.source,
                        )
                        continue
                    if self._valve_open_at is not None:
                        self._bbt_synth.reset()
                    self._valve_open_at = now
                    self._valve_max_grams = 0.0
                    self._brew_cycle_tare_done = False
                    use_bbt = False
                    if self.brew_by_time_enabled:
                        profile = self.bbt_reference_profile()
                        if not profile.ready:
                            log.warning(
                                "Brew-by-Time skipped: need %d real BBW reference shots (have %d)",
                                profile.min_required_shots,
                                profile.reference_shots,
                            )
                        elif self.target_dose_g is None:
                            log.warning(
                                "Brew-by-Time skipped: Linea Mini has no active Dose target (switch from Continuous to Dose 1 or Dose 2)"
                            )
                        else:
                            use_bbt = True
                            if not self._bbt_synth.active:
                                self._bbt_synth.start(
                                    target_dose_g=self.target_dose_g,
                                    target_time_sec=self.brew_by_time_sec,
                                    from_first_drop=self.brew_by_time_from_first_drop,
                                    bookoo_live=self.is_weight_fresh(),
                                    profile=profile,
                                )
                                log.info(
                                    "Brew-by-Time (Experimental) active: %.1fs (%s) -> reference-shaped curve to %.1fg (cut %.1fg @ %.2f g/s)",
                                    self.brew_by_time_sec,
                                    "from 1st drop" if (self.brew_by_time_from_first_drop and self.is_weight_fresh()) else "from valve open",
                                    self.target_dose_g,
                                    self._bbt_synth.expected_cut_g,
                                    self._bbt_synth.cut_flow_gps,
                                )
                    if self.shot_tracker is not None and self.is_weight_fresh():
                        self.shot_tracker.on_valve_open(
                            self.first_drop_threshold_g,
                            brew_mode="bbt" if use_bbt else "bbw",
                            target_dose_g=self.target_dose_g,
                        )
                elif cmd.action == acaia.TimerAction.STOP:
                    if (
                        self._valve_open_at is None
                        and not self.is_weight_fresh()
                        and not self.should_emit_zero_keepalive()
                        and not self._bbt_synth.active
                    ):
                        log.info(
                            "BOOKOO offline — ignoring Linea Mini TIMER STOP (%s, no active brew cycle)",
                            cmd.source,
                        )
                        continue
                    self._bbt_synth.on_valve_close()
                    if self.shot_tracker is not None:
                        self.shot_tracker.on_valve_close()
                    is_empty_flush = False
                    flush_dur = 0.0
                    flush_max_g = 0.0
                    if self._valve_open_at is not None:
                        close_now = self._clock()
                        self._last_valve_close_at = close_now
                        flush_dur = max(0.0, close_now - self._valve_open_at)
                        flush_max_g = max(0.0, self._valve_max_grams)
                        if (
                            self.is_weight_fresh()
                            and self._valve_max_grams < EMPTY_FLUSH_MAX_GRAMS
                            and EMPTY_FLUSH_MIN_DURATION_SEC <= flush_dur <= EMPTY_FLUSH_MAX_DURATION_SEC
                        ):
                            is_empty_flush = True
                        self._valve_open_at = None
                        self._valve_max_grams = 0.0
                    self._brew_cycle_tare_done = False
                    if is_empty_flush:
                        self._awaiting_first_drop = False
                        self._first_drop_saw_zero = False
                        self._apply_timer(acaia.TimerAction.RESET)
                        log.info(
                            "Relay: Linea Mini TIMER STOP (%s, empty flush %.1fs / %.1fg) -> BOOKOO RESET",
                            cmd.source,
                            flush_dur,
                            flush_max_g,
                        )
                        actions.send_bookoo_timer = acaia.TimerAction.RESET
                        actions.reset_before_start = False
                        actions.notify_frames.append(acaia.build_ack(cmd.action.ack_kind))
                        continue
                elif cmd.action == acaia.TimerAction.RESET:
                    self._valve_open_at = None
                    self._valve_max_grams = 0.0
                    self._brew_cycle_tare_done = False
                if cmd.action == acaia.TimerAction.START and self.timer_start_on_first_drop:
                    if not self._awaiting_first_drop and not self._timer_running:
                        self._apply_timer(acaia.TimerAction.RESET)
                        self._awaiting_first_drop = True
                        self._first_drop_saw_zero = False
                        actions.send_bookoo_timer = acaia.TimerAction.RESET
                        actions.reset_before_start = False
                        log.info(
                            "Relay: Linea Mini TIMER START (%s) -> armed 1st-drop timer (>= %.1fg)",
                            cmd.source,
                            self.first_drop_threshold_g,
                        )
                    actions.notify_frames.append(acaia.build_ack(cmd.action.ack_kind))
                else:
                    self._awaiting_first_drop = False
                    self._first_drop_saw_zero = False
                    if cmd.reset_before_start:
                        self._apply_timer(acaia.TimerAction.RESET)
                    self._apply_timer(cmd.action)
                    log.info(
                        "Relay: Linea Mini TIMER %s (%s) -> BOOKOO",
                        cmd.action.label,
                        cmd.source,
                    )
                    actions.send_bookoo_timer = cmd.action
                    actions.reset_before_start = cmd.reset_before_start
                    actions.notify_frames.append(acaia.build_ack(cmd.action.ack_kind))

            elif isinstance(cmd, acaia.CmdLmExtended):
                self.lm_gateway_mode = True
                ack_kind = (cmd.p0 & 0x07) << 5
                if cmd.kind == acaia.LmExtendedKind.STOP_STREAM:
                    self.streaming_enabled = False
                    self.stop_stream_received = True
                    self._valve_open_at = None
                    self._valve_max_grams = 0.0
                    self._brew_cycle_tare_done = False
                    self._last_ready_mode = None
                    self._bbt_synth.reset()
                    log.info("Linea Mini STOP_STREAM (0x26 [6, 0, 0])")
                elif cmd.kind == acaia.LmExtendedKind.SAMPLE_RATE_CONFIG and 50 <= cmd.p2 <= 200:
                    self.stream_interval_ms = cmd.p2
                    log.info("Linea Mini set cadence: %d ms (%d Hz)", cmd.p2, int(1000 // cmd.p2))
                elif cmd.kind == acaia.LmExtendedKind.DISPLAY_CONFIG:
                    raw_tenths = (cmd.p1 << 8) | cmd.p2
                    if 50 <= raw_tenths <= 1500:
                        self.target_dose_g = round(raw_tenths / 10.0, 1)
                        log.info("Linea Mini active target dose: %.1fg", self.target_dose_g)
                elif cmd.kind == acaia.LmExtendedKind.MODE_CONFIG and cmd.p1 == 0 and cmd.p2 == 0:
                    self.target_dose_g = None
                    self._last_ready_mode = None
                if self.ble_debug:
                    log.info(
                        "BLE CMD: %s [%d, %d, %d] -> ACK(0x%02X)",
                        cmd.kind.value,
                        cmd.p0,
                        cmd.p1,
                        cmd.p2,
                        ack_kind,
                    )
                actions.notify_frames.append(acaia.build_ack(ack_kind))

            elif isinstance(cmd, acaia.CmdChecksumError):
                log.warning(
                    "BLE CHECKSUM ERR type=0x%02X [%dB]: %s",
                    cmd.msg_type,
                    len(cmd.raw),
                    cmd.raw.hex(" ").upper(),
                )

            elif isinstance(cmd, acaia.CmdUnknown):
                log.warning(
                    "BLE UNKNOWN type=0x%02X [%dB]: %s",
                    cmd.msg_type,
                    len(cmd.raw),
                    cmd.raw.hex(" ").upper(),
                )

        return actions

    def effective_stream_interval_ms(self) -> int:
        """Uses full requested rate (e.g. 20 Hz) with live BOOKOO or active BBT, 5 Hz during 0.00g idle keepalive."""
        if self.is_weight_fresh() or self._bbt_synth.active:
            return self.stream_interval_ms
        return max(self.stream_interval_ms, IDLE_KEEPALIVE_INTERVAL_MS)

    def next_stream_frames(self) -> list[bytes]:
        """Called every stream_interval_ms to emit fresh weight (and optional timer) notifications."""
        if not (self.subscribed and self.streaming_enabled):
            return []
        frames: list[bytes] = []
        synth = self._bbt_synth.sample() if self._bbt_synth.active else None
        if synth is not None:
            frames.append(acaia.build_weight_event(synth[0], synth[1]))
        elif self.is_weight_fresh():
            frames.append(acaia.build_weight_event(self.weight_grams, self.is_stable))
        elif self.should_emit_zero_keepalive():
            frames.append(acaia.build_weight_event(0.0, True))
        if self._timer_running and self.timer_events_enabled and not self.lm_gateway_mode:
            self._timer_tick_counter += 1
            if self._timer_tick_counter >= self.timer_interval_ticks:
                self._timer_tick_counter = 0
                frames.append(acaia.build_timer_event(self._timer_elapsed_tenths()))
        return frames

    def _apply_timer(self, action: acaia.TimerAction) -> None:
        now = self._clock()
        if action == acaia.TimerAction.START:
            if not self._timer_running:
                self._timer_started_at = now
                self._timer_running = True
        elif action == acaia.TimerAction.STOP:
            if self._timer_running:
                self._timer_accumulated_sec += max(0.0, now - self._timer_started_at)
                self._timer_running = False
        elif action == acaia.TimerAction.RESET:
            self._timer_running = False
            self._timer_accumulated_sec = 0.0
            self._timer_started_at = 0.0

    def _timer_elapsed_tenths(self) -> int:
        total = self._timer_accumulated_sec
        if self._timer_running:
            total += max(0.0, self._clock() - self._timer_started_at)
        return int(total * 10.0)
