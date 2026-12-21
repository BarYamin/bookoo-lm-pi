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

CUP_MIN_DELTA_G = 35.0
CUP_MAX_DELTA_G = 1200.0
CUP_MIN_ABS_SETTLED_G = 5.0
CUP_BASELINE_WINDOW = 3
CUP_BASELINE_SPAN_G = 1.5
CUP_SETTLE_BAND_G = 0.6
CUP_SETTLE_DURATION_SEC = 0.8
CUP_MAX_CANDIDATE_SEC = 4.0
CUP_COOLDOWN_SEC = 2.5


@dataclass(frozen=True)
class CupSettledEvent:
    """Represents a glass/cup placed and settled on the BOOKOO platter."""

    cup_grams: float
    settled_grams: float


class CupAutoTareDetector:
    """Detects when a glass/cup (>= 35 g) is placed and settles on the scale platter.

    Designed for 10 Hz BOOKOO streams so the glass is pre-tared before BBW begins:
    - Requires a stable baseline (`w0`, 3 frames within <= 1.5 g) before arming.
    - Triggers when weight jumps by `+35..1200 g` above `w0` and stays within `<= 0.6 g`
      band for `>= 0.8 s` while `|settled| >= 5.0 g`.
    - Rejects finger taps (return to baseline in < 0.65 s), coffee bean doses (< 35 g),
      cup lifts (negative delta), and finished espresso shots (suppressed during/after
      brew, resetting baseline cleanly to the finished shot weight).
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        min_delta_g: float = CUP_MIN_DELTA_G,
        max_delta_g: float = CUP_MAX_DELTA_G,
        min_abs_settled_g: float = CUP_MIN_ABS_SETTLED_G,
        settle_band_g: float = CUP_SETTLE_BAND_G,
        settle_duration_sec: float = CUP_SETTLE_DURATION_SEC,
        cooldown_sec: float = CUP_COOLDOWN_SEC,
    ) -> None:
        self._clock = clock
        self._min_delta_g = float(min_delta_g)
        self._max_delta_g = float(max_delta_g)
        self._min_abs_settled_g = float(min_abs_settled_g)
        self._settle_band_g = float(settle_band_g)
        self._settle_duration_sec = float(settle_duration_sec)
        self._cooldown_sec = float(cooldown_sec)

        self._idle_samples: deque[float] = deque(maxlen=CUP_BASELINE_WINDOW)
        self._baseline_g: float | None = None
        self._candidate_start: float | None = None
        self._settle_window: deque[tuple[float, float]] = deque()
        self._cooldown_until = 0.0

    def reset(self, *, clear_cooldown: bool = False) -> None:
        self._idle_samples.clear()
        self._baseline_g = None
        self._candidate_start = None
        self._settle_window.clear()
        if clear_cooldown:
            self._cooldown_until = 0.0

    def _clear_candidate(self) -> None:
        self._candidate_start = None
        self._settle_window.clear()

    def _record_idle(self, grams: float) -> None:
        self._idle_samples.append(grams)
        if len(self._idle_samples) >= CUP_BASELINE_WINDOW:
            if (max(self._idle_samples) - min(self._idle_samples)) <= CUP_BASELINE_SPAN_G:
                self._baseline_g = sum(self._idle_samples) / len(self._idle_samples)

    def feed(
        self,
        grams: float,
        *,
        now: float | None = None,
        suppressed: bool = False,
    ) -> CupSettledEvent | None:
        ts = self._clock() if now is None else float(now)

        if suppressed:
            self.reset()
            return None

        if ts < self._cooldown_until:
            self._clear_candidate()
            self._record_idle(grams)
            return None

        if self._candidate_start is not None:
            assert self._baseline_g is not None
            delta = grams - self._baseline_g
            # Dropped back down (tap or cup removed before settling) or overloaded
            if delta < (self._min_delta_g * 0.7) or delta > self._max_delta_g:
                self._clear_candidate()
                if abs(delta) > CUP_BASELINE_SPAN_G:
                    self._idle_samples.clear()
                    self._record_idle(grams)
                return None

            # Failed to settle within reasonable time (e.g. still adjusting cup)
            if (ts - self._candidate_start) > CUP_MAX_CANDIDATE_SEC:
                self._clear_candidate()
                self._idle_samples.clear()
                self._baseline_g = None
                self._record_idle(grams)
                return None

            self._settle_window.append((ts, grams))
            # Shrink from left while spread exceeds settle_band_g
            while len(self._settle_window) > 1:
                vals = [g for _, g in self._settle_window]
                if (max(vals) - min(vals)) <= self._settle_band_g:
                    break
                self._settle_window.popleft()

            if (
                len(self._settle_window) >= 4
                and (self._settle_window[-1][0] - self._settle_window[0][0]) >= self._settle_duration_sec
            ):
                settled_g = sum(g for _, g in self._settle_window) / len(self._settle_window)
                settled_delta = settled_g - self._baseline_g
                self._clear_candidate()
                if (
                    self._min_delta_g <= settled_delta <= self._max_delta_g
                    and abs(settled_g) >= self._min_abs_settled_g
                ):
                    self._idle_samples.clear()
                    self._baseline_g = None
                    self._cooldown_until = ts + self._cooldown_sec
                    return CupSettledEvent(
                        cup_grams=settled_delta,
                        settled_grams=settled_g,
                    )
                # Already near 0.0 g (e.g. identical cup returned) -> accept as baseline, no tare
                self._idle_samples.clear()
                self._baseline_g = settled_g
                self._record_idle(grams)
            return None

        # Idle state: check for positive cup placement jump
        if self._baseline_g is not None:
            delta = grams - self._baseline_g
            if self._min_delta_g <= delta <= self._max_delta_g:
                self._candidate_start = ts
                self._settle_window.clear()
                self._settle_window.append((ts, grams))
                return None
            if delta < -5.0:
                # Cup lifted -> drop old baseline so new lower level locks quickly
                self._idle_samples.clear()
                self._baseline_g = None

        self._record_idle(grams)
        return None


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
