"""Automatic espresso shot telemetry, extraction curve capture, and dial-in diagnostics."""

from __future__ import annotations

import json
import logging
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

MAX_SHOT_HISTORY = 20
FLUSH_MIN_GRAMS = 5.0
SETTLE_WINDOW_SEC = 4.0
CUP_LIFT_DROP_G = 10.0
CURVE_STEP_SEC = 0.5
MAX_CURVE_POINTS = 240
DEFAULT_FIRST_DROP_THRESHOLD_G = 0.3


@dataclass
class ShotDiagnosis:
    """Barista dial-in and channeling assessment for a completed shot."""

    tag: str
    label: str
    hint: str
    channeling_detected: bool = False


@dataclass
class ShotRecord:
    """Completed espresso shot summary and downsampled extraction curve."""

    shot_id: str
    started_at: str
    final_weight_g: float
    valve_cut_g: float
    drip_tail_g: float
    first_drop_s: Optional[float]
    valve_time_s: float
    extraction_time_s: float
    avg_flow_gps: float
    peak_flow_gps: float
    dial_in_tag: str
    dial_in_label: str
    dial_in_hint: str
    channeling_detected: bool
    curve: list[list[float]] = field(default_factory=list)

    def to_summary_dict(self) -> dict[str, Any]:
        """Compact summary (without curve array) for SSE status updates and HA attributes."""
        return {
            "id": self.shot_id,
            "started_at": self.started_at,
            "final_weight_g": self.final_weight_g,
            "valve_cut_g": self.valve_cut_g,
            "drip_tail_g": self.drip_tail_g,
            "first_drop_s": self.first_drop_s,
            "valve_time_s": self.valve_time_s,
            "extraction_time_s": self.extraction_time_s,
            "avg_flow_gps": self.avg_flow_gps,
            "peak_flow_gps": self.peak_flow_gps,
            "dial_in_tag": self.dial_in_tag,
            "dial_in_label": self.dial_in_label,
            "dial_in_hint": self.dial_in_hint,
            "channeling_detected": self.channeling_detected,
        }

    def to_dict(self) -> dict[str, Any]:
        """Full record including downsampled [t_s, grams, flow_gps] curve."""
        out = self.to_summary_dict()
        out["curve"] = self.curve
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Optional["ShotRecord"]:
        try:
            curve_raw = raw.get("curve") or []
            curve: list[list[float]] = []
            for pt in curve_raw:
                if isinstance(pt, list) and len(pt) >= 3:
                    curve.append([round(float(pt[0]), 2), round(float(pt[1]), 2), round(float(pt[2]), 2)])
            first_drop = raw.get("first_drop_s")
            return cls(
                shot_id=str(raw["id"]),
                started_at=str(raw["started_at"]),
                final_weight_g=round(float(raw["final_weight_g"]), 2),
                valve_cut_g=round(float(raw["valve_cut_g"]), 2),
                drip_tail_g=round(float(raw["drip_tail_g"]), 2),
                first_drop_s=round(float(first_drop), 2) if first_drop is not None else None,
                valve_time_s=round(float(raw["valve_time_s"]), 2),
                extraction_time_s=round(float(raw["extraction_time_s"]), 2),
                avg_flow_gps=round(float(raw["avg_flow_gps"]), 2),
                peak_flow_gps=round(float(raw["peak_flow_gps"]), 2),
                dial_in_tag=str(raw.get("dial_in_tag") or "balanced"),
                dial_in_label=str(raw.get("dial_in_label") or "Balanced"),
                dial_in_hint=str(raw.get("dial_in_hint") or ""),
                channeling_detected=bool(raw.get("channeling_detected", False)),
                curve=curve[:MAX_CURVE_POINTS],
            )
        except Exception:
            return None


