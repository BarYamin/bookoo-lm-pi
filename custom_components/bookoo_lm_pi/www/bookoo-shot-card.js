/* Interactive BOOKOO LM Bridge Shot Extraction Curve Card for Home Assistant */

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

class BookooShotCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._config = {};
    this._hass = null;
    this._lastKey = null;
    this._chart = null;
    this._initialized = false;
  }

  setConfig(config) {
    if (!config || !config.entity) {
      throw new Error('bookoo-shot-card requires an "entity" (Last shot yield sensor).');
    }
    this._config = {
      title: 'Last Shot Extraction',
      ...config,
    };
    this._lastKey = null;
    this._ensureDom();
    this._syncFromHass();
  }

  set hass(hass) {
    this._hass = hass;
    this._ensureDom();
    this._syncFromHass();
  }

  getCardSize() {
    return 4;
  }

  getGridOptions() {
    return {
      columns: 12,
      min_columns: 6,
      rows: 'auto',
    };
  }

  _ensureDom() {
    if (this._initialized) return;
    this._initialized = true;
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        ha-card {
          padding: 14px 16px;
          color: var(--primary-text-color, #f0f4f8);
          box-sizing: border-box;
          overflow: hidden;
        }
        .hdr {
          display: flex; justify-content: space-between; align-items: center;
          gap: 8px; margin-bottom: 6px;
        }
        .title {
          font-size: 1rem; font-weight: 600; margin: 0;
        }
        .badge {
          display: inline-block; padding: 3px 9px; border-radius: 999px;
          font-size: 0.72rem; font-weight: 700; letter-spacing: 0.02em;
          background: #24303a; color: #cfd8dc; border: 1px solid #3a4a58;
          white-space: nowrap;
        }
        .badge.balanced { background: #142a1b; border-color: #2e7d32; color: #a5d6a7; }
        .badge.fast { background: #2b2412; border-color: #8d6e1f; color: #ffd54f; }
        .badge.slow { background: #132536; border-color: #1e6ea8; color: #4fc3f7; }
        .badge.channeling, .badge.choked { background: #2d1618; border-color: #8e2c32; color: #ef9a9a; }
        .meta {
          font-size: 0.78rem; color: var(--secondary-text-color, #90a4ae);
          margin-bottom: 8px; line-height: 1.35;
        }
        .bar {
          display: flex; justify-content: space-between; align-items: center;
          gap: 8px; margin-bottom: 6px; flex-wrap: wrap;
        }
        .readout {
          font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
          font-size: 0.76rem; color: var(--primary-text-color, #cfd8dc);
          min-height: 1.1em;
        }
        .tools { display: flex; gap: 4px; align-items: center; }
        button {
          background: #161c24; color: #cfd8dc; border: 1px solid #2b3440;
          border-radius: 6px; padding: 3px 8px; font-size: 0.72rem;
          font-weight: 600; cursor: pointer; min-width: 28px;
        }
        button:hover { background: #222b37; }
        button:disabled { opacity: 0.4; cursor: default; }
        svg {
          width: 100%; height: auto; display: block; background: #0d1117;
          border: 1px solid #242a32; border-radius: 10px; margin-bottom: 6px;
          cursor: crosshair; touch-action: none; user-select: none; -webkit-user-select: none;
        }
        .legend {
          display: flex; justify-content: space-between; align-items: center;
          font-size: 0.74rem; color: var(--secondary-text-color, #90a4ae);
        }
      </style>
      <ha-card>
        <div class="hdr">
          <div class="title" id="title">Last Shot Extraction</div>
          <span class="badge" id="badge">No shots yet</span>
        </div>
        <div class="meta" id="meta">Pull an espresso shot (&gt;= 5 g) to record an interactive curve.</div>
        <div class="bar">
          <div class="readout" id="readout"></div>
          <div class="tools">
            <button id="zoomOut" title="Zoom out">−</button>
            <button id="zoomIn" title="Zoom in">+</button>
            <button id="zoomReset" disabled>Reset</button>
          </div>
        </div>
        <svg id="svg" viewBox="0 0 480 175"></svg>
        <div class="legend">
          <span><span style="color:#ffd54f">■</span> Weight (g) · <span style="color:#4fc3f7">■</span> Flow (g/s)</span>
          <span id="legend"></span>
        </div>
      </ha-card>
    `;
    this._bindEvents();
  }

  _bindEvents() {
    const root = this.shadowRoot;
    const svg = root.getElementById('svg');
    root.getElementById('zoomOut').addEventListener('click', () => this._zoom(1.5, 0.5));
    root.getElementById('zoomIn').addEventListener('click', () => this._zoom(0.65, 0.5));
    root.getElementById('zoomReset').addEventListener('click', () => this._resetZoom());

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

    const inspectAt = cx => {
      const st = this._chart;
      if (!st || !st.times.length) return;
      const frac = clientXToFrac(cx);
      const targetT = st.tMin + frac * (st.tMax - st.tMin);
      let best = 0;
      let bestDiff = Infinity;
      for (let i = 0; i < st.times.length; i++) {
        const diff = Math.abs(st.times[i] - targetT);
        if (diff < bestDiff) { bestDiff = diff; best = i; }
      }
      if (st.hoverIdx !== best) {
        st.hoverIdx = best;
        this._draw();
      }
    };

    svg.addEventListener('wheel', e => {
      if (!this._chart) return;
      e.preventDefault();
      this._zoom(e.deltaY > 0 ? 1.25 : 0.8, clientXToFrac(e.clientX));
    }, { passive: false });

    svg.addEventListener('pointerdown', e => {
      const st = this._chart;
      if (!st || !e.isPrimary) return;
      const zoomed = (st.tMin > 0.05 || st.tMax < st.maxT - 0.05);
      if (zoomed && e.pointerType === 'mouse') {
        dragging = true;
        dragStartX = e.clientX;
        dragStartMin = st.tMin;
        dragStartMax = st.tMax;
        try { svg.setPointerCapture(e.pointerId); } catch (_) {}
      } else {
        inspectAt(e.clientX);
      }
    });

    svg.addEventListener('pointermove', e => {
      const st = this._chart;
      if (!st) return;
      if (dragging) {
        const rect = svg.getBoundingClientRect();
        const span = dragStartMax - dragStartMin;
        const dt = -((e.clientX - dragStartX) / Math.max(1, rect.width)) * span;
        let nMin = dragStartMin + dt;
        let nMax = dragStartMax + dt;
        if (nMin < 0) { nMin = 0; nMax = span; }
        if (nMax > st.maxT) { nMax = st.maxT; nMin = Math.max(0, st.maxT - span); }
        st.tMin = nMin;
        st.tMax = nMax;
        this._draw();
        return;
      }
      inspectAt(e.clientX);
    });

    svg.addEventListener('pointerup', () => { dragging = false; });
    svg.addEventListener('pointerleave', () => {
      dragging = false;
      if (this._chart && this._chart.hoverIdx !== null) {
        this._chart.hoverIdx = null;
        this._draw();
      }
    });
    svg.addEventListener('dblclick', () => this._resetZoom());

    svg.addEventListener('touchstart', e => {
      const st = this._chart;
      if (!st) return;
      if (e.touches.length === 2) {
        e.preventDefault();
        pinchStartDist = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        );
        pinchStartSpan = st.tMax - st.tMin;
        pinchMidFrac = clientXToFrac((e.touches[0].clientX + e.touches[1].clientX) / 2);
      } else if (e.touches.length === 1) {
        const zoomed = (st.tMin > 0.05 || st.tMax < st.maxT - 0.05);
        if (zoomed) {
          dragging = true;
          dragStartX = e.touches[0].clientX;
          dragStartMin = st.tMin;
          dragStartMax = st.tMax;
        }
        inspectAt(e.touches[0].clientX);
      }
    }, { passive: false });

    svg.addEventListener('touchmove', e => {
      const st = this._chart;
      if (!st) return;
      if (e.touches.length === 2 && pinchStartDist > 10) {
        e.preventDefault();
        const dist = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        );
        const scale = pinchStartDist / Math.max(10, dist);
        const minSpan = Math.min(st.maxT, 3.0);
        const newSpan = Math.max(minSpan, Math.min(st.maxT, pinchStartSpan * scale));
        const anchorT = st.tMin + (st.tMax - st.tMin) * pinchMidFrac;
        let nMin = anchorT - newSpan * pinchMidFrac;
        let nMax = nMin + newSpan;
        if (nMin < 0) { nMin = 0; nMax = newSpan; }
        if (nMax > st.maxT) { nMax = st.maxT; nMin = Math.max(0, st.maxT - newSpan); }
        st.tMin = nMin;
        st.tMax = nMax;
        this._draw();
      } else if (e.touches.length === 1) {
        e.preventDefault();
        if (dragging) {
          const rect = svg.getBoundingClientRect();
          const span = dragStartMax - dragStartMin;
          const dt = -((e.touches[0].clientX - dragStartX) / Math.max(1, rect.width)) * span;
          let nMin = dragStartMin + dt;
          let nMax = dragStartMax + dt;
          if (nMin < 0) { nMin = 0; nMax = span; }
          if (nMax > st.maxT) { nMax = st.maxT; nMin = Math.max(0, st.maxT - span); }
          st.tMin = nMin;
          st.tMax = nMax;
        }
        inspectAt(e.touches[0].clientX);
      }
    }, { passive: false });

    svg.addEventListener('touchend', () => { dragging = false; pinchStartDist = 0; });
  }

  _zoom(factor, anchorFrac) {
    const st = this._chart;
    if (!st) return;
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
    this._draw();
  }

  _resetZoom() {
    if (!this._chart) return;
    this._chart.tMin = 0;
    this._chart.tMax = this._chart.maxT;
    this._chart.hoverIdx = null;
    this._draw();
  }

  _syncFromHass() {
    if (!this._hass || !this._config.entity) return;
    const stateObj = this._hass.states[this._config.entity];
    const attrs = (stateObj && stateObj.attributes) || {};
    const curve = Array.isArray(attrs.curve) ? attrs.curve : [];
    const key = `${stateObj ? stateObj.state : 'none'}|${attrs.started_at || ''}|${attrs.flow_source || ''}|${curve.length}`;
    if (key === this._lastKey) return;
    this._lastKey = key;

    const root = this.shadowRoot;
    root.getElementById('title').textContent = this._config.title || 'Last Shot Extraction';
    const badge = root.getElementById('badge');
    const meta = root.getElementById('meta');

    if (!stateObj || !curve.length) {
      badge.className = 'badge';
      badge.textContent = 'No shots yet';
      meta.textContent = 'Pull an espresso shot (>= 5 g) to record an interactive curve.';
      this._chart = null;
      this._draw();
      return;
    }

    const finalG = Number(attrs.final_weight_g ?? stateObj.state) || 0;
    const cutG = attrs.valve_cut_g != null ? Number(attrs.valve_cut_g) : null;
    const dripG = attrs.drip_tail_g != null ? Number(attrs.drip_tail_g) : null;
    const extS = attrs.extraction_time_s != null ? Number(attrs.extraction_time_s) : null;
    const fdS = attrs.first_drop_s != null ? Number(attrs.first_drop_s) : null;
    const avgF = attrs.avg_flow_gps != null ? Number(attrs.avg_flow_gps) : null;
    const peakF = attrs.peak_flow_gps != null ? Number(attrs.peak_flow_gps) : null;
    const surgeF = attrs.initial_surge_gps != null ? Number(attrs.initial_surge_gps) : null;
    const targetG = attrs.target_dose_g != null ? Number(attrs.target_dose_g) : null;
    const errG = attrs.yield_error_g != null ? Number(attrs.yield_error_g) : null;

    badge.className = 'badge ' + (attrs.dial_in_tag || 'balanced');
    badge.textContent = attrs.dial_in_label || 'Balanced';

    const parts = [];
    let yTxt = `${finalG.toFixed(1)} g`;
    if (cutG != null && dripG != null) yTxt += ` (${cutG.toFixed(1)} + ${dripG.toFixed(1)})`;
    if (targetG != null && errG != null) yTxt += ` vs ${targetG.toFixed(1)}g (${errG >= 0 ? '+' : ''}${errG.toFixed(1)}g)`;
    parts.push(yTxt);
    if (extS != null) parts.push(`${extS.toFixed(1)}s`);
    if (fdS != null) parts.push(`1st ${fdS.toFixed(1)}s`);
    if (avgF != null && peakF != null) {
      parts.push(`${avgF.toFixed(2)} / ${peakF.toFixed(2)} g/s${surgeF != null ? ` (surge ${surgeF.toFixed(1)})` : ''}`);
    }
    if (attrs.brew_mode === 'bbt') parts.push('BBT');
    meta.textContent = parts.join(' · ');

    const times = curve.map(p => Math.max(0, Number(p[0]) || 0));
    const rawW = curve.map(p => Math.max(0, Number(p[1]) || 0));
    const rawF = curve.map(p => Math.max(0, Number(p[2]) || 0));
    const valveS = Number(attrs.valve_time_s) || 0;
    const smF = deriveFlowSeries(times, rawW, rawF, fdS, valveS, attrs.flow_source);
    if (fdS != null) {
      const firstNz = rawW.findIndex(w => w > 0.05);
      if (firstNz > 0 && rawW[firstNz - 1] <= 0.05) {
        const prevT = times[firstNz - 1];
        if ((fdS - prevT) > 0.15 && fdS <= times[firstNz] + 0.05) {
          const anchorT = Math.max(prevT + 0.05, Math.min(times[firstNz] - 0.05, fdS - 0.08));
          times.splice(firstNz, 0, anchorT);
          rawW.splice(firstNz, 0, 0);
          smF.splice(firstNz, 0, 0);
        }
      }
    }
    const maxT = Math.max(1, times[times.length - 1], valveS);
    const maxW = Math.max(10, finalG, ...rawW) * 1.12;
    const maxF = Math.max(2.5, ...smF) * 1.18;

    this._chart = {
      firstDropS: fdS,
      valveS,
      times,
      rawW,
      smF,
      maxT,
      maxW,
      maxF,
      tMin: 0,
      tMax: maxT,
      hoverIdx: null,
    };
    this._draw();
  }

  _draw() {
    const root = this.shadowRoot;
    const svg = root.getElementById('svg');
    const readout = root.getElementById('readout');
    const resetBtn = root.getElementById('zoomReset');
    const legend = root.getElementById('legend');
    const st = this._chart;
    if (!st || !st.times.length) {
      svg.innerHTML = '<text x="240" y="92" fill="#607d8b" font-size="12" text-anchor="middle">No extraction curve recorded yet</text>';
      readout.textContent = '';
      legend.textContent = '';
      resetBtn.disabled = true;
      return;
    }

    const { firstDropS, valveS, times, rawW, smF, maxT, maxW, maxF, tMin, tMax, hoverIdx } = st;
    const W = 480, H = 175, padL = 12, padR = 12, padT = 22, padB = 22;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const baseY = H - padB;
    const span = Math.max(1.0, tMax - tMin);
    const zoomed = (tMin > 0.05 || tMax < maxT - 0.05);
    resetBtn.disabled = !zoomed;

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
    if (firstDropS != null && firstDropS >= tMin && firstDropS <= tMax) {
      const x1 = xOf(firstDropS);
      const lx = Math.min(W - padR - 22, Math.max(padL + 16, x1)).toFixed(1);
      markers += `<line x1="${x1.toFixed(1)}" y1="${padT}" x2="${x1.toFixed(1)}" y2="${baseY}" stroke="#66bb6a" stroke-dasharray="3,3" stroke-width="1.2" opacity="0.85"/>`;
      markers += `<text x="${lx}" y="${padT - 6}" fill="#81c784" font-size="9.5" font-family="sans-serif" text-anchor="middle">1st</text>`;
    }
    if (valveS > 0 && valveS >= tMin && valveS <= tMax) {
      const xv = xOf(valveS);
      const lx = Math.min(W - padR - 18, Math.max(padL + 18, xv)).toFixed(1);
      markers += `<line x1="${xv.toFixed(1)}" y1="${padT}" x2="${xv.toFixed(1)}" y2="${baseY}" stroke="#ef9a9a" stroke-dasharray="3,3" stroke-width="1.2" opacity="0.85"/>`;
      markers += `<text x="${lx}" y="${padT - 6}" fill="#ef9a9a" font-size="9.5" font-family="sans-serif" text-anchor="middle">Cut</text>`;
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
        cursor =
          `<line x1="${cx.toFixed(1)}" y1="${padT}" x2="${cx.toFixed(1)}" y2="${baseY}" stroke="#cfd8dc" stroke-dasharray="2,2" stroke-width="1" opacity="0.75"/>` +
          `<circle cx="${cx.toFixed(1)}" cy="${yF(hf).toFixed(1)}" r="4" fill="#4fc3f7" stroke="#0d1117" stroke-width="1.5"/>` +
          `<circle cx="${cx.toFixed(1)}" cy="${yW(hw).toFixed(1)}" r="4.3" fill="#ffd54f" stroke="#0d1117" stroke-width="1.5"/>`;
        readout.innerHTML = `<span style="color:#fff">${ht.toFixed(1)}s</span> · <span style="color:#ffd54f">${hw.toFixed(1)} g</span> · <span style="color:#4fc3f7">${hf.toFixed(2)} g/s</span>`;
      }
    } else {
      readout.textContent = zoomed
        ? `Zoomed ${tMin.toFixed(1)}–${tMax.toFixed(1)}s · drag to pan · dbl-click to reset`
        : 'Hover or drag to inspect · scroll/pinch to zoom';
    }

    svg.innerHTML =
      `<defs>` +
        `<clipPath id="clip"><rect x="${padL}" y="${padT - 2}" width="${plotW}" height="${plotH + 4}"/></clipPath>` +
        `<linearGradient id="gW" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#ffd54f" stop-opacity="0.22"/><stop offset="100%" stop-color="#ffd54f" stop-opacity="0.01"/></linearGradient>` +
        `<linearGradient id="gF" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#4fc3f7" stop-opacity="0.22"/><stop offset="100%" stop-color="#4fc3f7" stop-opacity="0.01"/></linearGradient>` +
      `</defs>` +
      grid +
      `<line x1="${padL}" y1="${baseY}" x2="${W - padR}" y2="${baseY}" stroke="#2b3440" stroke-width="1"/>` +
      markers +
      `<g clip-path="url(#clip)">` +
        `<path fill="url(#gF)" d="${fArea}"/>` +
        `<path fill="url(#gW)" d="${wArea}"/>` +
        `<path fill="none" stroke="#4fc3f7" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" opacity="0.92" d="${fLine}"/>` +
        `<path fill="none" stroke="#ffd54f" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" d="${wLine}"/>` +
      `</g>` +
      cursor +
      ticks;
    legend.textContent = `${tMin.toFixed(0)}–${tMax.toFixed(0)}s · max ${maxW.toFixed(0)}g / ${maxF.toFixed(1)} g/s`;
  }
}

if (!customElements.get('bookoo-shot-card')) {
  customElements.define('bookoo-shot-card', BookooShotCard);
}

window.customCards = window.customCards || [];
if (!window.customCards.some(c => c.type === 'bookoo-shot-card')) {
  window.customCards.push({
    type: 'bookoo-shot-card',
    name: 'BOOKOO Shot Curve',
    description: 'Interactive espresso extraction curve (weight & flow) with hover/touch scrub and zoom/pan.',
  });
}
