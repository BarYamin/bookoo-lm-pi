"""Automatic espresso shot telemetry, extraction curve capture, and dial-in diagnostics."""

from __future__ import annotations

import csv
import html
import io
import json
import logging
import math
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
INITIAL_SURGE_WINDOW_SEC = 2.0

BBT_MIN_REFERENCE_SHOTS = 3
BBT_MIN_TIME_SEC = 5.0
BBT_MAX_TIME_SEC = 60.0
BBT_DEFAULT_TIME_SEC = 28.0
BBT_DRIP_REPLAY_SEC = 1.5
BBT_POST_STOP_HOLD_SEC = 4.0
BBT_FIRST_DROP_FALLBACK_SEC = 15.0
BBT_DISCLAIMER = (
    "Experimental: streams a synthetic reference-shaped weight curve to the Linea Mini so it "
    "stops at your target time while landing on your active Dose target (0.0 g error). Requires "
    "Dose 1 or Dose 2 mode (not Continuous). Although shaped from your real BBW shots to preserve "
    "La Marzocco's adaptive drip predictor, synthetic curves may still affect drip prediction — "
    "monitor your next BBW shot after switching back."
)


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
    brew_mode: str = "bbw"
    target_dose_g: Optional[float] = None
    yield_error_g: Optional[float] = None
    flow_source: Optional[str] = None
    initial_surge_gps: Optional[float] = None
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
            "initial_surge_gps": self.initial_surge_gps,
            "dial_in_tag": self.dial_in_tag,
            "dial_in_label": self.dial_in_label,
            "dial_in_hint": self.dial_in_hint,
            "channeling_detected": self.channeling_detected,
            "brew_mode": self.brew_mode,
            "target_dose_g": self.target_dose_g,
            "yield_error_g": self.yield_error_g,
            "flow_source": self.flow_source,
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
            target_dose = raw.get("target_dose_g")
            yield_err = raw.get("yield_error_g")
            initial_surge = raw.get("initial_surge_gps")
            mode = str(raw.get("brew_mode") or "bbw").strip().lower()
            if mode not in ("bbw", "bbt"):
                mode = "bbw"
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
                brew_mode=mode,
                target_dose_g=round(float(target_dose), 1) if target_dose is not None else None,
                yield_error_g=round(float(yield_err), 2) if yield_err is not None else None,
                flow_source=str(raw["flow_source"]) if raw.get("flow_source") else None,
                initial_surge_gps=round(float(initial_surge), 2) if initial_surge is not None else None,
                curve=curve[:MAX_CURVE_POINTS],
            )
        except Exception:
            return None


@dataclass
class BbtReferenceProfile:
    """Learned extraction shape & cutoff physics from real BBW shots (never synthetic BBT)."""

    reference_shots: int
    min_required_shots: int
    ready: bool
    median_lead_time_s: float
    median_cut_flow_gps: float
    median_drip_tail_g: float
    normalized_curve: list[tuple[float, float]]

    def to_status_dict(self) -> dict[str, Any]:
        remaining = max(0, self.min_required_shots - self.reference_shots)
        if self.ready:
            reason = (
                f"Ready ({self.reference_shots} real BBW shots · "
                f"~{self.median_lead_time_s:.2f}s lead, {self.median_cut_flow_gps:.1f} g/s cutoff)"
            )
        else:
            plural = "shot" if remaining == 1 else "shots"
            reason = (
                f"Gathering BBW data ({self.reference_shots}/{self.min_required_shots} real BBW shots) — "
                f"pull {remaining} more Brew-by-Weight {plural} so the bridge learns your cutoff flow & drip-tail."
            )
        return {
            "ready": self.ready,
            "reference_shots": self.reference_shots,
            "min_reference_shots": self.min_required_shots,
            "learned_lead_time_s": round(self.median_lead_time_s, 2) if self.ready else None,
            "learned_cut_flow_gps": round(self.median_cut_flow_gps, 2) if self.ready else None,
            "learned_drip_tail_g": round(self.median_drip_tail_g, 2) if self.ready else None,
            "status_text": reason,
            "disclaimer": BBT_DISCLAIMER,
        }