def detect_channeling(
    flow_series: list[tuple[float, float]],
    first_drop_s: Optional[float],
    valve_time_s: float,
) -> bool:
    """Detects sudden mid-shot flow surges characteristic of puck channeling."""
    if not flow_series or valve_time_s <= 4.0:
        return False
    start_t = (first_drop_s if first_drop_s is not None else 0.0) + 2.0
    end_t = max(start_t, valve_time_s - 1.0)
    mid = [(t, max(0.0, f)) for t, f in flow_series if start_t <= t <= end_t]
    if len(mid) < 5:
        return False

    flows = [f for _, f in mid]
    peak_mid = max(flows)
    med = statistics.median(flows)
    if peak_mid >= 3.0 and med > 0.0 and (peak_mid / med) >= 2.0:
        return True

    # Check for a sharp >= +1.2 g/s jump within a 2.0 s window reaching >= 2.8 g/s
    for idx, (t_now, f_now) in enumerate(mid):
        if f_now < 2.8:
            continue
        window_prev = [f for t, f in mid[:idx] if (t_now - t) <= 2.0]
        if window_prev and (f_now - min(window_prev)) >= 1.2:
            return True
    return False


def classify_shot(
    final_weight_g: float,
    first_drop_s: Optional[float],
    extraction_time_s: float,
    avg_flow_gps: float,
    peak_flow_gps: float,
    channeling_detected: bool,
) -> ShotDiagnosis:
    """Classifies shot extraction quality and returns practical dial-in guidance."""
    if (
        avg_flow_gps < 0.7
        or extraction_time_s > 45.0
        or (first_drop_s is not None and first_drop_s > 12.0 and avg_flow_gps < 1.0)
    ):
        return ShotDiagnosis(
            tag="choked",
            label="Choked — Grind Coarser",
            hint="Very restricted flow; grind noticeably coarser or reduce dose slightly.",
            channeling_detected=channeling_detected,
        )

    if channeling_detected:
        return ShotDiagnosis(
            tag="channeling",
            label="Channeling Detected",
            hint=f"Mid-shot flow spiked to {peak_flow_gps:.1f} g/s; check WDT/tamp prep or grind slightly finer.",
            channeling_detected=True,
        )

    if avg_flow_gps < 1.0 or extraction_time_s > 36.0:
        return ShotDiagnosis(
            tag="slow",
            label="Slow — Grind Coarser",
            hint=f"Slow extraction ({avg_flow_gps:.2f} g/s avg); grind slightly coarser for brighter flow.",
            channeling_detected=False,
        )

    if avg_flow_gps > 2.4 or (extraction_time_s < 18.0 and final_weight_g >= 20.0):
        return ShotDiagnosis(
            tag="fast",
            label="Fast — Grind Finer",
            hint=f"Fast extraction ({avg_flow_gps:.2f} g/s avg); grind finer to slow down flow.",
            channeling_detected=False,
        )

    return ShotDiagnosis(
        tag="balanced",
        label="Balanced",
        hint=f"Steady extraction ({avg_flow_gps:.2f} g/s avg, {peak_flow_gps:.2f} g/s peak).",
        channeling_detected=False,
    )


