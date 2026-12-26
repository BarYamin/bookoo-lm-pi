let cachedShots = [];
let lastShotIdSeen = '__init__';
let selectedShotId = null;

function fmtShotWhen(iso) {
  if (!iso) return '--';
  const dt = new Date(iso);
  if (isNaN(dt.getTime())) return iso;
  const now = new Date();
  const opts = { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' };
  if (dt.getFullYear() !== now.getFullYear()) opts.year = 'numeric';
  return dt.toLocaleString([], opts);
}

function smoothSeries(vals, passes) {
  let out = vals.slice();
  const n = out.length;
  if (n < 3) return out;
  for (let p = 0; p < passes; p++) {
    const next = out.slice();
    for (let i = 1; i < n - 1; i++) {
      next[i] = 0.25 * out[i - 1] + 0.5 * out[i] + 0.25 * out[i + 1];
    }
    out = next;
  }
  return out;
}

function deriveFlowSeries(times, rawW, rawF, firstDropS, valveTimeS, flowSource) {
  const n = times.length;
  if (flowSource === '10hz_reg') return rawF.map(f => Math.max(0, Number(f) || 0));
  if (n < 2) return rawF.slice();
  const out = new Array(n).fill(0);
  const fd = (firstDropS !== null && firstDropS !== undefined) ? Number(firstDropS) : null;
  const vc = Number(valveTimeS) || 0;

  for (let i = 0; i < n; i++) {
    const t = times[i];
    if (rawW[i] <= 0.05 && (fd === null || t < fd)) {
      out[i] = 0;
      continue;
    }
    const postCut = (vc > 0 && t > vc + 0.05);
    const halfWin = postCut ? 0.75 : 1.0;
    const pts = [];
    for (let j = 0; j < n; j++) {
      const tj = times[j];
      if (Math.abs(tj - t) > halfWin) continue;
      if (!postCut && vc > 0 && tj > vc + 0.05) continue;
      if (!postCut && fd !== null && tj < fd - 0.5) continue;
      if (postCut && tj < vc - 0.1) continue;
      pts.push([tj, rawW[j]]);
    }
    if (pts.length >= 2) {
      let mt = 0, mw = 0;
      for (const p of pts) { mt += p[0]; mw += p[1]; }
      mt /= pts.length;
      mw /= pts.length;
      let num = 0, den = 0;
      for (const p of pts) {
        const dt = p[0] - mt;
        num += dt * (p[1] - mw);
        den += dt * dt;
      }
      out[i] = den > 1e-6 ? Math.max(0, num / den) : Math.max(0, rawF[i] || 0);
    } else {
      out[i] = Math.max(0, rawF[i] || 0);
    }
  }
  return out;
}

function buildSmoothPath(pts, minY, maxY) {
  const n = pts.length;
  if (!n) return '';
  if (n === 1) return `M${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
  const clampY = y => Math.max(minY, Math.min(maxY, y));
  const dx = [], m = [];
  for (let i = 0; i < n - 1; i++) {
    const h = Math.max(1e-4, pts[i + 1][0] - pts[i][0]);
    dx.push(h);
    m.push((pts[i + 1][1] - pts[i][1]) / h);
  }
  const tangents = new Array(n).fill(0);
  tangents[0] = m[0];
  tangents[n - 1] = m[n - 2];
  for (let i = 1; i < n - 1; i++) {
    if (m[i - 1] * m[i] <= 0) {
      tangents[i] = 0;
    } else {
      const w1 = dx[i - 1] + 2 * dx[i];
      const w2 = 2 * dx[i - 1] + dx[i];
      tangents[i] = (w1 + w2) / (w1 / m[i - 1] + w2 / m[i]);
    }
  }
  for (let i = 0; i < n - 1; i++) {
    if (Math.abs(m[i]) < 1e-6) {
      tangents[i] = 0;
      tangents[i + 1] = 0;
    } else {
      const a = tangents[i] / m[i];
      const b = tangents[i + 1] / m[i];
      const s = a * a + b * b;
      if (s > 9) {
        const t = 3 / Math.sqrt(s);
        tangents[i] = t * a * m[i];
        tangents[i + 1] = t * b * m[i];
      }
    }
  }
  let d = `M${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
  for (let i = 0; i < n - 1; i++) {
    const h = dx[i] / 3;
    const c1x = pts[i][0] + h;
    const c1y = clampY(pts[i][1] + tangents[i] * h);
    const c2x = pts[i + 1][0] - h;
    const c2y = clampY(pts[i + 1][1] - tangents[i + 1] * h);
    d += ` C${c1x.toFixed(1)},${c1y.toFixed(1)} ${c2x.toFixed(1)},${c2y.toFixed(1)} ${pts[i + 1][0].toFixed(1)},${pts[i + 1][1].toFixed(1)}`;
  }
  return d;
}

let activeChart = null;
let chartEventsBound = false;

function drawShotChart() {
  const st = activeChart;
  const svg = document.getElementById('shotCurve');
  const readout = document.getElementById('shotReadout');
  const resetBtn = document.getElementById('zoomResetBtn');
  if (!st || !st.times.length) {
    svg.innerHTML = '<text x="240" y="92" fill="#607d8b" font-size="12" text-anchor="middle">No curve points captured</text>';
    document.getElementById('shotLegend').textContent = '';
    if (readout) readout.textContent = '';
    if (resetBtn) resetBtn.disabled = true;
    return;
  }
  const { shot, times, rawW, smF, maxT, maxW, maxF, tMin, tMax, hoverIdx } = st;
  const W = 480, H = 175, padL = 12, padR = 12, padT = 22, padB = 22;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const baseY = H - padB;
  const span = Math.max(1.0, tMax - tMin);
  const zoomed = (tMin > 0.05 || tMax < maxT - 0.05);
  if (resetBtn) resetBtn.disabled = !zoomed;

  const xOf = t => padL + ((t - tMin) / span) * plotW;
  const yW = g => baseY - (g / maxW) * plotH;
  const yF = f => baseY - (f / maxF) * plotH;

  const wPts = times.map((t, i) => [xOf(t), yW(rawW[i])]);
  const fPts = times.map((t, i) => [xOf(t), yF(smF[i])]);
  const wLine = buildSmoothPath(wPts, padT, baseY);
  const fLine = buildSmoothPath(fPts, padT, baseY);
  const wArea = `${wLine} L${wPts[wPts.length - 1][0].toFixed(1)},${baseY} L${wPts[0][0].toFixed(1)},${baseY} Z`;
  const fArea = `${fLine} L${fPts[fPts.length - 1][0].toFixed(1)},${baseY} L${fPts[0][0].toFixed(1)},${baseY} Z`;

  let grid = '';
  [0.25, 0.5, 0.75].forEach(frac => {
    const gy = (baseY - frac * plotH).toFixed(1);
    grid += `<line x1="${padL}" y1="${gy}" x2="${W - padR}" y2="${gy}" stroke="#1c232d" stroke-width="1"/>`;
  });

  let markers = '';
  if (shot.first_drop_s !== null && shot.first_drop_s !== undefined && shot.first_drop_s >= tMin && shot.first_drop_s <= tMax) {
    const x1 = xOf(shot.first_drop_s);
    const lx = Math.min(W - padR - 22, Math.max(padL + 16, x1)).toFixed(1);
    markers += `<line x1="${x1.toFixed(1)}" y1="${padT}" x2="${x1.toFixed(1)}" y2="${baseY}" stroke="#66bb6a" stroke-dasharray="3,3" stroke-width="1.2" opacity="0.85"/>`;
    markers += `<text x="${lx}" y="${padT - 6}" fill="#81c784" font-size="9.5" font-family="sans-serif" text-anchor="middle">1st</text>`;
  }
  if (shot.valve_time_s && shot.valve_time_s >= tMin && shot.valve_time_s <= tMax) {
    const xv = xOf(shot.valve_time_s);
    const lx = Math.min(W - padR - 18, Math.max(padL + 18, xv)).toFixed(1);
    markers += `<line x1="${xv.toFixed(1)}" y1="${padT}" x2="${xv.toFixed(1)}" y2="${baseY}" stroke="#ef9a9a" stroke-dasharray="3,3" stroke-width="1.2" opacity="0.85"/>`;
    markers += `<text x="${lx}" y="${padT - 6}" fill="#ef9a9a" font-size="9.5" font-family="sans-serif" text-anchor="middle">Cut</text>`;
  }
  if (shot.target_dose_g && Number(shot.target_dose_g) > 0 && Number(shot.target_dose_g) <= maxW) {
    const yt = yW(Number(shot.target_dose_g));
    markers += `<line x1="${padL}" y1="${yt.toFixed(1)}" x2="${W - padR}" y2="${yt.toFixed(1)}" stroke="#ffd54f" stroke-dasharray="4,4" stroke-width="1" opacity="0.42"/>`;
    markers += `<text x="${(W - padR - 2).toFixed(1)}" y="${(yt - 3).toFixed(1)}" fill="#ffd54f" font-size="8.8" font-family="ui-monospace,monospace" text-anchor="end" opacity="0.72">Target ${Number(shot.target_dose_g).toFixed(1)}g</text>`;
  }

  let ticks = '';
  const stepS = span <= 6 ? 1 : (span <= 14 ? 2 : (span <= 28 ? 5 : 10));
  const firstTick = Math.ceil(tMin / stepS) * stepS;
  for (let s = firstTick; s <= tMax + 0.01; s += stepS) {
    const tx = xOf(s);
    if (tx < padL - 2 || tx > W - padR + 2) continue;
    const anchor = tx < padL + 16 ? 'start' : (tx > W - padR - 16 ? 'end' : 'middle');
    ticks += `<text x="${tx.toFixed(1)}" y="${H - 5}" fill="#607d8b" font-size="9.5" font-family="ui-monospace,monospace" text-anchor="${anchor}">${Number(s.toFixed(1))}s</text>`;
  }

  let cursor = '';
  if (hoverIdx !== null && hoverIdx >= 0 && hoverIdx < times.length) {
    const ht = times[hoverIdx];
    const hw = rawW[hoverIdx];
    const hf = smF[hoverIdx];
    const cx = xOf(ht);
    if (cx >= padL && cx <= W - padR) {
      const cyW = yW(hw);
      const cyF = yF(hf);
      cursor =
        `<line x1="${cx.toFixed(1)}" y1="${padT}" x2="${cx.toFixed(1)}" y2="${baseY}" stroke="#cfd8dc" stroke-dasharray="2,2" stroke-width="1" opacity="0.75"/>` +
        `<circle cx="${cx.toFixed(1)}" cy="${cyF.toFixed(1)}" r="4" fill="#4fc3f7" stroke="#0d1117" stroke-width="1.5"/>` +
        `<circle cx="${cx.toFixed(1)}" cy="${cyW.toFixed(1)}" r="4.3" fill="#ffd54f" stroke="#0d1117" stroke-width="1.5"/>`;
      if (readout) {
        readout.innerHTML = `<span style="color:#fff">${ht.toFixed(1)}s</span> · <span style="color:#ffd54f">${hw.toFixed(1)} g</span> · <span style="color:#4fc3f7">${hf.toFixed(2)} g/s</span>`;
      }
    }
  } else if (readout) {
    readout.textContent = zoomed
      ? `Zoomed ${tMin.toFixed(1)}–${tMax.toFixed(1)}s · drag to pan · dbl-click to reset`
      : 'Hover or drag to inspect · scroll/pinch to zoom';
  }

  svg.innerHTML =
    `<defs>` +
      `<clipPath id="plotClip"><rect x="${padL}" y="${padT - 2}" width="${plotW}" height="${plotH + 4}"/></clipPath>` +
      `<linearGradient id="gWeight" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#ffd54f" stop-opacity="0.22"/><stop offset="100%" stop-color="#ffd54f" stop-opacity="0.01"/></linearGradient>` +
      `<linearGradient id="gFlow" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#4fc3f7" stop-opacity="0.22"/><stop offset="100%" stop-color="#4fc3f7" stop-opacity="0.01"/></linearGradient>` +
    `</defs>` +
    grid +
    `<line x1="${padL}" y1="${baseY}" x2="${W - padR}" y2="${baseY}" stroke="#2b3440" stroke-width="1"/>` +
    markers +
    `<g clip-path="url(#plotClip)">` +
      `<path fill="url(#gFlow)" d="${fArea}"/>` +
      `<path fill="url(#gWeight)" d="${wArea}"/>` +
      `<path fill="none" stroke="#4fc3f7" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" opacity="0.92" d="${fLine}"/>` +
      `<path fill="none" stroke="#ffd54f" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" d="${wLine}"/>` +
    `</g>` +
    cursor +
    ticks;
  document.getElementById('shotLegend').textContent = `${tMin.toFixed(0)}–${tMax.toFixed(0)}s · max ${maxW.toFixed(0)}g / ${maxF.toFixed(1)} g/s`;
}

function zoomShotChart(factor, anchorFrac = 0.5) {
  if (!activeChart) return;
  const st = activeChart;
  const curSpan = st.tMax - st.tMin;
  const anchorT = st.tMin + curSpan * Math.max(0, Math.min(1, anchorFrac));
  const minSpan = Math.min(st.maxT, 3.0);
  const newSpan = Math.max(minSpan, Math.min(st.maxT, curSpan * factor));
  let nMin = anchorT - newSpan * anchorFrac;
  let nMax = nMin + newSpan;
  if (nMin < 0) { nMin = 0; nMax = newSpan; }
  if (nMax > st.maxT) { nMax = st.maxT; nMin = Math.max(0, st.maxT - newSpan); }
  st.tMin = nMin;
  st.tMax = nMax;
  drawShotChart();
}

function resetShotZoom() {
  if (!activeChart) return;
  activeChart.tMin = 0;
  activeChart.tMax = activeChart.maxT;
  activeChart.hoverIdx = null;
  drawShotChart();
}

function bindShotChartEvents() {
  if (chartEventsBound) return;
  chartEventsBound = true;
  const svg = document.getElementById('shotCurve');
  if (!svg) return;
  let dragging = false;
  let dragStartX = 0;
  let dragStartMin = 0;
  let dragStartMax = 0;
  let pinchStartDist = 0;
  let pinchStartSpan = 0;
  let pinchMidFrac = 0.5;

  const clientXToFrac = cx => {
    const rect = svg.getBoundingClientRect();
    if (!rect.width) return 0.5;
    const padFrac = 12 / 480;
    const raw = (cx - rect.left) / rect.width;
    return Math.max(0, Math.min(1, (raw - padFrac) / (1 - 2 * padFrac)));
  };

  const inspectAtClientX = cx => {
    if (!activeChart || !activeChart.times.length) return;
    const st = activeChart;
    const frac = clientXToFrac(cx);
    const targetT = st.tMin + frac * (st.tMax - st.tMin);
    let best = 0, bestDiff = Infinity;
    for (let i = 0; i < st.times.length; i++) {
      const diff = Math.abs(st.times[i] - targetT);
      if (diff < bestDiff) { bestDiff = diff; best = i; }
    }
    if (st.hoverIdx !== best) {
      st.hoverIdx = best;
      drawShotChart();
    }
  };

  svg.addEventListener('wheel', e => {
    if (!activeChart) return;
    e.preventDefault();
    const factor = e.deltaY > 0 ? 1.25 : 0.8;
    zoomShotChart(factor, clientXToFrac(e.clientX));
  }, { passive: false });

  svg.addEventListener('pointerdown', e => {
    if (!activeChart || !e.isPrimary) return;
    const st = activeChart;
    const zoomed = (st.tMin > 0.05 || st.tMax < st.maxT - 0.05);
    if (zoomed && e.pointerType === 'mouse') {
      dragging = true;
      dragStartX = e.clientX;
      dragStartMin = st.tMin;
      dragStartMax = st.tMax;
      try { svg.setPointerCapture(e.pointerId); } catch (_) {}
    } else {
      inspectAtClientX(e.clientX);
    }
  });

  svg.addEventListener('pointermove', e => {
    if (!activeChart) return;
    if (dragging) {
      const rect = svg.getBoundingClientRect();
      const span = dragStartMax - dragStartMin;
      const dt = -((e.clientX - dragStartX) / Math.max(1, rect.width)) * span;
      let nMin = dragStartMin + dt;
      let nMax = dragStartMax + dt;
      if (nMin < 0) { nMin = 0; nMax = span; }
      if (nMax > activeChart.maxT) { nMax = activeChart.maxT; nMin = Math.max(0, activeChart.maxT - span); }
      activeChart.tMin = nMin;
      activeChart.tMax = nMax;
      drawShotChart();
      return;
    }
    inspectAtClientX(e.clientX);
  });

  svg.addEventListener('pointerup', () => { dragging = false; });
  svg.addEventListener('pointerleave', () => {
    dragging = false;
    if (activeChart && activeChart.hoverIdx !== null) {
      activeChart.hoverIdx = null;
      drawShotChart();
    }
  });
  svg.addEventListener('dblclick', () => resetShotZoom());

  svg.addEventListener('touchstart', e => {
    if (!activeChart) return;
    if (e.touches.length === 2) {
      e.preventDefault();
      pinchStartDist = Math.hypot(
        e.touches[0].clientX - e.touches[1].clientX,
        e.touches[0].clientY - e.touches[1].clientY
      );
      pinchStartSpan = activeChart.tMax - activeChart.tMin;
      pinchMidFrac = clientXToFrac((e.touches[0].clientX + e.touches[1].clientX) / 2);
    } else if (e.touches.length === 1) {
      const st = activeChart;
      const zoomed = (st.tMin > 0.05 || st.tMax < st.maxT - 0.05);
      if (zoomed) {
        dragging = true;
        dragStartX = e.touches[0].clientX;
        dragStartMin = st.tMin;
        dragStartMax = st.tMax;
      }
      inspectAtClientX(e.touches[0].clientX);
    }
  }, { passive: false });

  svg.addEventListener('touchmove', e => {
    if (!activeChart) return;
    if (e.touches.length === 2 && pinchStartDist > 10) {
      e.preventDefault();
      const dist = Math.hypot(
        e.touches[0].clientX - e.touches[1].clientX,
        e.touches[0].clientY - e.touches[1].clientY
      );
      const scale = pinchStartDist / Math.max(10, dist);
      const st = activeChart;
      const minSpan = Math.min(st.maxT, 3.0);
      const newSpan = Math.max(minSpan, Math.min(st.maxT, pinchStartSpan * scale));
      const anchorT = st.tMin + (st.tMax - st.tMin) * pinchMidFrac;
      let nMin = anchorT - newSpan * pinchMidFrac;
      let nMax = nMin + newSpan;
      if (nMin < 0) { nMin = 0; nMax = newSpan; }
      if (nMax > st.maxT) { nMax = st.maxT; nMin = Math.max(0, st.maxT - newSpan); }
      st.tMin = nMin;
      st.tMax = nMax;
      drawShotChart();
    } else if (e.touches.length === 1) {
      e.preventDefault();
      if (dragging) {
        const rect = svg.getBoundingClientRect();
        const span = dragStartMax - dragStartMin;
        const dt = -((e.touches[0].clientX - dragStartX) / Math.max(1, rect.width)) * span;
        let nMin = dragStartMin + dt;
        let nMax = dragStartMax + dt;
        if (nMin < 0) { nMin = 0; nMax = span; }
        if (nMax > activeChart.maxT) { nMax = activeChart.maxT; nMin = Math.max(0, activeChart.maxT - span); }
        activeChart.tMin = nMin;
        activeChart.tMax = nMax;
      }
      inspectAtClientX(e.touches[0].clientX);
    }
  }, { passive: false });

  svg.addEventListener('touchend', () => { dragging = false; pinchStartDist = 0; });
}

function renderShotCurve(shot) {
  bindShotChartEvents();
  const curve = (shot && shot.curve) || [];
  if (!curve.length) {
    activeChart = null;
    drawShotChart();
    return;
  }
  const times = curve.map(p => Math.max(0, Number(p[0]) || 0));
  const rawW = curve.map(p => Math.max(0, Number(p[1]) || 0));
  const rawF = curve.map(p => Math.max(0, Number(p[2]) || 0));
  const smF = deriveFlowSeries(times, rawW, rawF, shot.first_drop_s, shot.valve_time_s, shot.flow_source);
  if (shot.first_drop_s !== null && shot.first_drop_s !== undefined) {
    const fdVal = Number(shot.first_drop_s);
    const firstNz = rawW.findIndex(w => w > 0.05);
    if (firstNz > 0 && rawW[firstNz - 1] <= 0.05) {
      const prevT = times[firstNz - 1];
      if ((fdVal - prevT) > 0.15 && fdVal <= times[firstNz] + 0.05) {
        const anchorT = Math.max(prevT + 0.05, Math.min(times[firstNz] - 0.05, fdVal - 0.08));
        times.splice(firstNz, 0, anchorT);
        rawW.splice(firstNz, 0, 0);
        smF.splice(firstNz, 0, 0);
      }
    }
  }
  const maxT = Math.max(1, times[times.length - 1], shot.valve_time_s || 0);
  const maxW = Math.max(10, shot.final_weight_g || 0, ...rawW) * 1.12;
  const maxF = Math.max(2.5, ...smF) * 1.18;
  activeChart = { shot, times, rawW, smF, maxT, maxW, maxF, tMin: 0, tMax: maxT, hoverIdx: null };
  drawShotChart();
}

function renderLiveExtraction(active) {
  _liveRenderMode = true;
  const hdr = document.getElementById('shotCardTitle');
  const body = document.getElementById('shotBody');
  const badge = document.getElementById('shotBadge');
  const hint = document.getElementById('shotHint');
  if (hdr) hdr.textContent = 'Live Extraction';
  body.style.display = 'block';
  const settling = active.state === 'settling';
  badge.className = 'badge ' + (settling ? 'settling' : 'live');
  badge.textContent = settling ? 'Live · Settling' : 'Live · Brewing';
  hint.textContent = settling
    ? 'Valve closed — measuring drip tail and computing dial-in summary...'
    : 'Streaming real-time weight & flow curve from BOOKOO scale...';

  const curG = Number(active.current_weight_g || 0);
  const tgt = active.target_dose_g;
  if (settling && active.valve_cut_g !== null && active.valve_cut_g !== undefined) {
    const drip = Math.max(0, curG - Number(active.valve_cut_g));
    document.getElementById('shotYield').textContent =
      `${curG.toFixed(1)}g (${Number(active.valve_cut_g).toFixed(1)} + ${drip.toFixed(1)})`;
  } else {
    document.getElementById('shotYield').textContent = tgt
      ? `${curG.toFixed(1)}g / ${Number(tgt).toFixed(1)}g`
      : `${curG.toFixed(1)}g`;
  }
  const fd = (active.first_drop_s !== null && active.first_drop_s !== undefined)
    ? `${Number(active.first_drop_s).toFixed(1)}s` : 'waiting...';
  const extS = (active.first_drop_s !== null && active.first_drop_s !== undefined)
    ? Math.max(0, Number(active.elapsed_s || 0) - Number(active.first_drop_s))
    : Number(active.elapsed_s || 0);
  document.getElementById('shotTime').textContent = `${fd} / ${extS.toFixed(1)}s`;
  document.getElementById('shotFlow').textContent =
    `${Number(active.live_flow_gps || 0).toFixed(2)} / ${Number(active.peak_flow_gps || 0).toFixed(2)} g/s`;
  const modeLbl = active.brew_mode === 'bbt' ? 'BBT' : 'BBW';
  document.getElementById('shotValve').textContent =
    `${Number(active.elapsed_s || 0).toFixed(1)}s · ${modeLbl}${tgt ? ` (${Number(tgt).toFixed(1)}g)` : ''}`;

  const syntheticShot = {
    final_weight_g: Math.max(curG, tgt ? Number(tgt) : 10),
    first_drop_s: active.first_drop_s,
    valve_time_s: active.valve_time_s,
    target_dose_g: tgt,
    flow_source: '10hz_reg',
    curve: active.curve || []
  };
  renderShotCurve(syntheticShot);
}

function renderSelectedShot() {
  if (_liveRenderMode) return;
  const body = document.getElementById('shotBody');
  const badge = document.getElementById('shotBadge');
  const hint = document.getElementById('shotHint');
  const shot = cachedShots.find(s => s.id === selectedShotId) || cachedShots[0] || null;
  if (!shot) {
    body.style.display = 'none';
    badge.className = 'badge';
    badge.textContent = 'No shots yet';
    hint.textContent = 'Pull an espresso shot (>= 5 g) to record extraction curve, drip-tail, and dial-in hints.';
    return;
  }
  selectedShotId = shot.id;
  body.style.display = 'block';
  badge.className = 'badge ' + (shot.dial_in_tag || 'balanced');
  badge.textContent = shot.dial_in_label || 'Balanced';
  hint.textContent = shot.dial_in_hint || '';
  const errTxt = (shot.target_dose_g !== null && shot.target_dose_g !== undefined && shot.yield_error_g !== null && shot.yield_error_g !== undefined)
    ? ` · target ${Number(shot.target_dose_g).toFixed(1)}g (${shot.yield_error_g >= 0 ? '+' : ''}${Number(shot.yield_error_g).toFixed(1)}g)`
    : '';
  document.getElementById('shotYield').textContent =
    `${Number(shot.final_weight_g).toFixed(1)}g (${Number(shot.valve_cut_g).toFixed(1)} + ${Number(shot.drip_tail_g).toFixed(1)})${errTxt}`;
  const fd = (shot.first_drop_s !== null && shot.first_drop_s !== undefined) ? `${Number(shot.first_drop_s).toFixed(1)}s` : '--';
  document.getElementById('shotTime').textContent = `${fd} / ${Number(shot.extraction_time_s).toFixed(1)}s`;
  const surgeTxt = (shot.initial_surge_gps !== null && shot.initial_surge_gps !== undefined)
    ? ` (surge ${Number(shot.initial_surge_gps).toFixed(1)})`
    : '';
  document.getElementById('shotFlow').textContent =
    `${Number(shot.avg_flow_gps).toFixed(2)} / ${Number(shot.peak_flow_gps).toFixed(2)} g/s${surgeTxt}`;
  document.getElementById('shotValve').textContent =
    `${Number(shot.valve_time_s).toFixed(1)}s · ${fmtShotWhen(shot.started_at)}`;
  renderShotCurve(shot);

  const hist = document.getElementById('shotHist');
  hist.textContent = '';
  const validTags = new Set(['balanced', 'fast', 'slow', 'choked', 'channeling']);
  cachedShots.forEach(s => {
    const row = document.createElement('div');
    row.className = 'shot-row' + (s.id === selectedShotId ? ' active' : '');
    const t = fmtShotWhen(s.started_at);
    const dtFull = s.started_at ? new Date(s.started_at) : null;
    if (dtFull && !isNaN(dtFull.getTime())) row.title = dtFull.toLocaleString();
    const fdTxt = (s.first_drop_s !== null && s.first_drop_s !== undefined) ? `${Number(s.first_drop_s).toFixed(1)}s` : '--';
    const modeTag = s.brew_mode === 'bbt' ? ' · BBT' : '';

    const meta = document.createElement('span');
    meta.className = 'shot-row-meta';
    const line1 = document.createElement('span');
    const wCode = document.createElement('code');
    wCode.textContent = `${Number(s.final_weight_g).toFixed(1)}g`;
    const tCode = document.createElement('code');
    tCode.textContent = `${Number(s.extraction_time_s).toFixed(1)}s`;
    line1.append(wCode, ' in ', tCode, ` (1st ${fdTxt})${modeTag}`);
    const whenSpan = document.createElement('span');
    whenSpan.className = 'shot-row-when';
    whenSpan.textContent = t;
    meta.append(line1, whenSpan);

    const b = document.createElement('span');
    const safeTag = validTags.has(s.dial_in_tag) ? s.dial_in_tag : 'balanced';
    b.className = `badge ${safeTag}`;
    b.textContent = s.dial_in_label || 'Balanced';

    row.append(meta, b);
    row.onclick = () => { selectedShotId = s.id; renderSelectedShot(); };
    hist.appendChild(row);
  });
}

async function fetchShotHistory() {
  try {
    const r = await fetch('/api/shots');
    const d = await r.json();
    cachedShots = d.shots || [];
    if (cachedShots.length && !cachedShots.some(s => s.id === selectedShotId)) {
      selectedShotId = cachedShots[0].id;
    }
    renderSelectedShot();
  } catch (e) {}
}

function syncLastShot(summary) {
  const sid = summary ? summary.id : null;
  if (sid !== lastShotIdSeen) {
    lastShotIdSeen = sid;
    selectedShotId = sid;
    fetchShotHistory();
  }
}

async function downloadShotsCsv() {
  try {
    const r = await fetch('/api/shots.csv', { cache: 'no-store' });
    if (!r.ok) { toast('CSV export failed'); return; }
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `bookoo-lm-pi-shots-${new Date().toISOString().replace(/[:.]/g, '-')}.csv`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    toast('Exported shot history CSV');
  } catch (e) {
    toast('CSV export error');
  }
}

async function clearShotHistory() {
  await fetch('/api/shots/clear', { method: 'POST' });
  cachedShots = [];
  selectedShotId = null;
  lastShotIdSeen = null;
  renderSelectedShot();
  toast('Shot history cleared');
}
