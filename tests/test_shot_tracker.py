"""Unit tests for shot tracking, flow analysis, dial-in classification, and Brew-by-Time."""

from __future__ import annotations

import asyncio
import sys

import pytest

from bookoo_lm_pi import acaia_protocol as acaia
from bookoo_lm_pi import bookoo_protocol as bookoo
from bookoo_lm_pi.bluez_gatt import (
    GATT_CHAR_IFACE,
    GATT_SERVICE_IFACE,
    FastLmzAdvertisement,
    LmzAdvertisement,
    build_lmz_adv_payloads,
    build_lunar_gatt_app,
)
from bookoo_lm_pi.state_machine import BridgeSession


def test_shot_tracker_captures_drip_tail_early_lift_flushes_and_persistence(tmp_path) -> None:
    from datetime import datetime, timezone
    from bookoo_lm_pi.shot_tracker import ShotTracker

    now = [100.0]
    wall_n = [0]

    def wall() -> datetime:
        wall_n[0] += 1
        return datetime(2026, 12, 10, 7, 48, wall_n[0], tzinfo=timezone.utc)

    shots_file = tmp_path / "shots.json"
    tracker = ShotTracker(shots_file=shots_file, clock=lambda: now[0], wall_clock=wall)
    session = BridgeSession(clock=lambda: now[0], shot_tracker=tracker)
    session.on_mini_subscribed()
    session.on_mini_write(acaia.encode_frame(acaia.MSG_IDENTIFY, b"---------------"))
    session.set_first_drop_threshold(0.1)

    # Cup sits on scale before brew
    session.update_bookoo_measurement(bookoo.BookooMeasurement(250.0, 0, 80, 0.0))

    # 1) Real balanced shot (valve open -> tare -> 1st drop at 4s -> valve cut at 33.8g @ 27.4s -> drip to 35.3g)
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    now[0] = 100.3
    session.on_mini_write(acaia.encode_frame(acaia.MSG_TARE, b"\x00"))
    # Pre-tare cup weight ignored
    now[0] = 100.5
    session.update_bookoo_measurement(bookoo.BookooMeasurement(250.0, 0, 80, 0.0))
    now[0] = 100.8
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))

    # 1st drop at t=4.0s
    now[0] = 104.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.3, 0, 80, 0.4))
    # Steady ramp up to 33.8g at t=27.4s (steady ~1.5-2.1 g/s flow)
    for step in range(1, 24):
        now[0] = 104.0 + step
        g = round(0.3 + step * 1.45, 2)
        f = 1.5 if step < 18 else 2.0
        session.update_bookoo_measurement(bookoo.BookooMeasurement(g, step * 1000, 80, f))
    now[0] = 127.4
    session.update_bookoo_measurement(bookoo.BookooMeasurement(33.8, 23400, 80, 2.15))

    # Valve closes (plus duplicate TIMER_STOP 0.8s later ignored)
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    now[0] = 128.2
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    # Drip tail settles at 35.3g, then cup lifted at +2.0s before 4s window ends!
    now[0] = 128.8
    session.update_bookoo_measurement(bookoo.BookooMeasurement(35.3, 23400, 80, 0.2))
    now[0] = 129.4
    session.update_bookoo_measurement(bookoo.BookooMeasurement(-95.0, 23400, 80, 0.0))

    shot = tracker.last_shot
    assert shot is not None
    assert shot.final_weight_g == pytest.approx(35.3)
    assert shot.valve_cut_g == pytest.approx(33.8)
    assert shot.drip_tail_g == pytest.approx(1.5)
    assert shot.first_drop_s == pytest.approx(4.0)
    assert shot.valve_time_s == pytest.approx(27.4)
    assert shot.extraction_time_s == pytest.approx(23.4)
    assert shot.dial_in_tag == "balanced"
    assert shot.channeling_detected is False
    assert len(shot.curve) >= 10

    # 2) Empty flush (< 5 g) is ignored and does NOT overwrite last_shot
    now[0] = 200.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    now[0] = 202.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    assert len(tracker.get_history()) == 1
    assert tracker.last_shot.shot_id == shot.shot_id

    # 3) Reload from shots.json restores history cleanly
    reloaded = ShotTracker(shots_file=shots_file)
    assert reloaded.last_shot is not None
    assert reloaded.last_shot.final_weight_g == pytest.approx(35.3)
    assert reloaded.last_shot.dial_in_tag == "balanced"