class ShotTracker:
    """Tracks active Linea Mini brews, captures drip-tail yield, and persists shot history."""

    def __init__(
        self,
        shots_file: Optional[Path] = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        max_history: int = MAX_SHOT_HISTORY,
    ) -> None:
        self._shots_file = shots_file
        self._clock = clock
        self._wall_clock = wall_clock
        self._max_history = max(1, int(max_history))

        self._history: list[ShotRecord] = self._load_history()
        self._state: str = "idle"  # "idle" | "brewing" | "settling"

        # Active shot buffers
        self._started_mono: float = 0.0
        self._started_utc: str = ""
        self._threshold_g: float = DEFAULT_FIRST_DROP_THRESHOLD_G
        self._saw_zero: bool = False
        self._first_drop_s: Optional[float] = None
        self._valve_closed_mono: float = 0.0
        self._valve_time_s: float = 0.0
        self._valve_cut_g: float = 0.0
        self._last_grams: float = 0.0
        self._max_grams: float = 0.0
        self._peak_flow_gps: float = 0.0
        self._last_curve_t: float = -CURVE_STEP_SEC
        self._curve: list[list[float]] = []
        self._flow_series: list[tuple[float, float]] = []

    @property
    def is_active(self) -> bool:
        return self._state != "idle"

    @property
    def last_shot(self) -> Optional[ShotRecord]:
        return self._history[0] if self._history else None

    def last_shot_summary(self) -> Optional[dict[str, Any]]:
        shot = self.last_shot
        return shot.to_summary_dict() if shot is not None else None

    def get_history(self) -> list[dict[str, Any]]:
        return [shot.to_dict() for shot in self._history]

    def clear_history(self) -> None:
        self._history.clear()
        self._save_history()
        log.info("Cleared shot history")

    def on_valve_open(self, first_drop_threshold_g: float = DEFAULT_FIRST_DROP_THRESHOLD_G) -> None:
        """Called when Linea Mini opens brew valve (TIMER_START)."""
        if self._state == "brewing":
            # Ignore duplicate TIMER_START retries while brew is already underway
            return
        if self._state == "settling":
            self._finalize(self._max_grams)

        now = self._clock()
        self._state = "brewing"
        self._started_mono = now
        self._started_utc = self._wall_clock().strftime("%Y-%m-%dT%H:%M:%SZ")
        self._threshold_g = max(0.1, min(2.0, float(first_drop_threshold_g)))
        self._saw_zero = False
        self._first_drop_s = None
        self._valve_closed_mono = 0.0
        self._valve_time_s = 0.0
        self._valve_cut_g = 0.0
        self._last_grams = 0.0
        self._max_grams = 0.0
        self._peak_flow_gps = 0.0
        self._last_curve_t = -CURVE_STEP_SEC
        self._curve = []
        self._flow_series = []

    def on_tare(self) -> None:
        """Called when Linea Mini tares the scale at brew start."""
        if self._state == "brewing" and self._first_drop_s is None:
            self._saw_zero = False
            self._last_grams = 0.0
            self._max_grams = 0.0
            self._peak_flow_gps = 0.0
            self._curve = []
            self._flow_series = []
            self._last_curve_t = -CURVE_STEP_SEC

    def on_sample(self, grams: float, flow_gps: float) -> Optional[ShotRecord]:
        """Feeds a live BOOKOO sample (10 Hz). Returns ShotRecord if a shot just finalized."""
        if self._state == "idle":
            return None

        now = self._clock()
        elapsed = max(0.0, now - self._started_mono)
        clean_flow = max(0.0, float(flow_gps or 0.0))

        if self._state == "brewing":
            zero_band = min(0.25, max(0.08, self._threshold_g - 0.05))
            if not self._saw_zero:
                if abs(grams) <= zero_band:
                    self._saw_zero = True
                else:
                    return None

            clamped_g = max(0.0, float(grams))
            self._last_grams = clamped_g
            if clamped_g > self._max_grams:
                self._max_grams = clamped_g

            if self._first_drop_s is None and clamped_g >= self._threshold_g:
                self._first_drop_s = round(elapsed, 2)

            if self._first_drop_s is not None:
                if clean_flow > self._peak_flow_gps:
                    self._peak_flow_gps = clean_flow
                self._flow_series.append((elapsed, clean_flow))

            self._append_curve(elapsed, clamped_g, clean_flow)
            return None

        # Settling window after valve close: capture drip-tail while guarding against early cup lift
        if self._max_grams >= FLUSH_MIN_GRAMS and (self._max_grams - grams) >= CUP_LIFT_DROP_G:
            return self._finalize(self._max_grams)

        clamped_g = max(0.0, float(grams))
        self._last_grams = clamped_g
        if clamped_g > self._max_grams:
            self._max_grams = clamped_g
        self._append_curve(elapsed, clamped_g, clean_flow)

        if (now - self._valve_closed_mono) >= SETTLE_WINDOW_SEC:
            return self._finalize(max(self._last_grams, self._valve_cut_g))
        return None

    def on_valve_close(self) -> Optional[ShotRecord]:
        """Called when Linea Mini closes brew valve (TIMER_STOP)."""
        if self._state != "brewing":
            return None

        now = self._clock()
        self._valve_closed_mono = now
        self._valve_time_s = round(max(0.0, now - self._started_mono), 2)
        self._valve_cut_g = round(max(0.0, self._last_grams), 2)
        if self._valve_cut_g > self._max_grams:
            self._max_grams = self._valve_cut_g

        # Empty flush short-circuit: no yield and no 1st drop
        if self._max_grams < 1.0 and self._first_drop_s is None:
            self._state = "idle"
            return None

        self._state = "settling"
        return None

    def tick(self) -> Optional[ShotRecord]:
        """Periodic check to finalize a settling shot even if BOOKOO stops sending frames."""
        if self._state == "settling" and (self._clock() - self._valve_closed_mono) >= SETTLE_WINDOW_SEC:
            return self._finalize(max(self._last_grams, self._valve_cut_g))
        return None

    def on_scale_disconnected(self) -> Optional[ShotRecord]:
        """Finalizes an in-flight settling shot cleanly if BOOKOO powers off early."""
        if self._state == "settling":
            return self._finalize(max(self._max_grams, self._valve_cut_g))
        self._state = "idle"
        return None

    def _append_curve(self, elapsed: float, grams: float, flow_gps: float) -> None:
        if len(self._curve) >= MAX_CURVE_POINTS:
            return
        if (elapsed - self._last_curve_t) >= CURVE_STEP_SEC or not self._curve:
            self._last_curve_t = elapsed
            self._curve.append([round(elapsed, 2), round(grams, 2), round(flow_gps, 2)])

    def _finalize(self, settled_grams: float) -> Optional[ShotRecord]:
        self._state = "idle"
        final_g = round(max(0.0, settled_grams), 2)
        if final_g < FLUSH_MIN_GRAMS:
            log.debug("Shot tracker: ignored flush (%.2fg < %.1fg)", final_g, FLUSH_MIN_GRAMS)
            return None

        valve_cut = round(min(final_g, max(0.0, self._valve_cut_g)), 2)
        drip_tail = round(max(0.0, final_g - valve_cut), 2)
        valve_s = round(max(0.1, self._valve_time_s), 2)
        if self._first_drop_s is not None and valve_s > self._first_drop_s:
            extraction_s = round(valve_s - self._first_drop_s, 2)
        else:
            extraction_s = valve_s

        avg_flow = round(final_g / max(0.1, extraction_s), 2)
        peak_flow = round(max(self._peak_flow_gps, avg_flow), 2)
        channeling = detect_channeling(self._flow_series, self._first_drop_s, valve_s)
        diag = classify_shot(
            final_weight_g=final_g,
            first_drop_s=self._first_drop_s,
            extraction_time_s=extraction_s,
            avg_flow_gps=avg_flow,
            peak_flow_gps=peak_flow,
            channeling_detected=channeling,
        )

        record = ShotRecord(
            shot_id=self._started_utc,
            started_at=self._started_utc,
            final_weight_g=final_g,
            valve_cut_g=valve_cut,
            drip_tail_g=drip_tail,
            first_drop_s=self._first_drop_s,
            valve_time_s=valve_s,
            extraction_time_s=extraction_s,
            avg_flow_gps=avg_flow,
            peak_flow_gps=peak_flow,
            dial_in_tag=diag.tag,
            dial_in_label=diag.label,
            dial_in_hint=diag.hint,
            channeling_detected=diag.channeling_detected,
            curve=list(self._curve),
        )
        self._history.insert(0, record)
        if len(self._history) > self._max_history:
            self._history = self._history[: self._max_history]
        self._save_history()
        log.info(
            "Shot recorded: %.1fg (cut %.1fg + %.1fg drip) in %.1fs (1st drop %s, %.2f g/s avg, %.2f g/s peak) -> %s",
            record.final_weight_g,
            record.valve_cut_g,
            record.drip_tail_g,
            record.extraction_time_s,
            f"{record.first_drop_s:.1f}s" if record.first_drop_s is not None else "n/a",
            record.avg_flow_gps,
            record.peak_flow_gps,
            record.dial_in_label,
        )
        return record

    def _load_history(self) -> list[ShotRecord]:
        if not self._shots_file or not self._shots_file.exists():
            return []
        try:
            raw = json.loads(self._shots_file.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return []
            loaded: list[ShotRecord] = []
            for item in raw:
                if isinstance(item, dict):
                    rec = ShotRecord.from_dict(item)
                    if rec is not None:
                        loaded.append(rec)
            return loaded[: self._max_history]
        except Exception as exc:
            log.debug("Could not load shot history from %s: %s", self._shots_file, exc)
            return []

    def _save_history(self) -> None:
        if not self._shots_file:
            return
        try:
            self._shots_file.parent.mkdir(parents=True, exist_ok=True)
            payload = [shot.to_dict() for shot in self._history]
            self._shots_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception as exc:
            log.debug("Could not persist shot history to %s: %s", self._shots_file, exc)
