"""Platter tap gesture detector for 10 Hz BOOKOO scale weight streams."""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)

TAP_THRESHOLD_G = 15.0
TAP_MAX_PEAK_G = 1500.0
TAP_RETURN_BAND_G = 3.5
TAP_BASELINE_WINDOW = 3
TAP_BASELINE_SPAN_G = 1.5
TAP_MAX_PULSE_SEC = 0.65
TAP_MIN_INTER_SEC = 0.15
TAP_MAX_INTER_SEC = 1.15
TAP_MAX_TOTAL_SPAN_SEC = 2.6
TAP_COOLDOWN_SEC = 2.5
TAP_LIFT_ABORT_G = 10.0


@dataclass(frozen=True)
class TapGestureEvent:
    """Represents a recognized platter tap gesture."""

    gesture: str
    peaks_g: tuple[float, ...]
    span_s: float


class PlatterTapDetector:
    """Detects intentional triple-taps on the BOOKOO platter while rejecting cups, lifts, and wipes.

    Designed for the BOOKOO Mini/Ultra ~10 Hz weight stream:
    - Tracks a short rolling stable baseline (`w0`, 3 frames within <= 1.5 g span).
    - A qualifying tap is a sharp positive impulse (`>= 15 g` above `w0`, `< 1500 g`)
      that returns within `+-3.5 g` of `w0` in `<= 0.65 s`.
    - Placing a cup stays elevated past `0.65 s` and is rejected; lifting a cup drops
      negative and is rejected; leaning/wiping exceeds `0.65 s` and is rejected.
    - Three qualifying taps separated by `0.15..1.15 s` (total span `<= 2.6 s`) emit
      a ``triple_tap`` event followed by a `2.5 s` cooldown.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        threshold_g: float = TAP_THRESHOLD_G,
        return_band_g: float = TAP_RETURN_BAND_G,
        max_pulse_sec: float = TAP_MAX_PULSE_SEC,
        min_inter_sec: float = TAP_MIN_INTER_SEC,
        max_inter_sec: float = TAP_MAX_INTER_SEC,
        max_total_span_sec: float = TAP_MAX_TOTAL_SPAN_SEC,
        cooldown_sec: float = TAP_COOLDOWN_SEC,
    ) -> None:
        self._clock = clock
        self._threshold_g = float(threshold_g)
        self._return_band_g = float(return_band_g)
        self._max_pulse_sec = float(max_pulse_sec)
        self._min_inter_sec = float(min_inter_sec)
        self._max_inter_sec = float(max_inter_sec)
        self._max_total_span_sec = float(max_total_span_sec)
        self._cooldown_sec = float(cooldown_sec)

        self._idle_samples: deque[float] = deque(maxlen=TAP_BASELINE_WINDOW)
        self._baseline_g: float | None = None
        self._in_pulse = False
        self._pulse_start = 0.0
        self._pulse_peak = 0.0
        self._tap_starts: list[float] = []
        self._tap_peaks: list[float] = []
        self._cooldown_until = 0.0

    def reset(self, *, clear_cooldown: bool = False) -> None:
        """Clears baseline and in-flight tap state (called on brew, tare, or disconnect)."""
        self._idle_samples.clear()
        self._baseline_g = None
        self._in_pulse = False
        self._pulse_start = 0.0
        self._pulse_peak = 0.0
        self._tap_starts.clear()
        self._tap_peaks.clear()
        if clear_cooldown:
            self._cooldown_until = 0.0

    def _clear_sequence(self) -> None:
        self._in_pulse = False
        self._pulse_start = 0.0
        self._pulse_peak = 0.0
        self._tap_starts.clear()
        self._tap_peaks.clear()

    def _record_idle(self, grams: float) -> None:
        self._idle_samples.append(grams)
        if len(self._idle_samples) >= TAP_BASELINE_WINDOW:
            if (max(self._idle_samples) - min(self._idle_samples)) <= TAP_BASELINE_SPAN_G:
                self._baseline_g = sum(self._idle_samples) / len(self._idle_samples)

    def feed(
        self,
        grams: float,
        *,
        now: float | None = None,
        suppressed: bool = False,
    ) -> TapGestureEvent | None:
        """Processes one weight sample and returns a TapGestureEvent when triple-tap completes."""
        ts = self._clock() if now is None else float(now)

        if suppressed:
            self.reset()
            return None

        if ts < self._cooldown_until:
            self._clear_sequence()
            self._record_idle(grams)
            return None

        # Expire stale partial tap sequence between taps
        if self._tap_starts and not self._in_pulse:
            if (ts - self._tap_starts[-1]) > self._max_inter_sec:
                self._clear_sequence()

        if self._in_pulse:
            assert self._baseline_g is not None
            delta = grams - self._baseline_g
            if delta > self._pulse_peak:
                self._pulse_peak = delta

            # Overload or cup lifted mid-pulse -> abort sequence
            if delta > TAP_MAX_PEAK_G or delta < -TAP_LIFT_ABORT_G:
                self._clear_sequence()
                self._idle_samples.clear()
                self._baseline_g = None
                self._record_idle(grams)
                return None

            # Pulse lasted too long (cup placement / leaning / wiping) -> abort
            pulse_dur = ts - self._pulse_start
            if pulse_dur > self._max_pulse_sec:
                self._clear_sequence()
                self._idle_samples.clear()
                self._baseline_g = None
                self._record_idle(grams)
                return None

            # Returned near baseline -> tap completed!
            if abs(delta) <= self._return_band_g:
                tap_start = self._pulse_start
                tap_peak = self._pulse_peak
                self._in_pulse = False
                self._pulse_start = 0.0
                self._pulse_peak = 0.0

                if self._tap_starts:
                    gap = tap_start - self._tap_starts[-1]
                    if gap < self._min_inter_sec:
                        # Load-cell bounce too close to previous tap -> ignore bounce
                        return None
                    if gap > self._max_inter_sec or (tap_start - self._tap_starts[0]) > self._max_total_span_sec:
                        self._tap_starts = [tap_start]
                        self._tap_peaks = [tap_peak]
                    else:
                        self._tap_starts.append(tap_start)
                        self._tap_peaks.append(tap_peak)
                else:
                    self._tap_starts.append(tap_start)
                    self._tap_peaks.append(tap_peak)

                log.debug(
                    "Platter tap %d/3 (peak=+%.1fg, dur=%.2fs, baseline=%.1fg)",
                    len(self._tap_starts),
                    tap_peak,
                    pulse_dur,
                    self._baseline_g,
                )

                if len(self._tap_starts) >= 3:
                    span_s = max(0.0, self._tap_starts[-1] - self._tap_starts[0])
                    evt = TapGestureEvent(
                        gesture="triple_tap",
                        peaks_g=tuple(self._tap_peaks[:3]),
                        span_s=span_s,
                    )
                    self._clear_sequence()
                    self._cooldown_until = ts + self._cooldown_sec
                    self._idle_samples.clear()
                    self._record_idle(grams)
                    return evt
            return None

        # Not currently in a pulse
        if self._baseline_g is not None:
            delta = grams - self._baseline_g
            if self._threshold_g <= delta <= TAP_MAX_PEAK_G:
                self._in_pulse = True
                self._pulse_start = ts
                self._pulse_peak = delta
                return None
            if self._tap_starts:
                # Between taps: keep baseline frozen unless cup was lifted or major drift occurred
                if delta < -TAP_LIFT_ABORT_G:
                    self._clear_sequence()
                    self._idle_samples.clear()
                    self._baseline_g = None
                    self._record_idle(grams)
                return None

        # Idle baseline tracking
        self._record_idle(grams)
        return None