def test_shot_dial_in_and_channeling_classifications() -> None:
    from bookoo_lm_pi.shot_tracker import classify_shot, detect_channeling

    # Steady flow -> no channeling
    steady = [(4.0 + i * 0.5, 1.5) for i in range(40)]
    assert detect_channeling(steady, 4.0, 26.0) is False
    assert classify_shot(36.0, 4.0, 24.0, 1.5, 1.8, False).tag == "balanced"

    # Sudden mid-shot flow surge -> channeling detected
    spiky = [(4.0 + i * 0.5, 1.3 if i < 16 else 3.4) for i in range(36)]
    assert detect_channeling(spiky, 4.0, 24.0) is True
    diag_ch = classify_shot(38.0, 4.0, 20.0, 1.9, 3.4, True)
    assert diag_ch.tag == "channeling"
    assert diag_ch.channeling_detected is True

    # Fast gusher -> fast
    assert classify_shot(40.0, 2.0, 14.0, 2.85, 3.2, False).tag == "fast"
    # Slow extraction -> slow
    assert classify_shot(36.0, 7.0, 39.0, 0.92, 1.2, False).tag == "slow"
    # Choked extraction -> choked
    assert classify_shot(22.0, 14.0, 48.0, 0.46, 0.7, False).tag == "choked"


def _record_real_bbw_shot(
    session: BridgeSession,
    now: list[float],
    *,
    start_t: float,
    target_g: float = 36.0,
    cut_g: float = 33.8,
    final_g: float = 35.3,
) -> None:
    now[0] = start_t
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    now[0] = start_t + 0.3
    session.on_mini_write(acaia.encode_frame(acaia.MSG_TARE, b"\x00"))
    now[0] = start_t + 0.8
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))
    for step in range(1, 24):
        now[0] = start_t + 3.0 + step
        g = round((cut_g / 23.0) * step, 2)
        session.update_bookoo_measurement(bookoo.BookooMeasurement(g, step * 1000, 80, 1.9))
    now[0] = start_t + 27.0
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))
    now[0] = start_t + 28.5
    session.update_bookoo_measurement(bookoo.BookooMeasurement(final_g, 24000, 80, 0.1))
    now[0] = start_t + 31.5
    session.update_bookoo_measurement(bookoo.BookooMeasurement(final_g, 24000, 80, 0.0))