class BbtCurveSynthesizer:
    """Generates a reference-shaped synthetic weight curve + 0.0g-error drip-tail for Brew-by-Time."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._state: str = "idle"  # "idle" | "waiting_first_drop" | "ramping" | "settling"
        self._started_mono: float = 0.0
        self._count_started_mono: float = 0.0
        self._stop_mono: float = 0.0
        self._target_dose_g: float = 36.0
        self._target_time_sec: float = BBT_DEFAULT_TIME_SEC
        self._expected_cut_g: float = 34.0
        self._cut_flow_gps: float = 2.0
        self._curve: list[tuple[float, float]] = [(0.0, 0.0), (1.0, 1.0)]
        self._current_g: float = 0.0
        self._stop_g: float = 0.0

    @property
    def active(self) -> bool:
        return self._state != "idle"

    @property
    def expected_cut_g(self) -> float:
        return self._expected_cut_g

    @property
    def cut_flow_gps(self) -> float:
        return self._cut_flow_gps

    def start(
        self,
        target_dose_g: float,
        target_time_sec: float,
        from_first_drop: bool,
        bookoo_live: bool,
        profile: BbtReferenceProfile,
    ) -> None:
        now = self._clock()
        self._started_mono = now
        self._count_started_mono = now
        self._stop_mono = 0.0
        self._target_dose_g = max(5.0, float(target_dose_g))
        self._target_time_sec = max(BBT_MIN_TIME_SEC, min(BBT_MAX_TIME_SEC, float(target_time_sec)))
        self._curve = list(profile.normalized_curve) if len(profile.normalized_curve) >= 2 else [(0.0, 0.0), (1.0, 1.0)]

        # Solve expected_cut_g against the curve's actual synthetic end-slope at target_time_sec so
        # target_dose_g - expected_cut_g == lead_time_s * synthetic_end_flow across short & long shots.
        lead_time_s = max(0.4, min(1.8, float(profile.median_lead_time_s)))
        end_slope = self._normalized_end_slope()
        denom = 1.0 + (lead_time_s * end_slope) / max(1.0, self._target_time_sec)
        raw_cut_g = self._target_dose_g / denom
        max_lead_g = min(4.5, max(1.0, self._target_dose_g * 0.25))
        self._expected_cut_g = max(
            5.0,
            min(self._target_dose_g - 0.5, max(self._target_dose_g - max_lead_g, raw_cut_g)),
        )
        synth_end_flow = end_slope * (self._expected_cut_g / max(1.0, self._target_time_sec))
        self._cut_flow_gps = max(0.6, min(3.5, synth_end_flow))
        self._current_g = 0.0
        self._stop_g = 0.0
        self._state = "waiting_first_drop" if (from_first_drop and bookoo_live) else "ramping"

    def on_first_drop(self) -> None:
        if self._state == "waiting_first_drop":
            self._count_started_mono = self._clock()
            self._state = "ramping"

    def on_valve_close(self) -> None:
        if self._state in ("waiting_first_drop", "ramping"):
            self._stop_mono = self._clock()
            self._stop_g = self._current_g
            self._state = "settling"

    def reset(self) -> None:
        self._state = "idle"
        self._current_g = 0.0

    def sample(self) -> Optional[tuple[float, bool]]:
        """Returns (synthetic_grams, is_stable) while BBT is active, else None."""
        if self._state == "idle":
            return None
        now = self._clock()

        if self._state == "waiting_first_drop":
            if (now - self._started_mono) >= BBT_FIRST_DROP_FALLBACK_SEC:
                self._count_started_mono = now
                self._state = "ramping"
            else:
                self._current_g = 0.0
                return (0.0, True)

        if self._state == "ramping":
            elapsed = max(0.0, now - self._count_started_mono)
            if elapsed <= self._target_time_sec:
                u = elapsed / max(0.1, self._target_time_sec)
                w = self._interp_curve(u) * self._expected_cut_g
            else:
                # Gentle post-target ramp at learned cutoff flow until Linea Mini sends TIMER_STOP
                over_s = elapsed - self._target_time_sec
                w = min(self._target_dose_g + 1.5, self._expected_cut_g + over_s * self._cut_flow_gps)
            self._current_g = round(max(0.0, w), 2)
            return (self._current_g, self._current_g < 0.05)

        # Settling after TIMER_STOP: replay smooth 1.5s exponential drip-tail to exact target_dose_g
        dt = max(0.0, now - self._stop_mono)
        if dt < BBT_DRIP_REPLAY_SEC:
            delta = self._target_dose_g - self._stop_g
            w = self._target_dose_g - delta * math.exp(-dt / 0.45)
            self._current_g = round(max(0.0, w), 2)
            return (self._current_g, False)
        if dt < (BBT_DRIP_REPLAY_SEC + BBT_POST_STOP_HOLD_SEC):
            self._current_g = round(self._target_dose_g, 2)
            return (self._current_g, True)

        self._state = "idle"
        return None

    def _normalized_end_slope(self) -> float:
        """Dimensionless end slope dY/dU over the final 15% of the normalized curve."""
        y_end = self._interp_curve(1.0)
        y_prev = self._interp_curve(0.85)
        return max(0.5, min(2.5, (y_end - y_prev) / 0.15))

    def _interp_curve(self, u: float) -> float:
        clamped_u = max(0.0, min(1.0, u))
        pts = self._curve
        if clamped_u <= pts[0][0]:
            return pts[0][1]
        for idx in range(1, len(pts)):
            u1, y1 = pts[idx]
            if clamped_u <= u1:
                u0, y0 = pts[idx - 1]
                span = max(1e-6, u1 - u0)
                frac = (clamped_u - u0) / span
                return max(0.0, min(1.0, y0 + frac * (y1 - y0)))
        return pts[-1][1]


def _split_peak_and_surge(
    flow_series: list[tuple[float, float]],
    first_drop_s: Optional[float],
    valve_time_s: float,
    avg_flow: float,
    fallback_peak: float = 0.0,
) -> tuple[float, Optional[float]]:
    """Separates steady-state peak flow (after INITIAL_SURGE_WINDOW_SEC) from initial first-drop surge."""
    if not flow_series:
        return (round(max(fallback_peak, avg_flow), 2), None)

    active = [
        (t, max(0.0, float(f)))
        for t, f in flow_series
        if (first_drop_s is None or t >= first_drop_s - 0.05) and t <= valve_time_s + 0.05
    ]
    if not active:
        return (round(max(fallback_peak, avg_flow), 2), None)

    if first_drop_s is None:
        peak = round(max(max(f for _, f in active), avg_flow), 2)
        return (peak, None)

    surge_end = first_drop_s + INITIAL_SURGE_WINDOW_SEC
    surge_vals = [f for t, f in active if t < surge_end]
    steady_vals = [f for t, f in active if t >= surge_end]

    initial_surge = round(max(surge_vals), 2) if surge_vals else None
    if steady_vals:
        steady_peak = round(max(max(steady_vals), avg_flow), 2)
    else:
        steady_peak = round(max(max(f for _, f in active), avg_flow), 2)
    return (steady_peak, initial_surge)


def detect_channeling(
    flow_series: list[tuple[float, float]],
    first_drop_s: Optional[float],
    valve_time_s: float,
) -> bool:
    """Detects sudden mid-shot flow surges characteristic of puck channeling."""
    if not flow_series or valve_time_s <= 4.0:
        return False
    start_t = (first_drop_s if first_drop_s is not None else 0.0) + INITIAL_SURGE_WINDOW_SEC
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


def _compute_highres_flow(
    curve_points: list[list[float]],
    weight_series: list[tuple[float, float]],
    first_drop_s: Optional[float],
    valve_time_s: float,
) -> list[float]:
    """Computes physical flow (g/s) via centered ±0.5s OLS regression on the full 10 Hz weight stream."""
    if not curve_points:
        return []
    fd = float(first_drop_s) if first_drop_s is not None else None
    vc = float(valve_time_s or 0.0)
    out: list[float] = []

    def _window_pts(t: float, half_win: float, post_cut: bool) -> list[tuple[float, float]]:
        pts: list[tuple[float, float]] = []
        for tj, wj in weight_series:
            if abs(tj - t) > half_win:
                continue
            if not post_cut and vc > 0.0 and tj > (vc + 0.05):
                continue
            if not post_cut and fd is not None and tj < (fd - 0.15):
                continue
            if post_cut and tj < (vc - 0.05):
                continue
            pts.append((tj, wj))
        return pts

    for pt in curve_points:
        t = float(pt[0])
        w = float(pt[1])
        fallback = max(0.0, float(pt[2])) if len(pt) >= 3 else 0.0
        if w <= 0.05 and (fd is None or t < fd):
            out.append(0.0)
            continue
        post_cut = vc > 0.0 and t > (vc + 0.05)
        pts = _window_pts(t, 0.5, post_cut)
        if len(pts) < 4:
            pts = _window_pts(t, 1.0, post_cut)
        if len(pts) >= 2:
            mt = sum(p[0] for p in pts) / len(pts)
            mw = sum(p[1] for p in pts) / len(pts)
            den = sum((p[0] - mt) ** 2 for p in pts)
            if den > 1e-6:
                num = sum((p[0] - mt) * (p[1] - mw) for p in pts)
                out.append(max(0.0, num / den))
                continue
        out.append(fallback)
    return out


def _derive_flow_series(
    times: list[float],
    raw_w: list[float],
    raw_f: list[float],
    first_drop_s: Optional[float],
    valve_time_s: float,
    flow_source: Optional[str] = None,
) -> list[float]:
    """Returns 10 Hz regression flow directly when available; else ±1.0s OLS fallback (no extra smoothing)."""
    n = len(times)
    if flow_source == "10hz_reg":
        return [max(0.0, float(f)) for f in raw_f]
    if n < 2:
        return list(raw_f)
    out = [0.0] * n
    fd = float(first_drop_s) if first_drop_s is not None else None
    vc = float(valve_time_s or 0.0)

    for i in range(n):
        t = times[i]
        if raw_w[i] <= 0.05 and (fd is None or t < fd):
            out[i] = 0.0
            continue
        post_cut = vc > 0.0 and t > (vc + 0.05)
        half_win = 0.75 if post_cut else 1.0
        pts: list[tuple[float, float]] = []
        for j in range(n):
            tj = times[j]
            if abs(tj - t) > half_win:
                continue
            if not post_cut and vc > 0.0 and tj > (vc + 0.05):
                continue
            if not post_cut and fd is not None and tj < (fd - 0.5):
                continue
            if post_cut and tj < (vc - 0.1):
                continue
            pts.append((tj, raw_w[j]))
        if len(pts) >= 2:
            mt = sum(p[0] for p in pts) / len(pts)
            mw = sum(p[1] for p in pts) / len(pts)
            den = sum((p[0] - mt) ** 2 for p in pts)
            if den > 1e-6:
                num = sum((p[0] - mt) * (p[1] - mw) for p in pts)
                out[i] = max(0.0, num / den)
            else:
                out[i] = max(0.0, raw_f[i]) if i < len(raw_f) else 0.0
        else:
            out[i] = max(0.0, raw_f[i]) if i < len(raw_f) else 0.0
    return out


def _build_smooth_svg_path(pts: list[tuple[float, float]], min_y: float, max_y: float) -> str:
    """Builds a Fritsch-Carlson monotone cubic Hermite SVG path (zero corner overshoot)."""
    n = len(pts)
    if n == 0:
        return ""
    if n == 1:
        return f"M{pts[0][0]:.1f},{pts[0][1]:.1f}"

    def _clamp(y: float) -> float:
        return max(min_y, min(max_y, y))

    dx: list[float] = []
    m: list[float] = []
    for i in range(n - 1):
        h = max(1e-4, pts[i + 1][0] - pts[i][0])
        dx.append(h)
        m.append((pts[i + 1][1] - pts[i][1]) / h)

    tangents = [0.0] * n
    tangents[0] = m[0]
    tangents[n - 1] = m[n - 2]
    for i in range(1, n - 1):
        if m[i - 1] * m[i] <= 0.0:
            tangents[i] = 0.0
        else:
            w1 = dx[i - 1] + 2.0 * dx[i]
            w2 = 2.0 * dx[i - 1] + dx[i]
            tangents[i] = (w1 + w2) / (w1 / m[i - 1] + w2 / m[i])

    for i in range(n - 1):
        if abs(m[i]) < 1e-6:
            tangents[i] = 0.0
            tangents[i + 1] = 0.0
        else:
            a = tangents[i] / m[i]
            b = tangents[i + 1] / m[i]
            s = a * a + b * b
            if s > 9.0:
                t = 3.0 / math.sqrt(s)
                tangents[i] = t * a * m[i]
                tangents[i + 1] = t * b * m[i]

    parts = [f"M{pts[0][0]:.1f},{pts[0][1]:.1f}"]
    for i in range(n - 1):
        h = dx[i] / 3.0
        c1x = pts[i][0] + h
        c1y = _clamp(pts[i][1] + tangents[i] * h)
        c2x = pts[i + 1][0] - h
        c2y = _clamp(pts[i + 1][1] - tangents[i + 1] * h)
        parts.append(f"C{c1x:.1f},{c1y:.1f} {c2x:.1f},{c2y:.1f} {pts[i + 1][0]:.1f},{pts[i + 1][1]:.1f}")
    return " ".join(parts)


def render_shots_csv(shots: list[dict[str, Any]]) -> str:
    """Renders recorded shot summaries as RFC-4180 CSV for spreadsheet / coffee-tracker export."""
    columns = [
        "started_at",
        "brew_mode",
        "final_weight_g",
        "target_dose_g",
        "yield_error_g",
        "valve_cut_g",
        "drip_tail_g",
        "first_drop_s",
        "valve_time_s",
        "extraction_time_s",
        "avg_flow_gps",
        "peak_flow_gps",
        "initial_surge_gps",
        "dial_in_tag",
        "dial_in_label",
        "channeling_detected",
        "flow_source",
    ]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(columns)
    for shot in shots or []:
        if not isinstance(shot, dict):
            continue
        writer.writerow(["" if shot.get(col) is None else shot.get(col) for col in columns])
    return buf.getvalue()


def render_shot_svg(shot: Optional[dict[str, Any]]) -> str:
    """Renders a self-contained dark-mode extraction curve SVG for Home Assistant Image entities."""
    W, H = 480, 210
    if not shot or not isinstance(shot, dict) or not (shot.get("curve") or []):
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}">'
            f'<rect width="{W}" height="{H}" rx="12" fill="#141920"/>'
            f'<rect x="0.5" y="0.5" width="{W - 1}" height="{H - 1}" rx="12" fill="none" stroke="#26303d"/>'
            f'<text x="240" y="96" fill="#cfd8dc" font-size="14" font-weight="600" font-family="sans-serif" text-anchor="middle">Last Shot Extraction Curve</text>'
            f'<text x="240" y="120" fill="#78909c" font-size="11.5" font-family="sans-serif" text-anchor="middle">Pull an espresso shot (&gt;= 5 g) to record your first curve</text>'
            f"</svg>"
        )

    curve = [pt for pt in (shot.get("curve") or []) if isinstance(pt, list) and len(pt) >= 3]
    pad_l, pad_r, pad_t, pad_b = 14.0, 14.0, 56.0, 32.0
    plot_w = W - pad_l - pad_r
    plot_h = H - pad_t - pad_b
    base_y = H - pad_b

    valve_s = float(shot.get("valve_time_s") or 0.0)
    final_g = float(shot.get("final_weight_g") or 0.0)
    ext_s = float(shot.get("extraction_time_s") or valve_s)
    first_drop = shot.get("first_drop_s")
    target_g = shot.get("target_dose_g")
    yield_err = shot.get("yield_error_g")
    tag = str(shot.get("dial_in_tag") or "balanced")
    label = html.escape(str(shot.get("dial_in_label") or "Balanced"))

    badge_colors = {
        "balanced": ("#142a1b", "#2e7d32", "#a5d6a7"),
        "fast": ("#2b2412", "#8d6e1f", "#ffd54f"),
        "slow": ("#132536", "#1e6ea8", "#4fc3f7"),
        "channeling": ("#2d1618", "#8e2c32", "#ef9a9a"),
        "choked": ("#2d1618", "#8e2c32", "#ef9a9a"),
    }
    b_bg, b_stroke, b_fg = badge_colors.get(tag, ("#24303a", "#3a4a58", "#cfd8dc"))

    times = [max(0.0, float(p[0])) for p in curve]
    raw_w = [max(0.0, float(p[1])) for p in curve]
    raw_f = [max(0.0, float(p[2])) for p in curve]
    sm_f = _derive_flow_series(times, raw_w, raw_f, first_drop, valve_s, shot.get("flow_source"))

    # Anchor zero baseline right up to 1st drop so curves lift off cleanly at the 1st marker
    if first_drop is not None:
        fd_val = float(first_drop)
        first_nz = next((i for i, w in enumerate(raw_w) if w > 0.05), None)
        if first_nz is not None and first_nz > 0 and raw_w[first_nz - 1] <= 0.05:
            prev_t = times[first_nz - 1]
            if (fd_val - prev_t) > 0.15 and fd_val <= times[first_nz] + 0.05:
                anchor_t = max(prev_t + 0.05, min(times[first_nz] - 0.05, fd_val - 0.08))
                times.insert(first_nz, anchor_t)
                raw_w.insert(first_nz, 0.0)
                sm_f.insert(first_nz, 0.0)

    max_t = max(1.0, times[-1], valve_s)
    max_w = max(10.0, final_g, max(raw_w)) * 1.12
    max_f = max(2.5, max(sm_f)) * 1.18

    def x_of(t: float) -> float:
        return pad_l + (t / max_t) * plot_w

    def y_w(g: float) -> float:
        return base_y - (g / max_w) * plot_h

    def y_f(f: float) -> float:
        return base_y - (f / max_f) * plot_h

    w_pts = [(x_of(t), y_w(w)) for t, w in zip(times, raw_w)]
    f_pts = [(x_of(t), y_f(f)) for t, f in zip(times, sm_f)]
    w_line = _build_smooth_svg_path(w_pts, pad_t, base_y)
    f_line = _build_smooth_svg_path(f_pts, pad_t, base_y)
    w_area = f"{w_line} L{w_pts[-1][0]:.1f},{base_y:.1f} L{w_pts[0][0]:.1f},{base_y:.1f} Z"
    f_area = f"{f_line} L{f_pts[-1][0]:.1f},{base_y:.1f} L{f_pts[0][0]:.1f},{base_y:.1f} Z"

    grid = "".join(
        f'<line x1="{pad_l:.1f}" y1="{base_y - frac * plot_h:.1f}" x2="{W - pad_r:.1f}" y2="{base_y - frac * plot_h:.1f}" stroke="#1c232d" stroke-width="1"/>'
        for frac in (0.25, 0.5, 0.75)
    )

    markers = ""
    if first_drop is not None:
        x1 = x_of(float(first_drop))
        lx = min(W - pad_r - 22.0, max(pad_l + 16.0, x1))
        markers += (
            f'<line x1="{x1:.1f}" y1="{pad_t:.1f}" x2="{x1:.1f}" y2="{base_y:.1f}" stroke="#66bb6a" stroke-dasharray="3,3" stroke-width="1.2" opacity="0.85"/>'
            f'<text x="{lx:.1f}" y="{pad_t - 5:.1f}" fill="#81c784" font-size="9.5" font-family="sans-serif" text-anchor="middle">1st</text>'
        )
    if valve_s > 0:
        xv = x_of(valve_s)
        lx = min(W - pad_r - 18.0, max(pad_l + 18.0, xv))
        markers += (
            f'<line x1="{xv:.1f}" y1="{pad_t:.1f}" x2="{xv:.1f}" y2="{base_y:.1f}" stroke="#ef9a9a" stroke-dasharray="3,3" stroke-width="1.2" opacity="0.85"/>'
            f'<text x="{lx:.1f}" y="{pad_t - 5:.1f}" fill="#ef9a9a" font-size="9.5" font-family="sans-serif" text-anchor="middle">Cut</text>'
        )

    step_s = 5 if max_t <= 25.0 else 10
    ticks = ""
    s_val = 0
    while s_val <= max_t + 0.01:
        tx = x_of(float(s_val))
        anchor = "start" if s_val == 0 else ("end" if (s_val + step_s) > max_t else "middle")
        ticks += f'<text x="{tx:.1f}" y="{base_y + 13:.1f}" fill="#607d8b" font-size="9.5" font-family="monospace" text-anchor="{anchor}">{s_val}s</text>'
        s_val += step_s

    err_txt = ""
    if target_g is not None and yield_err is not None:
        sign = "+" if float(yield_err) >= 0 else ""
        err_txt = f" ({sign}{float(yield_err):.1f}g)"
    fd_txt = f" · 1st {float(first_drop):.1f}s" if first_drop is not None else ""
    hdr_main = html.escape(f"{final_g:.1f}g in {ext_s:.1f}s{err_txt}{fd_txt}")
    legend_right = html.escape(f"max {max_w:.0f}g / {max_f:.1f} g/s")
    badge_w = max(72, min(176, len(str(shot.get("dial_in_label") or "Balanced")) * 7 + 22))
    badge_x = W - pad_r - badge_w

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}">'
        f"<defs>"
        f'<linearGradient id="gW" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#ffd54f" stop-opacity="0.22"/><stop offset="100%" stop-color="#ffd54f" stop-opacity="0.01"/></linearGradient>'
        f'<linearGradient id="gF" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#4fc3f7" stop-opacity="0.22"/><stop offset="100%" stop-color="#4fc3f7" stop-opacity="0.01"/></linearGradient>'
        f"</defs>"
        f'<rect width="{W}" height="{H}" rx="12" fill="#141920"/>'
        f'<rect x="0.5" y="0.5" width="{W - 1}" height="{H - 1}" rx="12" fill="none" stroke="#26303d"/>'
        f'<text x="{pad_l:.1f}" y="26" fill="#f0f4f8" font-size="13.5" font-weight="700" font-family="sans-serif">{hdr_main}</text>'
        f'<rect x="{badge_x:.1f}" y="11" width="{badge_w}" height="21" rx="10.5" fill="{b_bg}" stroke="{b_stroke}"/>'
        f'<text x="{badge_x + badge_w / 2.0:.1f}" y="25" fill="{b_fg}" font-size="10.5" font-weight="700" font-family="sans-serif" text-anchor="middle">{label}</text>'
        f"{grid}"
        f'<line x1="{pad_l:.1f}" y1="{base_y:.1f}" x2="{W - pad_r:.1f}" y2="{base_y:.1f}" stroke="#2b3440" stroke-width="1"/>'
        f"{markers}"
        f'<path fill="url(#gF)" d="{f_area}"/>'
        f'<path fill="url(#gW)" d="{w_area}"/>'
        f'<path fill="none" stroke="#4fc3f7" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" opacity="0.92" d="{f_line}"/>'
        f'<path fill="none" stroke="#ffd54f" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" d="{w_line}"/>'
        f"{ticks}"
        f'<rect x="{pad_l:.1f}" y="{H - 12}" width="7" height="7" rx="1.5" fill="#ffd54f"/>'
        f'<text x="{pad_l + 11:.1f}" y="{H - 5.5}" fill="#90a4ae" font-size="9.5" font-family="sans-serif">Weight (g)</text>'
        f'<rect x="{pad_l + 68:.1f}" y="{H - 12}" width="7" height="7" rx="1.5" fill="#4fc3f7"/>'
        f'<text x="{pad_l + 79:.1f}" y="{H - 5.5}" fill="#90a4ae" font-size="9.5" font-family="sans-serif">Flow (g/s)</text>'
        f'<text x="{W - pad_r:.1f}" y="{H - 5.5}" fill="#78909c" font-size="9.5" font-family="monospace" text-anchor="end">{legend_right}</text>'
        f"</svg>"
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
        self._active_brew_mode: str = "bbw"
        self._active_target_dose_g: Optional[float] = None
        self._saw_zero: bool = False
        self._first_drop_s: Optional[float] = None
        self._valve_closed_mono: float = 0.0
        self._valve_time_s: float = 0.0
        self._valve_cut_g: float = 0.0
        self._last_grams: float = 0.0
        self._max_grams: float = 0.0
        self._peak_flow_gps: float = 0.0
        self._last_curve_t: float = -CURVE_STEP_SEC
        self._curve_flow_sum: float = 0.0
        self._curve_flow_count: int = 0
        self._curve: list[list[float]] = []
        self._flow_series: list[tuple[float, float]] = []
        self._weight_series: list[tuple[float, float]] = []

    @property
    def is_active(self) -> bool:
        return self._state != "idle"

    @property
    def first_drop_detected(self) -> bool:
        return self._state == "brewing" and self._first_drop_s is not None

    @property
    def last_shot(self) -> Optional[ShotRecord]:
        return self._history[0] if self._history else None

    def last_shot_summary(self) -> Optional[dict[str, Any]]:
        shot = self.last_shot
        return shot.to_summary_dict() if shot is not None else None

    def active_shot_snapshot(self) -> Optional[dict[str, Any]]:
        """Returns a compact live extraction snapshot while brewing/settling, or None when idle."""
        if self._state == "idle":
            return None
        elapsed_s = round(max(0.0, self._clock() - self._started_mono), 2)
        curve = [list(pt) for pt in self._curve]
        live_w = round(max(0.0, self._last_grams), 2)
        if self._curve_flow_count > 0:
            live_f = round(self._curve_flow_sum / self._curve_flow_count, 2)
        elif self._flow_series:
            live_f = round(self._flow_series[-1][1], 2)
        else:
            live_f = 0.0
        if not curve or elapsed_s > curve[-1][0] + 0.04:
            curve.append([elapsed_s, live_w, live_f])
        return {
            "state": self._state,
            "elapsed_s": round(elapsed_s, 1),
            "first_drop_s": round(self._first_drop_s, 2) if self._first_drop_s is not None else None,
            "valve_time_s": round(self._valve_time_s, 2) if self._state == "settling" else None,
            "valve_cut_g": round(self._valve_cut_g, 2) if self._state == "settling" else None,
            "current_weight_g": live_w,
            "live_flow_gps": live_f,
            "peak_flow_gps": round(self._peak_flow_gps, 2),
            "target_dose_g": self._active_target_dose_g,
            "brew_mode": self._active_brew_mode,
            "curve": curve,
        }

    def get_history(self) -> list[dict[str, Any]]:
        return [shot.to_dict() for shot in self._history]

    def clear_history(self) -> None:
        self._history.clear()
        self._save_history()
        log.info("Cleared shot history")

    def build_bbt_reference_profile(self, min_shots: int = BBT_MIN_REFERENCE_SHOTS) -> BbtReferenceProfile:
        """Builds a reference cutoff & curve profile exclusively from real BBW shots."""
        valid = [
            s
            for s in self._history
            if s.brew_mode == "bbw"
            and s.final_weight_g >= 10.0
            and s.valve_cut_g >= 5.0
            and s.valve_time_s >= 8.0
            and len(s.curve) >= 6
        ]
        recent = valid[:10]
        count = len(valid)
        ready = count >= min_shots

        lead_times: list[float] = []
        cut_flows: list[float] = []
        drip_tails: list[float] = []

        for s in recent:
            pre_cut_flows = [pt[2] for pt in s.curve if pt[0] <= s.valve_time_s and pt[2] > 0.2]
            tail_flows = pre_cut_flows[-3:] if pre_cut_flows else [s.avg_flow_gps]
            cut_f = max(0.8, min(2.8, statistics.median(tail_flows)))
            cut_flows.append(cut_f)
            drip_tails.append(max(0.0, s.drip_tail_g))
            ref_target = s.target_dose_g if (s.target_dose_g is not None and s.target_dose_g > s.valve_cut_g) else s.final_weight_g
            lead_g = max(0.5, ref_target - s.valve_cut_g)
            lead_times.append(max(0.4, min(1.8, lead_g / cut_f)))

        med_lead = statistics.median(lead_times) if lead_times else 1.0
        med_flow = statistics.median(cut_flows) if cut_flows else 1.8
        med_drip = statistics.median(drip_tails) if drip_tails else 1.5

        # Pick the most recent balanced BBW shot (else most recent valid BBW shot) for curve shape
        exemplar = next((s for s in recent if s.dial_in_tag == "balanced"), recent[0] if recent else None)
        norm_curve: list[tuple[float, float]] = [(0.0, 0.0), (1.0, 1.0)]
        if exemplar is not None and exemplar.valve_time_s > 0 and exemplar.valve_cut_g > 0:
            pts: list[tuple[float, float]] = [(0.0, 0.0)]
            max_y = 0.0
            for t_s, g_val, _ in exemplar.curve:
                if t_s <= 0.0 or t_s > exemplar.valve_time_s:
                    continue
                u = min(1.0, t_s / exemplar.valve_time_s)
                y = max(max_y, min(1.0, g_val / exemplar.valve_cut_g))
                max_y = y
                pts.append((round(u, 4), round(y, 4)))
            if pts[-1][0] < 1.0 or pts[-1][1] < 1.0:
                pts.append((1.0, 1.0))
            if len(pts) >= 4:
                norm_curve = pts

        return BbtReferenceProfile(
            reference_shots=count,
            min_required_shots=min_shots,
            ready=ready,
            median_lead_time_s=med_lead,
            median_cut_flow_gps=med_flow,
            median_drip_tail_g=med_drip,
            normalized_curve=norm_curve,
        )

    def on_valve_open(
        self,
        first_drop_threshold_g: float = DEFAULT_FIRST_DROP_THRESHOLD_G,
        *,
        brew_mode: str = "bbw",
        target_dose_g: Optional[float] = None,
    ) -> None:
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
        self._active_brew_mode = "bbt" if brew_mode == "bbt" else "bbw"
        self._active_target_dose_g = round(float(target_dose_g), 1) if target_dose_g is not None else None
        self._saw_zero = False
        self._first_drop_s = None
        self._valve_closed_mono = 0.0
        self._valve_time_s = 0.0
        self._valve_cut_g = 0.0
        self._last_grams = 0.0
        self._max_grams = 0.0
        self._peak_flow_gps = 0.0
        self._last_curve_t = -CURVE_STEP_SEC
        self._curve_flow_sum = 0.0
        self._curve_flow_count = 0
        self._curve = []
        self._flow_series = []
        self._weight_series = []

    def on_tare(self) -> None:
        """Called when Linea Mini tares the scale at brew start."""
        if self._state == "brewing" and self._first_drop_s is None:
            self._saw_zero = False
            self._last_grams = 0.0
            self._max_grams = 0.0
            self._peak_flow_gps = 0.0
            self._curve = []
            self._flow_series = []
            self._weight_series = []
            self._last_curve_t = -CURVE_STEP_SEC
            self._curve_flow_sum = 0.0
            self._curve_flow_count = 0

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

            if len(self._weight_series) < 1500:
                self._weight_series.append((elapsed, clamped_g))
            self._append_curve(elapsed, clamped_g, clean_flow)
            return None

        # Settling window after valve close: capture drip-tail while guarding against early cup lift
        if self._max_grams >= FLUSH_MIN_GRAMS and (self._max_grams - grams) >= CUP_LIFT_DROP_G:
            return self._finalize(self._max_grams)

        clamped_g = max(0.0, float(grams))
        self._last_grams = clamped_g
        if clamped_g > self._max_grams:
            self._max_grams = clamped_g
        if len(self._weight_series) < 1500:
            self._weight_series.append((elapsed, clamped_g))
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
        self._curve_flow_sum += flow_gps
        self._curve_flow_count += 1
        if (elapsed - self._last_curve_t) >= CURVE_STEP_SEC or not self._curve:
            self._last_curve_t = elapsed
            avg_flow = self._curve_flow_sum / max(1, self._curve_flow_count)
            self._curve_flow_sum = 0.0
            self._curve_flow_count = 0
            self._curve.append([round(elapsed, 2), round(grams, 2), round(avg_flow, 2)])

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
        curve = list(self._curve)
        flow_source: Optional[str] = None
        initial_surge: Optional[float] = None
        if len(self._weight_series) >= 4 and curve:
            hi_flows = _compute_highres_flow(curve, self._weight_series, self._first_drop_s, valve_s)
            curve = [[pt[0], pt[1], round(f, 2)] for pt, f in zip(curve, hi_flows)]
            flow_source = "10hz_reg"
            active_flows = [
                (pt[0], pt[2])
                for pt in curve
                if (self._first_drop_s is None or pt[0] >= self._first_drop_s - 0.05) and pt[0] <= valve_s + 0.05
            ]
            if active_flows:
                peak_flow, initial_surge = _split_peak_and_surge(
                    active_flows, self._first_drop_s, valve_s, avg_flow, self._peak_flow_gps
                )
                channeling = detect_channeling(active_flows, self._first_drop_s, valve_s)
            else:
                peak_flow, initial_surge = _split_peak_and_surge(
                    self._flow_series, self._first_drop_s, valve_s, avg_flow, self._peak_flow_gps
                )
                channeling = detect_channeling(self._flow_series, self._first_drop_s, valve_s)
        else:
            peak_flow, initial_surge = _split_peak_and_surge(
                self._flow_series, self._first_drop_s, valve_s, avg_flow, self._peak_flow_gps
            )
            channeling = detect_channeling(self._flow_series, self._first_drop_s, valve_s)
        diag = classify_shot(
            final_weight_g=final_g,
            first_drop_s=self._first_drop_s,
            extraction_time_s=extraction_s,
            avg_flow_gps=avg_flow,
            peak_flow_gps=peak_flow,
            channeling_detected=channeling,
        )

        target_g = self._active_target_dose_g
        yield_err = round(final_g - target_g, 2) if target_g is not None else None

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
            brew_mode=self._active_brew_mode,
            target_dose_g=target_g,
            yield_error_g=yield_err,
            flow_source=flow_source,
            initial_surge_gps=initial_surge,
            curve=curve,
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