@pytest.mark.asyncio
async def test_experimental_bbt_gate_target_dose_parsing_and_reference_curve(tmp_path) -> None:
    from datetime import datetime, timezone
    from bookoo_lm_pi.shot_tracker import ShotTracker
    from bookoo_lm_pi.web_server import PORTAL_HTML, PortalCallbacks, WebPortalServer

    now = [100.0]
    n_wall = [0]

    def wall() -> datetime:
        n_wall[0] += 1
        return datetime(2026, 12, 10, 8, n_wall[0], 0, tzinfo=timezone.utc)

    tracker = ShotTracker(shots_file=tmp_path / "shots.json", clock=lambda: now[0], wall_clock=wall)
    session = BridgeSession(clock=lambda: now[0], shot_tracker=tracker)
    session.on_mini_subscribed()
    session.on_mini_write(acaia.encode_frame(acaia.MSG_IDENTIFY, b"---------------"))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EVENT, b"\x09\x00\x01\x01\x02\x02\x05\x03\x04"))

    # 1) LM_DISPLAY_CONFIG [5, 1, 104] -> 0x0168 = 36.0 g; LM_MODE_CONFIG [2,0,0] clears it
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, bytes([5, 1, 104])))
    assert session.target_dose_g == pytest.approx(36.0)
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, bytes([2, 0, 0])))
    assert session.target_dose_g is None
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, bytes([5, 1, 104])))
    assert session.target_dose_g == pytest.approx(36.0)

    # 2) Gate blocks enabling BBT before 3 real BBW shots
    with pytest.raises(ValueError, match="0/3 real BBW shots"):
        session.set_brew_by_time_enabled(True)
    assert session.brew_by_time_enabled is False

    # Collect 2 real BBW shots -> still blocked (2/3)
    _record_real_bbw_shot(session, now, start_t=100.0)
    _record_real_bbw_shot(session, now, start_t=200.0)
    assert tracker.last_shot is not None
    assert tracker.last_shot.target_dose_g == pytest.approx(36.0)
    assert tracker.last_shot.yield_error_g == pytest.approx(-0.7)
    assert tracker.last_shot.brew_mode == "bbw"
    with pytest.raises(ValueError, match="2/3 real BBW shots"):
        session.set_brew_by_time_enabled(True)

    # 3rd real BBW shot unlocks BBT!
    _record_real_bbw_shot(session, now, start_t=300.0)
    ref = session.bbt_reference_profile()
    assert ref.ready is True
    assert ref.reference_shots == 3

    # Flow-slope-aware cutoff adapts cleanly between short (16s) and long (40s) target times
    from bookoo_lm_pi.shot_tracker import BbtCurveSynthesizer

    synth_fast = BbtCurveSynthesizer(clock=lambda: now[0])
    synth_fast.start(36.0, 16.0, False, True, ref)
    synth_slow = BbtCurveSynthesizer(clock=lambda: now[0])
    synth_slow.start(36.0, 40.0, False, True, ref)
    assert synth_fast.expected_cut_g < synth_slow.expected_cut_g
    assert synth_fast.cut_flow_gps > synth_slow.cut_flow_gps
    assert (36.0 - synth_slow.expected_cut_g) == pytest.approx(
        ref.median_lead_time_s * synth_slow.cut_flow_gps, abs=0.15
    )

    assert session.set_brew_by_time_enabled(True) is True
    assert session.set_brew_by_time_sec(25.0) == pytest.approx(25.0)

    # 3) Run an Experimental BBT shot (25.0s target, 36.0g active Dose):
    #    Mini receives synthetic reference-shaped curve; BOOKOO real weight stays separate!
    now[0] = 400.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x00"))
    assert session.brew_by_time_active is True
    now[0] = 400.5
    session.update_bookoo_measurement(bookoo.BookooMeasurement(0.0, 0, 80, 0.0))

    # Midway through shot (t=12.5s): real BOOKOO says 12.0g, synthetic streams rising curve
    now[0] = 412.5
    session.update_bookoo_measurement(bookoo.BookooMeasurement(12.0, 12500, 80, 1.1))
    mid_frames = session.next_stream_frames()
    assert len(mid_frames) == 1
    mid_g = int.from_bytes(mid_frames[0][5:9], "little") / 100.0
    assert 5.0 < mid_g < 34.0

    # At t=25.0s: synthetic hits learned expected cutoff (~33.8g); Mini sends TIMER_STOP
    now[0] = 425.0
    session.update_bookoo_measurement(bookoo.BookooMeasurement(29.0, 25000, 80, 1.2))
    cut_frames = session.next_stream_frames()
    cut_g = int.from_bytes(cut_frames[0][5:9], "little") / 100.0
    assert 31.0 <= cut_g <= 35.5
    session.on_mini_write(acaia.encode_frame(acaia.MSG_EXTENDED, b"\x00\x00\x01"))

    # 1.6s after TIMER_STOP: synthetic drip-tail lands on exact target_dose_g (36.0g, 0.0g error!)
    now[0] = 426.6
    settle_frames = session.next_stream_frames()
    settle_g = int.from_bytes(settle_frames[0][5:9], "little") / 100.0
    assert settle_g == pytest.approx(36.0, abs=0.05)

    # After 4s real settle, ShotTracker records the REAL BOOKOO yield tagged brew_mode="bbt"
    # and does NOT add it to the BBW reference pool (still 3 real BBW shots!)
    now[0] = 429.5
    session.update_bookoo_measurement(bookoo.BookooMeasurement(30.4, 25000, 80, 0.0))
    assert tracker.last_shot is not None
    assert tracker.last_shot.brew_mode == "bbt"
    assert tracker.last_shot.final_weight_g == pytest.approx(30.4)
    assert session.bbt_reference_profile().reference_shots == 3

    # 4) Web Portal disclaimer + HTTP 400 gate test
    assert "EXPERIMENTAL" in PORTAL_HTML
    assert "bbtEnableCheck" in PORTAL_HTML

    async def _noop(*_a, **_kw):
        return None

    async def _ret_str(x):
        return x

    async def _ret_bool(x=True):
        return bool(x)

    async def _ret_int():
        return 180

    async def _ret_list():
        return []

    async def _reject_bbt(_enabled: bool) -> bool:
        raise ValueError("Gathering BBW data (1/3 real BBW shots)")

    server = WebPortalServer(
        callbacks=PortalCallbacks(
            get_status=lambda: {"bookoo": {}, "mini": {}},
            scan_bookoo=_ret_list,
            bind_bookoo=_noop,
            forget_bookoo=_noop,
            tare_bookoo=_ret_bool,
            set_advertise_name=_ret_str,
            set_keepalive_when_off=_ret_bool,
            start_pairing=_ret_int,
            stop_pairing=_noop,
            clear_logs=lambda: None,
            set_brew_by_time_enabled=_reject_bbt,
        ),
        port=0,
    )
    status, _, body = await server._dispatch("POST", "/api/config", b'{"brew_by_time_enabled": true}')
    assert status == "400 Bad Request"
    assert b"1/3 real BBW shots" in body


def test_shot_tracker_10hz_physical_flow_regression_and_legacy_fallback(tmp_path) -> None:
    from bookoo_lm_pi.shot_tracker import ShotTracker, _derive_flow_series, render_shot_svg

    now = [0.0]
    tracker = ShotTracker(shots_file=tmp_path / "shots.json", clock=lambda: now[0])
    tracker.on_valve_open(first_drop_threshold_g=0.3)

    # 3.0s pre-infusion at 0.0g (10 Hz)
    for step in range(30):
        now[0] = step * 0.1
        tracker.on_sample(0.0, 0.0)

    # 18.0s steady 1.8 g/s extraction with 0.1 g scale quantization & noisy raw BOOKOO flow
    for step in range(30, 211):
        now[0] = step * 0.1
        t_ext = now[0] - 3.0
        quantized_g = round(t_ext * 1.8, 1)
        noisy_raw_flow = 0.08 if (step % 2 == 0) else 3.6
        tracker.on_sample(quantized_g, noisy_raw_flow)

    tracker.on_valve_close()
    # 4.2s settling drip tail (+1.0 g tapering off)
    base_g = round(18.0 * 1.8, 1)
    for step in range(1, 43):
        now[0] = 21.0 + step * 0.1
        drip = round(1.0 * (1.0 - (0.5 ** (step * 0.1 / 0.5))), 1)
        rec = tracker.on_sample(base_g + drip, 0.1)
        if rec is not None:
            break

    shot = tracker.last_shot
    assert shot is not None
    assert shot.flow_source == "10hz_reg"
    assert shot.channeling_detected is False
    assert shot.peak_flow_gps < 2.2  # 3.6 g/s raw BOOKOO spikes must not pollute physical peak

    # Mid-shot 10 Hz regression flow stays tightly centered on true 1.8 g/s despite 0.1 g quantization
    mid_flows = [pt[2] for pt in shot.curve if 5.0 <= pt[0] <= 19.0]
    assert len(mid_flows) >= 20
    assert all(1.65 <= f <= 1.95 for f in mid_flows), f"unexpected mid-shot flows: {mid_flows}"

    # Direct pass-through when flow_source == "10hz_reg" (no extra smoothing)
    times = [pt[0] for pt in shot.curve]
    raw_w = [pt[1] for pt in shot.curve]
    raw_f = [pt[2] for pt in shot.curve]
    assert _derive_flow_series(times, raw_w, raw_f, shot.first_drop_s, shot.valve_time_s, "10hz_reg") == raw_f

    # Legacy fallback (flow_source=None) still recovers ~1.8 g/s via ±1.0s OLS without extra smoothing
    legacy_f = _derive_flow_series(times, raw_w, [0.0] * len(times), shot.first_drop_s, shot.valve_time_s, None)
    legacy_mid = [f for t, f in zip(times, legacy_f) if 5.0 <= t <= 19.0]
    assert all(1.65 <= f <= 1.95 for f in legacy_mid)

    svg = render_shot_svg(shot.to_dict())
    assert "<svg" in svg and "1st" in svg and "Cut" in svg


def test_shot_tracker_separates_initial_surge_from_steady_peak_flow(tmp_path) -> None:
    from bookoo_lm_pi.shot_tracker import ShotRecord, ShotTracker, render_shots_csv

    now = [0.0]
    tracker = ShotTracker(shots_file=tmp_path / "shots.json", clock=lambda: now[0])
    tracker.on_valve_open(first_drop_threshold_g=0.3)

    # 3.0s pre-infusion at 0.0g (10 Hz)
    for step in range(30):
        now[0] = step * 0.1
        tracker.on_sample(0.0, 0.0)

    # 1.2s initial gush (~4.0 g/s -> +4.8g by t=4.2s)
    grams = 0.0
    for step in range(30, 42):
        now[0] = step * 0.1
        grams += 0.40
        tracker.on_sample(round(grams, 2), 4.0)

    # 3.0s post-gush fines settle (~0.5 g/s -> +1.5g by t=7.2s)
    for step in range(42, 72):
        now[0] = step * 0.1
        grams += 0.05
        tracker.on_sample(round(grams, 2), 0.5)

    # 16.0s steady extraction ramping smoothly from 1.2 to 2.1 g/s (t=7.2s..23.2s)
    for step in range(72, 232):
        now[0] = step * 0.1
        frac = (step - 72) / 160.0
        rate = 1.2 + 0.9 * frac
        grams += rate * 0.1
        tracker.on_sample(round(grams, 2), rate)

    tracker.on_valve_close()
    for step in range(1, 45):
        now[0] = 23.2 + step * 0.1
        rec = tracker.on_sample(round(grams + 1.0, 2), 0.0)
        if rec is not None:
            break

    shot = tracker.last_shot
    assert shot is not None
    assert shot.initial_surge_gps is not None
    assert shot.initial_surge_gps >= 3.2  # preserves real initial gush signal
    assert 1.8 <= shot.peak_flow_gps <= 2.4  # steady extraction peak excludes initial gush
    assert shot.channeling_detected is False

    # Persists & reloads cleanly, and exports initial_surge_gps column in CSV
    reloaded = ShotRecord.from_dict(shot.to_dict())
    assert reloaded is not None
    assert reloaded.initial_surge_gps == shot.initial_surge_gps
    csv_text = render_shots_csv([shot.to_dict()])
    assert "initial_surge_gps" in csv_text.splitlines()[0]

    # Legacy records without initial_surge_gps still load cleanly with None
    legacy_raw = shot.to_dict()
    legacy_raw.pop("initial_surge_gps", None)
    legacy = ShotRecord.from_dict(legacy_raw)
    assert legacy is not None
    assert legacy.initial_surge_gps is None
