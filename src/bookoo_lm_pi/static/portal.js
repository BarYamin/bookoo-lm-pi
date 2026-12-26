const _rawFetch = window.fetch.bind(window);
const _isHaProxy = window.location.pathname.indexOf('/bookoo_lm_pi/') !== -1;
const _apiPrefix = '/' + 'api/';
window.fetch = async (input, init) => {
  const opts = Object.assign({}, init || {});
  const urlStr = (typeof input === 'string') ? input : (input && input.url ? input.url : '');
  const sess = _isHaProxy ? null : BK_AUTH.loadSession();
  if (sess && urlStr) {
    try {
      const u = new URL(urlStr, window.location.origin);
      if (u.origin === window.location.origin && u.pathname.startsWith(_apiPrefix)) {
        const method = (opts.method || 'GET').toUpperCase();
        const bodyStr = (typeof opts.body === 'string') ? opts.body : '';
        const hdrs = new Headers(opts.headers || {});
        if (!hdrs.has('Authorization')) {
          hdrs.set('Authorization', BK_AUTH.buildHeader(sess, method, u.pathname + u.search, bodyStr));
        }
        opts.headers = hdrs;
      }
    } catch (_) {}
  }
  return _rawFetch(input, opts);
};
let _reloadingForAuth = false;
async function handleAuthExpired() {
  if (_reloadingForAuth) return;
  _reloadingForAuth = true;
  BK_AUTH.clearSession();
  try { await _rawFetch('/api/auth/logout', { method: 'POST' }); } catch (_) {}
  window.location.reload();
}
const VALID_TABS = ['live', 'scale', 'brew', 'labs', 'system'];
function switchTab(tabId) {
  const next = VALID_TABS.includes(tabId) ? tabId : 'live';
  document.querySelectorAll('.tab-btn').forEach(btn => {
    const active = btn.dataset.tab === next;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  document.querySelectorAll('.tab-panel').forEach(panel => {
    panel.classList.toggle('active', panel.id === 'tab-' + next);
  });
  try { sessionStorage.setItem('bk_active_tab', next); } catch (_) {}
}
(function initTab() {
  const hashTab = (window.location.hash || '').replace('#', '');
  let saved = '';
  try { saved = sessionStorage.getItem('bk_active_tab') || ''; } catch (_) {}
  switchTab(VALID_TABS.includes(hashTab) ? hashTab : (VALID_TABS.includes(saved) ? saved : 'live'));
})();
let nameDirty = false;
let standbyDirty = false;
let firstDropDirty = false;
let pairingActive = false;
let releaseActive = false;
let lastLogText = '';
let bridgeVersion = null;
let uptimeAnchorMs = null;
let ghBusy = '';
const advInput = document.getElementById('advName');
advInput.addEventListener('input', () => { nameDirty = true; });
const standbyInput = document.getElementById('standbyInput');
standbyInput.addEventListener('input', () => { standbyDirty = true; });
const firstDropInput = document.getElementById('firstDropInput');
firstDropInput.addEventListener('input', () => { firstDropDirty = true; });
let scannedScales = [];

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(window._tt);
  window._tt = setTimeout(() => el.classList.remove('show'), 2400);
}

function fmtTimer(sec) {
  const t = Math.max(0, Math.floor(sec * 10));
  const m = String(Math.floor(t / 600) % 60).padStart(2, '0');
  const s = String(Math.floor(t / 10) % 60).padStart(2, '0');
  return `${m}:${s}.${t % 10}`;
}

function fmtCountdown(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return m > 0 ? `${m}m ${String(r).padStart(2, '0')}s` : `${r}s`;
}

function fmtUptime(totalSec) {
  const s = Math.max(0, Math.floor(totalSec || 0));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  const pad = n => String(n).padStart(2, '0');
  if (d > 0) return `${d}d ${pad(h)}h ${pad(m)}m ${pad(r)}s`;
  if (h > 0) return `${h}h ${pad(m)}m ${pad(r)}s`;
  if (m > 0) return `${m}m ${pad(r)}s`;
  return `${r}s`;
}

function renderUptime() {
  if (bridgeVersion === null || uptimeAnchorMs === null) return;
  const sec = Math.max(0, Math.floor((performance.now() - uptimeAnchorMs) / 1000));
  document.getElementById('ver').textContent = `v${bridgeVersion} · up ${fmtUptime(sec)}`;
}

function syncUptime(version, uptimeSec) {
  const verChanged = bridgeVersion !== version;
  bridgeVersion = version;
  const expectedAnchor = performance.now() - Math.max(0, Number(uptimeSec) || 0) * 1000;
  const anchorChanged = uptimeAnchorMs === null || Math.abs(expectedAnchor - uptimeAnchorMs) > 2500;
  if (anchorChanged) {
    uptimeAnchorMs = expectedAnchor;
  }
  if (verChanged || anchorChanged) {
    renderUptime();
  }
}

let _activeBrewLive = false;
let _bookooConnected = false;
let _sseConnected = false;
let _liveRenderMode = false;
let _scaleType = 'bookoo';
let _scaleBrand = 'BOOKOO';
let _scaleCaps = null;

function hasScaleCap(cap) {
  if (!_scaleCaps || typeof _scaleCaps !== 'object') return true;
  return _scaleCaps[cap] !== false;
}

function syncScaleDriverUi(bk) {
  if (!bk) return;
  const nextType = bk.scale_type || 'bookoo';
  const nextBrand = bk.display_name || 'BOOKOO';
  const nextCaps = (bk.capabilities && typeof bk.capabilities === 'object') ? bk.capabilities : null;
  _scaleType = nextType;
  _scaleCaps = nextCaps;
  if (nextBrand !== _scaleBrand) {
    _scaleBrand = nextBrand;
    const h1 = document.getElementById('portalTitle');
    if (h1) h1.textContent = `${nextBrand} ↔ Linea Mini`;
    document.title = `${nextBrand} ↔ Linea Mini Bridge`;
    const ctlTitle = document.getElementById('scaleControlsTitle');
    if (ctlTitle) ctlTitle.textContent = `${nextBrand} Scale Controls`;
    const relDesc = document.getElementById('releaseDesc');
    if (relDesc) relDesc.textContent = `Need the official ${nextBrand} app? Release the scale so your phone can connect:`;
    const pairLink = document.getElementById('pairShortcut');
    if (pairLink) pairLink.textContent = `Pair a ${nextBrand} scale →`;
    const autoShutLbl = document.getElementById('autoShutdownLbl');
    if (autoShutLbl) autoShutLbl.textContent = `Auto power-off ${nextBrand} when Linea Mini enters standby`;
    document.querySelectorAll('.brand-name').forEach(el => { el.textContent = nextBrand; });
  }
  const tapHint = document.getElementById('tapGesturesHint');
  if (tapHint) {
    tapHint.textContent = hasScaleCap('tap_chime')
      ? '(emits HA event + 2 beeps; paused while brewing)'
      : '(emits HA event; paused while brewing)';
  }
  if (nextCaps) {
    document.querySelectorAll('[data-cap]').forEach(el => {
      const cap = el.getAttribute('data-cap');
      if (!cap) return;
      if (nextCaps[cap] === false) {
        el.style.display = 'none';
      } else if (el.style.display === 'none' && !['fastStartupRow', 'bkModeSection', 'bkUltraSection'].includes(el.id)) {
        el.style.display = '';
      }
    });
  }
}

async function poll() {
  try {
    const r = await fetch('/api/status', { cache: 'no-store' });
    if (r.status === 401) { await handleAuthExpired(); return; }
    const d = await r.json();
    applyStatus(d);
  } catch (e) {}
}

function applyStatus(d) {
  try {
    syncUptime(d.version, d.uptime_s);
    syncAuthUi(!!(d.auth && d.auth.enabled));
    syncScaleDriverUi(d.bookoo);

    const wEl = document.getElementById('weight');
    if (d.bookoo.connected && d.bookoo.fresh) {
      wEl.textContent = `${d.bookoo.grams.toFixed(2)} g`;
      wEl.classList.remove('stale');
    } else {
      wEl.textContent = '--.- g';
      wEl.classList.add('stale');
    }
    document.getElementById('timer').textContent = fmtTimer(d.mini.timer_s || 0);
    document.getElementById('flow').textContent = `${(d.bookoo.flow_gps || 0).toFixed(2)} g/s`;
    document.getElementById('batt').textContent = d.bookoo.connected ? `${d.bookoo.battery}%` : '--%';
    document.getElementById('tareBtn').disabled = !d.bookoo.connected;

    // Live target-dose progress bar
    const doseWrap = document.getElementById('doseBarWrap');
    const targetDose = (d.active_shot && d.active_shot.target_dose_g) || d.mini.target_dose_g;
    if (doseWrap && d.mini.connected && targetDose && Number(targetDose) > 0) {
      const tgt = Number(targetDose);
      const curG = (d.active_shot && typeof d.active_shot.current_weight_g === 'number')
        ? Math.max(0, d.active_shot.current_weight_g)
        : (d.bookoo.connected && d.bookoo.fresh ? Math.max(0, Number(d.bookoo.grams) || 0) : 0);
      const pct = Math.max(0, Math.min(100, (curG / tgt) * 100));
      doseWrap.style.display = 'block';
      document.getElementById('doseBarLbl').textContent = d.mini.brew_by_time_enabled
        ? `BBT ${Number(d.mini.brew_by_time_sec || 28).toFixed(0)}s · TARGET ${tgt.toFixed(1)} g`
        : `TARGET DOSE ${tgt.toFixed(1)} g`;
      document.getElementById('doseBarVal').textContent = `${curG.toFixed(1)} / ${tgt.toFixed(1)} g · ${Math.round(pct)}%`;
      const fill = document.getElementById('doseBarFill');
      fill.style.width = `${pct.toFixed(1)}%`;
      fill.className = 'dose-fill' + (curG > tgt * 1.05 ? ' over' : (curG >= tgt * 0.94 ? ' near' : ''));
    } else if (doseWrap) {
      doseWrap.style.display = 'none';
    }

    const bkConn = !!d.bookoo.connected;
    _bookooConnected = bkConn;
    const relRem = d.bookoo.released_remaining_s || 0;
    releaseActive = relRem > 0;
    document.getElementById('smoothCheck').disabled = !bkConn;
    if (bkConn && d.bookoo.flow_smoothing !== null && d.bookoo.flow_smoothing !== undefined) {
      document.getElementById('smoothCheck').checked = !!d.bookoo.flow_smoothing;
    }
    const beepSel = document.getElementById('beepSelect');
    beepSel.disabled = !bkConn;
    if (bkConn && d.bookoo.buzzer_level !== null && d.bookoo.buzzer_level !== undefined && document.activeElement !== beepSel) {
      beepSel.value = String(d.bookoo.buzzer_level);
    }
    standbyInput.disabled = !bkConn;
    document.getElementById('standbyBtn').disabled = !bkConn;
    if (bkConn && d.bookoo.standby_minutes !== null && d.bookoo.standby_minutes !== undefined && !standbyDirty && document.activeElement !== standbyInput) {
      standbyInput.value = String(d.bookoo.standby_minutes);
    }
    document.getElementById('tareStartBtn').disabled = !bkConn;
    document.getElementById('shutdownBtn').disabled = !bkConn;
    const relBtn = document.getElementById('releaseBtn');
    relBtn.textContent = releaseActive
      ? `Resume Auto-Reconnect (${fmtCountdown(relRem)})`
      : `Release ${_scaleBrand} (5 min)`;
    relBtn.className = releaseActive ? 'primary' : '';

    const bkDot = document.getElementById('bkDot');
    bkDot.className = 'dot ' + (d.bookoo.connected && d.bookoo.fresh ? 'ok' : ((d.bookoo.bound_mac && !releaseActive) ? 'wait' : ''));
    document.getElementById('forgetBtn').disabled = !d.bookoo.bound_mac;
    document.getElementById('bkTitle').textContent = d.bookoo.bound_name ? `${_scaleBrand} · ${d.bookoo.bound_name}` : `${_scaleBrand} Scale`;
    const bkMeta = [];
    if (d.bookoo.model) bkMeta.push(d.bookoo.model === 'ultra' ? 'Ultra' : 'Mini');
    if (d.bookoo.firmware_version) bkMeta.push(`v${d.bookoo.firmware_version}`);
    if (d.bookoo.current_mode_label) bkMeta.push(d.bookoo.current_mode_label);
    if (d.bookoo.serial_number) bkMeta.push(d.bookoo.serial_number);
    const bkMetaStr = bkMeta.length ? ` · ${bkMeta.join(' · ')}` : '';
    document.getElementById('bkSub').textContent = releaseActive
      ? `Released for official BOOKOO app (${fmtCountdown(relRem)} left)`
      : (d.bookoo.connected
        ? `Connected (${d.bookoo.battery}%)${bkMetaStr} · ${d.bookoo.bound_mac || ''}`
        : (d.bookoo.bound_mac ? `Waiting for ${d.bookoo.bound_mac}...` : 'No scale paired — click Scan BOOKOO to choose one'));
    const pairShortcut = document.getElementById('pairShortcut');
    if (pairShortcut) pairShortcut.style.display = d.bookoo.bound_mac ? 'none' : 'inline-block';
    const scaleFw = d.bookoo.firmware_update || null;
    const scaleFwAvail = !!(scaleFw && scaleFw.update_available);
    const scaleTabDot = document.getElementById('scaleTabDot');
    if (scaleTabDot) scaleTabDot.classList.toggle('show', releaseActive || scaleFwAvail || d.bookoo.bbw_compatible_mode === false);
    const scaleFwSec = document.getElementById('scaleFwSection');
    if (scaleFwSec && hasScaleCap('firmware_check') && scaleFw && (scaleFw.installed_version || scaleFw.latest_version)) {
      scaleFwSec.style.display = 'block';
      const mdl = scaleFw.model === 'ultra' ? 'BOOKOO Ultra' : (scaleFw.model === 'mini' ? 'BOOKOO Mini' : 'BOOKOO Scale');
      document.getElementById('scaleFwTitle').textContent = `${mdl} Firmware`;
      const instTxt = scaleFw.installed_version ? `v${scaleFw.installed_version}` : 'unknown';
      const latTxt = scaleFw.latest_version ? `v${scaleFw.latest_version}` : 'not checked yet';
      const agoTxt = (scaleFw.last_checked_ago_s !== null && scaleFw.last_checked_ago_s !== undefined)
        ? ` · checked ${fmtUptime(scaleFw.last_checked_ago_s)} ago` : '';
      document.getElementById('scaleFwSub').textContent = `Installed ${instTxt} · Latest ${latTxt}${agoTxt}`;
      const fwBadge = document.getElementById('scaleFwBadge');
      if (scaleFw.update_available) {
        fwBadge.textContent = `v${scaleFw.latest_version}`;
        fwBadge.className = 'badge fast';
        fwBadge.title = `Update available: v${scaleFw.latest_version}`;
        fwBadge.setAttribute('aria-label', `Update available: v${scaleFw.latest_version}`);
      } else if (scaleFw.installed_version && scaleFw.latest_version) {
        fwBadge.textContent = '✓';
        fwBadge.className = 'fw-ok';
        fwBadge.title = 'Up to date';
        fwBadge.setAttribute('aria-label', 'Up to date');
      } else {
        fwBadge.textContent = scaleFw.checking ? '…' : '?';
        fwBadge.className = 'badge';
        fwBadge.title = scaleFw.checking ? 'Checking...' : 'Unknown';
        fwBadge.setAttribute('aria-label', fwBadge.title);
      }
      const chkBtn = document.getElementById('scaleFwCheckBtn');
      if (chkBtn) chkBtn.disabled = !!scaleFw.checking;
      const fwBanner = document.getElementById('scaleFwBanner');
      if (scaleFw.update_available) {
        fwBanner.className = 'ota-banner show';
        document.getElementById('scaleFwBannerMsg').textContent =
          `Update available: v${scaleFw.installed_version} → v${scaleFw.latest_version}. Click "Release BOOKOO (5 min)" below and update via the official BOOKOO N app.`;
        const notesWrap = document.getElementById('scaleFwNotesWrap');
        if (scaleFw.release_notes) {
          notesWrap.style.display = 'block';
          document.getElementById('scaleFwNotes').textContent = scaleFw.release_notes;
        } else {
          notesWrap.style.display = 'none';
        }
      } else if (scaleFw.last_error) {
        fwBanner.className = 'ota-banner show err';
        document.getElementById('scaleFwBannerMsg').textContent = `Firmware check error: ${scaleFw.last_error}`;
        document.getElementById('scaleFwNotesWrap').style.display = 'none';
      } else {
        fwBanner.className = 'ota-banner';
      }
    } else if (scaleFwSec) {
      scaleFwSec.style.display = 'none';
    }
    document.getElementById('autoCompatibleModeCheck').checked = d.bookoo.auto_compatible_mode !== false;
    document.getElementById('tapGesturesCheck').checked = d.bookoo.tap_gestures_enabled !== false;
    document.getElementById('autoTareOnCupCheck').checked = d.bookoo.auto_tare_on_cup !== false;
    const fsRow = document.getElementById('fastStartupRow');
    const hasFastStartup = hasScaleCap('fast_startup') && bkConn && (
      d.bookoo.fast_startup !== null && d.bookoo.fast_startup !== undefined
      || (d.bookoo.model === 'mini' && (d.bookoo.firmware_raw || 0) >= 151)
    );
    if (fsRow) {
      fsRow.style.display = hasFastStartup ? 'flex' : 'none';
      const fsSel = document.getElementById('fastStartupSel');
      if (hasFastStartup && fsSel && d.bookoo.fast_startup !== null && d.bookoo.fast_startup !== undefined && document.activeElement !== fsSel) {
        fsSel.value = d.bookoo.fast_startup ? '1' : '0';
      }
    }
    const tgChk = document.getElementById('touchGuardCheck');
    const tgHint = document.getElementById('touchGuardHint');
    const hasTouchGuard = hasScaleCap('touch_guard') && bkConn && (
      d.bookoo.touch_guard !== null && d.bookoo.touch_guard !== undefined
      || (d.bookoo.model === 'mini' && (d.bookoo.firmware_raw || 0) >= 151)
    );
    if (tgChk) {
      tgChk.disabled = !hasTouchGuard;
      if (d.bookoo.touch_guard !== null && d.bookoo.touch_guard !== undefined) {
        tgChk.checked = !!d.bookoo.touch_guard;
      } else if (!bkConn) {
        tgChk.checked = false;
      }
      if (tgHint) {
        tgHint.textContent = hasTouchGuard
          ? '(Mini v1.5.1+ · guards accidental short-hold mode switch & power-off)'
          : (bkConn ? '(requires BOOKOO Mini v1.5.1+)' : '(connect BOOKOO Mini v1.5.1+ to configure)');
      }
    }
    const bkModeSec = document.getElementById('bkModeSection');
    const hasMode = bkConn && d.bookoo.current_mode !== null && d.bookoo.current_mode !== undefined;
    bkModeSec.style.display = hasMode ? 'block' : 'none';
    if (hasMode) {
      const isUltra = d.bookoo.model === 'ultra';
      document.getElementById('bkModeOpt2').textContent = isUltra ? 'Ratio' : 'Auto';
      document.getElementById('modeVis2Lbl').textContent = isUltra ? 'Ratio' : 'Auto';
      document.getElementById('modeVis3Wrap').style.display = isUltra ? 'flex' : 'none';
      const badge = document.getElementById('bkModeBadge');
      badge.textContent = d.bookoo.current_mode_label || `Mode ${d.bookoo.current_mode}`;
      badge.style.color = d.bookoo.bbw_compatible_mode === false ? 'var(--amber)' : 'var(--green)';
      const mSel = document.getElementById('bkModeSelect');
      if (document.activeElement !== mSel) mSel.value = String(d.bookoo.current_mode);
      const mask = d.bookoo.enabled_modes_mask;
      if (mask !== null && mask !== undefined) {
        [0, 1, 2, 3].forEach(idx => {
          const el = document.getElementById(`modeVis${idx}`);
          if (el) el.checked = ((mask >> idx) & 1) === 1;
        });
      }
    }
    const bkUltraSec = document.getElementById('bkUltraSection');
    const showUltra = bkConn && d.bookoo.model === 'ultra';
    bkUltraSec.style.display = showUltra ? 'block' : 'none';
    if (showUltra && d.bookoo.ultra) {
      const u = d.bookoo.ultra;
      const wl = document.getElementById('ultraWeightLimitSel');
      if (u.weight_limit_code && document.activeElement !== wl) wl.value = String(u.weight_limit_code);
      const bc = document.getElementById('ultraBodyColorSel');
      if (u.body_color_code && document.activeElement !== bc) bc.value = String(u.body_color_code);
      const ast = document.getElementById('ultraAutoStopSel');
      if (u.auto_stop_timing !== null && u.auto_stop_timing !== undefined && document.activeElement !== ast) {
        ast.value = String(u.auto_stop_timing);
      }
    }

    const lmDot = document.getElementById('lmDot');
    lmDot.className = 'dot ' + (d.mini.connected ? 'ok' : ((d.mini.advertising || d.mini.client_subscribed) ? 'wait' : ''));
    document.getElementById('lmTitle').textContent = `Linea Mini (${d.mini.advertise_name})`;
    const pairRem = d.mini.pairing_remaining_s || 0;
    pairingActive = pairRem > 0;
    document.getElementById('pairBtn').textContent = pairingActive
      ? `Stop Pairing / Test (${pairRem}s)`
      : 'Pairing / Test Mode (3m)';
    document.getElementById('keepaliveCheck').checked = !!d.mini.keepalive_when_off;
    document.getElementById('autoShutdownCheck').checked = d.mini.auto_shutdown_on_standby !== false;
    document.getElementById('readyChimeCheck').checked = d.mini.ready_chime_enabled !== false;
    document.getElementById('firstDropCheck').checked = !!d.mini.timer_start_on_first_drop;
    if (d.mini.first_drop_threshold_g !== null && d.mini.first_drop_threshold_g !== undefined && !firstDropDirty && document.activeElement !== firstDropInput) {
      firstDropInput.value = Number(d.mini.first_drop_threshold_g).toFixed(1);
    }
    const bbt = d.mini.brew_by_time || {};
    const bbtReady = !!bbt.ready;
    const bbtRefs = Number(bbt.reference_shots || 0);
    const bbtMin = Math.max(1, Number(bbt.min_reference_shots || 3));
    const bbtPct = Math.min(100, Math.round((bbtRefs / bbtMin) * 100));
    document.getElementById('bbtStatusText').textContent = bbt.status_text || `Gathering BBW data (${bbtRefs}/${bbtMin} real BBW shots)`;
    const bbtProg = document.getElementById('bbtProg');
    bbtProg.className = 'exp-prog' + (bbtReady ? ' ready' : '');
    document.getElementById('bbtProgBar').style.width = `${bbtPct}%`;
    const bbtChk = document.getElementById('bbtEnableCheck');
    bbtChk.disabled = !bbtReady;
    bbtChk.checked = bbtReady && !!d.mini.brew_by_time_enabled;
    const labsTabDot = document.getElementById('labsTabDot');
    if (labsTabDot) labsTabDot.classList.toggle('show', bbtReady && !!d.mini.brew_by_time_enabled);
    const doseTxt = (d.mini.target_dose_g !== null && d.mini.target_dose_g !== undefined)
      ? `(active Dose ${Number(d.mini.target_dose_g).toFixed(1)}g)`
      : (d.mini.connected ? "(select Dose 1 or 2 — Continuous won't auto-stop)" : '');
    document.getElementById('bbtDoseHint').textContent = doseTxt;
    document.getElementById('bbtFirstDropCheck').checked = !!d.mini.brew_by_time_from_first_drop;
    if (d.mini.brew_by_time_sec !== null && d.mini.brew_by_time_sec !== undefined && !bbtSecDirty && document.activeElement !== bbtSecInput) {
      bbtSecInput.value = Number(d.mini.brew_by_time_sec).toFixed(1);
    }
    document.getElementById('bleDebugCheck').checked = !!d.mini.ble_debug;

    if (d.mini.connected) {
      const srcTag = d.bookoo.connected && d.bookoo.fresh ? '' : ' · 0.00g Keepalive';
      document.getElementById('lmSub').textContent =
        `Connected${d.mini.lm_bbw ? ' · LM BBW' : ''}${srcTag}${d.mini.streaming ? ` · ${d.mini.stream_hz} Hz` : ''}`;
    } else if (d.mini.client_subscribed) {
      document.getElementById('lmSub').textContent = 'Client subscribed (awaiting IDENTIFY...)';
    } else if (d.mini.advertising) {
      document.getElementById('lmSub').textContent = pairingActive
        ? `Advertising ${d.mini.advertise_name} (Pairing/Test ${pairRem}s)`
        : `Advertising ${d.mini.advertise_name}`;
    } else {
      document.getElementById('lmSub').textContent = 'Smart Standby (advertises when BOOKOO turns ON)';
    }

    document.getElementById('staticMac').textContent = d.mini.static_mac || 'Unavailable';
    if (!nameDirty && document.activeElement !== advInput) {
      advInput.value = d.mini.advertise_name || 'LMZ-BOOKOO';
    }

    if (d.ota) {
      document.getElementById('ghRepo').textContent = d.ota.github_repo || 'BarYamin/bookoo-lm-pi';
      const ch = d.ota.channel === 'beta' ? 'beta' : 'stable';
      const st = document.getElementById('ghChannelState');
      st.textContent = ch === 'beta' ? 'Beta (Experimental)' : 'Stable';
      st.style.color = ch === 'beta' ? '#ffd54f' : '#4fc3f7';
      const chSel = document.getElementById('otaChannelSel');
      if (chSel && document.activeElement !== chSel) chSel.value = ch;

      const checking = !!d.ota.checking || ghBusy === 'check';
      const updAvail = !!d.ota.update_available;
      const latestVer = d.ota.latest_version || null;
      const curVer = d.ota.current_version || d.version || '';
      const pollMin = Math.max(1, Math.round((d.ota.poll_interval_s || 900) / 60));
      const agoTxt = (d.ota.last_checked_ago_s !== null && d.ota.last_checked_ago_s !== undefined)
        ? ` · checked ${fmtCountdown(d.ota.last_checked_ago_s)} ago`
        : '';
      const relTag = (d.ota.release && d.ota.release.tag_name) ? ` · ${d.ota.release.tag_name}` : '';

      const updEl = document.getElementById('ghUpdateStatus');
      if (checking) {
        updEl.textContent = `Checking GitHub Releases (${ch}) for latest version...`;
        updEl.style.color = '#ffa726';
      } else if (updAvail && latestVer) {
        updEl.textContent = `Update available (${ch}): v${latestVer} (installed v${curVer}${agoTxt})`;
        updEl.style.color = '#66bb6a';
      } else if (latestVer) {
        updEl.textContent = `Up to date — latest ${ch} is v${latestVer}${relTag}${agoTxt} (auto-checks every ${pollMin}m)`;
        updEl.style.color = '#90a4ae';
      } else if (d.ota.last_error) {
        updEl.textContent = `Last check failed: ${d.ota.last_error}${agoTxt}`;
        updEl.style.color = '#ef9a9a';
      } else {
        updEl.textContent = `Auto-checks every ${pollMin} min — click Check Latest to check now`;
        updEl.style.color = '#90a4ae';
      }

      const checkBtn = document.getElementById('ghCheckBtn');
      const pullBtn = document.getElementById('ghPullBtn');
      checkBtn.disabled = checking || ghBusy === 'pull';
      checkBtn.textContent = checking ? 'Checking...' : 'Check Latest';
      pullBtn.disabled = !updAvail || checking || !!ghBusy;
      const sysTabDot = document.getElementById('sysTabDot');
      if (sysTabDot) sysTabDot.classList.toggle('show', !!updAvail);
      pullBtn.textContent = ghBusy === 'pull'
        ? 'Installing...'
        : (updAvail && latestVer ? `Pull & Install v${latestVer}` : 'Pull & Install');
    }

    if (Array.isArray(d.logs)) {
      const lb = document.getElementById('logBox');
      const newLogs = d.logs.join('\n');
      const sel = window.getSelection ? window.getSelection().toString() : '';
      if (newLogs !== lastLogText && !sel) {
        const atBottom = lb.scrollHeight - lb.scrollTop - lb.clientHeight < 30;
        lb.textContent = newLogs;
        lastLogText = newLogs;
        if (atBottom) lb.scrollTop = lb.scrollHeight;
      }
    }
    _activeBrewLive = !!(d.active_shot || (d.mini && d.mini.timer_running));
    if (d.active_shot && (d.active_shot.state === 'brewing' || d.active_shot.state === 'settling')) {
      renderLiveExtraction(d.active_shot);
    } else {
      if (_liveRenderMode) {
        _liveRenderMode = false;
        const hdr = document.getElementById('shotCardTitle');
        if (hdr) hdr.textContent = 'Last Shot & Dial-In';
        loadShots(true);
      }
      syncLastShot(d.last_shot || null);
    }
  } catch (e) {}
}

let cachedShots = [];
let lastShotIdSeen = '__init__';
let selectedShotId = null;
let bbtSecDirty = false;
const bbtSecInput = document.getElementById('bbtSecInput');
bbtSecInput.addEventListener('input', () => { bbtSecDirty = true; });

async function toggleBbtEnabled(enabled) {
  const r = await fetch('/api/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ brew_by_time_enabled: enabled })
  });
  const d = await r.json();
  if (!r.ok) {
    toast(d.error || 'Need more BBW shots before enabling Brew-by-Time');
    document.getElementById('bbtEnableCheck').checked = false;
  } else {
    toast(d.brew_by_time_enabled ? 'Brew-by-Time (Experimental) ON' : 'Brew-by-Time OFF (standard BBW)');
  }
  poll();
}

async function setBbtSec() {
  const val = parseFloat(bbtSecInput.value);
  if (isNaN(val) || val < 5 || val > 60) { toast('Enter 5–60 s'); return; }
  const r = await fetch('/api/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ brew_by_time_sec: val })
  });
  const d = await r.json();
  if (!r.ok) { toast(d.error || 'Failed to set target time'); return; }
  bbtSecDirty = false;
  bbtSecInput.value = Number(d.brew_by_time_sec).toFixed(1);
  toast(`Brew-by-Time target set to ${Number(d.brew_by_time_sec).toFixed(1)} s`);
  poll();
}

async function toggleBbtFirstDrop(enabled) {
  await fetch('/api/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ brew_by_time_from_first_drop: enabled })
  });
  toast(enabled ? 'Brew-by-Time counts from 1st drop' : 'Brew-by-Time counts from valve open');
  poll();
}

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

async function tareScale() {
  const r = await fetch('/api/bookoo/tare', { method: 'POST' });
  const d = await r.json();
  toast(d.ok ? 'Sent TARE to BOOKOO' : 'BOOKOO not connected');
}

async function tareStartScale() {
  const r = await fetch('/api/bookoo/tare-start', { method: 'POST' });
  const d = await r.json();
  toast(d.ok ? 'Sent TARE + START to BOOKOO' : 'BOOKOO not connected');
}

async function toggleSmoothing(enabled) {
  const r = await fetch('/api/bookoo/settings', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ flow_smoothing: enabled })
  });
  const d = await r.json();
  toast(d.ok ? (enabled ? 'Flow smoothing ON' : 'Flow smoothing OFF') : 'BOOKOO not connected');
  poll();
}

async function setBeepLevel(rawVal) {
  const level = Math.max(0, Math.min(5, parseInt(rawVal, 10) || 0));
  const r = await fetch('/api/bookoo/settings', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ buzzer_level: level })
  });
  const d = await r.json();
  toast(d.ok ? (level === 0 ? 'Buzzer muted (0)' : `Buzzer volume set to ${level}`) : 'BOOKOO not connected');
  poll();
}

async function setStandbyMinutes() {
  const val = parseInt(standbyInput.value, 10);
  if (isNaN(val) || val < 5 || val > 30) {
    toast('Enter an auto-standby value between 5 and 30 min');
    return;
  }
  const r = await fetch('/api/bookoo/settings', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ standby_minutes: val })
  });
  const d = await r.json();
  standbyDirty = false;
  toast(d.ok ? `Auto-standby set to ${val} min` : 'BOOKOO not connected');
  poll();
}

async function setFastStartup(rawVal) {
  const enabled = String(rawVal) === '1';
  const r = await fetch('/api/bookoo/settings', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ fast_startup: enabled })
  });
  const d = await r.json();
  toast(d.ok ? (enabled ? 'Power-on set to Short press' : 'Power-on set to Long press') : 'BOOKOO not connected');
  poll();
}

async function toggleTouchGuard(enabled) {
  const r = await fetch('/api/bookoo/settings', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ touch_guard: !!enabled })
  });
  const d = await r.json();
  toast(d.ok ? (enabled ? 'Touch Guard enabled on scale' : 'Touch Guard disabled on scale') : 'BOOKOO not connected');
  poll();
}

async function shutdownScale() {
  if (!confirm('Power off the BOOKOO scale now? (Requires firmware v1.4.2+)')) return;
  const r = await fetch('/api/bookoo/shutdown', { method: 'POST' });
  const d = await r.json();
  toast(d.ok ? 'Sent power-off command to BOOKOO' : 'BOOKOO not connected');
  poll();
}

async function toggleAutoCompatibleMode(enabled) {
  const r = await fetch('/api/config', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ auto_compatible_mode: !!enabled })
  });
  const d = await r.json();
  toast(d.auto_compatible_mode ? 'BBW Auto-Guard enabled' : 'BBW Auto-Guard disabled');
  poll();
}

async function toggleTapGestures(enabled) {
  const r = await fetch('/api/config', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ tap_gestures_enabled: !!enabled })
  });
  const d = await r.json();
  toast(d.tap_gestures_enabled ? 'Platter triple-tap gesture enabled' : 'Platter triple-tap gesture disabled');
  poll();
}

async function toggleAutoTareOnCup(enabled) {
  const r = await fetch('/api/config', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ auto_tare_on_cup: !!enabled })
  });
  const d = await r.json();
  toast(d.auto_tare_on_cup ? 'Auto-tare on glass settled enabled' : 'Auto-tare on glass settled disabled');
  poll();
}

async function switchBookooMode(modeVal) {
  const r = await fetch('/api/bookoo/mode/switch', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ mode: Number(modeVal) })
  });
  const d = await r.json();
  toast(d.ok ? 'Switched BOOKOO scale mode' : (d.error || 'Failed to switch mode'));
  poll();
}

async function toggleBookooModeVis(modeIdx, enabled) {
  const r = await fetch('/api/bookoo/mode/visibility', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ mode: Number(modeIdx), enabled: !!enabled })
  });
  const d = await r.json();
  toast(r.ok && d.ok ? 'Updated BOOKOO mode visibility' : (d.error || 'Could not update mode visibility'));
  poll();
}

async function setUltraSetting(payload) {
  const r = await fetch('/api/bookoo/ultra', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify(payload)
  });
  const d = await r.json();
  toast(r.ok && d.ok ? 'Updated BOOKOO Ultra setting' : (d.error || 'Failed to update Ultra setting'));
  poll();
}

async function toggleRelease() {
  const url = releaseActive ? '/api/bookoo/resume' : '/api/bookoo/release';
  const opts = releaseActive
    ? { method: 'POST' }
    : { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ duration_s: 300 }) };
  const r = await fetch(url, opts);
  const d = await r.json();
  toast(d.released_remaining_s > 0
    ? 'Released BOOKOO for 5 min — connect with official app'
    : 'Resumed BOOKOO auto-reconnect');
  poll();
}

async function scanScales() {
  const btn = document.getElementById('scanBtn');
  const picker = document.getElementById('scanPicker');
  const sel = document.getElementById('scanSelect');
  const msg = document.getElementById('scanMsg');
  btn.disabled = true; btn.textContent = 'Scanning...';
  picker.style.display = 'none';
  msg.textContent = 'Scanning 5s — make sure your scale is ON...';
  try {
    const r = await fetch('/api/bookoo/scan', { method: 'POST' });
    const d = await r.json();
    scannedScales = d.scales || [];
    sel.innerHTML = '';
    if (!scannedScales.length) {
      msg.textContent = 'No supported scales found nearby.';
    } else {
      const types = new Set(scannedScales.map(s => s.type).filter(Boolean));
      const showType = types.size > 1 || (types.size === 1 && !types.has(_scaleType));
      scannedScales.forEach(s => {
        const opt = document.createElement('option');
        opt.value = s.address;
        const typeTag = showType && (s.display_name || s.type) ? ` [${s.display_name || s.type}]` : '';
        opt.textContent = `${s.name}${typeTag} · ${s.address} (${s.rssi} dBm)`;
        sel.appendChild(opt);
      });
      picker.style.display = 'block';
      msg.textContent = `Found ${scannedScales.length} scale${scannedScales.length === 1 ? '' : 's'} — choose one and click Pair Scale.`;
    }
  } catch (e) {
    msg.textContent = 'Scan failed.';
  } finally {
    btn.disabled = false; btn.textContent = `Scan ${_scaleBrand}`;
  }
}

async function bindSelectedScale() {
  const sel = document.getElementById('scanSelect');
  const addr = sel.value;
  if (!addr) { toast('Select a scale first'); return; }
  const match = scannedScales.find(s => s.address === addr);
  await bindScale(addr, match ? match.name : `${_scaleBrand} Scale`, match ? match.type : null);
}

async function bindScale(address, name, scaleType) {
  const payload = { address, name };
  if (scaleType) payload.scale_type = scaleType;
  await fetch('/api/bookoo/bind', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify(payload)
  });
  document.getElementById('scanPicker').style.display = 'none';
  document.getElementById('scanMsg').textContent = '';
  if (scaleType && scaleType !== _scaleType) {
    toast(`Switching to ${scaleType} backend — reconnecting...`);
    setTimeout(() => window.location.reload(), 2500);
    return;
  }
  toast(`Paired ${name} (${address})`);
  poll();
}

async function forgetScale() {
  await fetch('/api/bookoo/forget', { method: 'POST' });
  document.getElementById('scanPicker').style.display = 'none';
  document.getElementById('scanMsg').textContent = '';
  toast('Forgot BOOKOO scale — click Scan BOOKOO to pair a scale');
  poll();
}

async function saveName() {
  const name = advInput.value.trim();
  const r = await fetch('/api/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ advertise_name: name })
  });
  const d = await r.json();
  nameDirty = false;
  advInput.value = d.advertise_name;
  toast(`Saved name: ${d.advertise_name}`);
  poll();
}

async function togglePairing() {
  const url = pairingActive ? '/api/pairing/stop' : '/api/pairing/start';
  const r = await fetch(url, { method: 'POST' });
  const d = await r.json();
  toast(d.pairing_remaining_s > 0 ? 'Pairing / Test Mode active (3 min)' : 'Pairing / Test Mode stopped');
  poll();
}

async function toggleKeepalive(enabled) {
  await fetch('/api/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ keepalive_when_off: enabled })
  });
  toast(enabled ? '0.00g keepalive enabled (always advertise)' : 'Smart Standby enabled (advertise only with BOOKOO)');
  poll();
}

async function toggleAutoShutdown(enabled) {
  await fetch('/api/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ auto_shutdown_on_standby: enabled })
  });
  toast(enabled ? 'Auto power-off on Mini standby ON' : 'Auto power-off on Mini standby OFF');
  poll();
}

async function toggleReadyChime(enabled) {
  await fetch('/api/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ ready_chime_enabled: enabled })
  });
  toast(enabled ? 'BOOKOO ready chime ON (1=BBW, 2=BBT)' : 'BOOKOO ready chime OFF');
  poll();
}

async function toggleFirstDrop(enabled) {
  await fetch('/api/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ timer_start_on_first_drop: enabled })
  });
  toast(enabled ? 'Scale timer will start on 1st drop' : 'Scale timer synced with machine valve');
  poll();
}

async function setFirstDropThreshold() {
  const val = parseFloat(firstDropInput.value);
  if (isNaN(val) || val < 0.1 || val > 2.0) {
    toast('Enter a 1st-drop threshold between 0.1 and 2.0 g');
    return;
  }
  const rounded = Math.round(val * 10) / 10;
  await fetch('/api/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ first_drop_threshold_g: rounded })
  });
  firstDropDirty = false;
  firstDropInput.value = rounded.toFixed(1);
  toast(`1st-drop threshold set to ${rounded.toFixed(1)} g`);
  poll();
}

function setOtaBanner(msg, cls = '') {
  const b = document.getElementById('otaBanner');
  b.textContent = msg;
  b.className = 'ota-banner show' + (cls ? ' ' + cls : '');
}

function watchRestart(targetVer) {
  setOtaBanner(`Installing v${targetVer}... waiting for bridge to restart...`);
  let sawDown = false;
  const started = Date.now();
  const iv = setInterval(async () => {
    if (Date.now() - started > 90000) {
      clearInterval(iv);
      setOtaBanner('Restart timed out — refresh the page to check status.', 'err');
      return;
    }
    try {
      const r = await fetch('/api/status', { cache: 'no-store' });
      if (r.status === 401) {
        clearInterval(iv);
        setOtaBanner('Bridge is back online — please unlock the portal.', 'ok');
        setTimeout(() => { handleAuthExpired(); }, 600);
        return;
      }
      const d = await r.json();
      if (sawDown || d.uptime_s < 8 || d.version === targetVer) {
        clearInterval(iv);
        setOtaBanner(`Updated to v${d.version} — bridge is back online!`, 'ok');
        poll();
      }
    } catch (e) {
      sawDown = true;
    }
  }, 1500);
}

async function setOtaChannel(channel) {
  const r = await fetch('/api/ota/channel', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ channel })
  });
  const d = await r.json();
  toast(d.channel === 'beta' ? 'Switched to Beta (Experimental) channel' : 'Switched to Stable release channel');
  await checkGithub();
}

async function checkGithub() {
  ghBusy = 'check';
  document.getElementById('ghCheckBtn').disabled = true;
  document.getElementById('ghPullBtn').disabled = true;
  setOtaBanner('Checking GitHub Releases for latest .deb package...');
  try {
    const r = await fetch('/api/ota/github/check', { method: 'POST' });
    const d = await r.json();
    if (!r.ok) {
      setOtaBanner(d.error || 'GitHub Release check failed', 'err');
    } else {
      const a = d.release || d.artifact || {};
      const verLabel = a.version ? `v${a.version}` : 'unknown version';
      const curLabel = a.current_version ? `v${a.current_version}` : (bridgeVersion ? `v${bridgeVersion}` : '');
      const chLabel = a.channel === 'beta' ? 'beta' : 'stable';
      const kb = ((a.size_bytes || 0) / 1024).toFixed(1);
      if (a.update_available) {
        setOtaBanner(`Update available (${chLabel}): ${verLabel} (installed ${curLabel}, ${kb} KB) — Pull & Install enabled.`, 'ok');
      } else {
        setOtaBanner(`Up to date: latest ${chLabel} release is ${verLabel} (installed ${curLabel}).`, 'ok');
      }
    }
  } catch (e) {
    setOtaBanner('GitHub Release check error', 'err');
  } finally {
    ghBusy = '';
    poll();
  }
}

async function pullGithub() {
  ghBusy = 'pull';
  document.getElementById('ghPullBtn').disabled = true;
  document.getElementById('ghCheckBtn').disabled = true;
  setOtaBanner('Downloading latest .deb from GitHub Releases...');
  try {
    const r = await fetch('/api/ota/github/install', { method: 'POST' });
    const d = await r.json();
    if (!r.ok) {
      setOtaBanner(d.error || 'GitHub OTA failed', 'err');
    } else {
      watchRestart(d.version || 'latest');
    }
  } catch (e) {
    setOtaBanner('GitHub OTA error: ' + e.message, 'err');
  } finally {
    ghBusy = '';
    poll();
  }
}

async function toggleBleDebug(enabled) {
  await fetch('/api/config', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ ble_debug: enabled })
  });
  toast(enabled ? 'Verbose BLE packet logging ON' : 'Verbose BLE packet logging OFF');
  poll();
}

let authEnabledState = false;
function syncAuthUi(enabled) {
  authEnabledState = !!enabled;
  const badge = document.getElementById('authBadge');
  const curRow = document.getElementById('authCurrentRow');
  const saveBtn = document.getElementById('authSaveBtn');
  const rmBtn = document.getElementById('authRemoveBtn');
  const outBtn = document.getElementById('authLogoutBtn');
  if (badge) {
    badge.textContent = authEnabledState ? 'Password Locked' : 'Open LAN';
    badge.className = 'badge ' + (authEnabledState ? 'ok' : '');
  }
  if (curRow) curRow.style.display = authEnabledState ? 'flex' : 'none';
  if (saveBtn) saveBtn.textContent = authEnabledState ? 'Update Password' : 'Enable Lock';
  if (rmBtn) rmBtn.style.display = authEnabledState ? '' : 'none';
  if (outBtn) outBtn.style.display = authEnabledState ? '' : 'none';
}

async function savePortalPassword() {
  const cur = (document.getElementById('authCurrentPw').value || '');
  const nw = (document.getElementById('authNewPw').value || '');
  const cf = (document.getElementById('authConfirmPw').value || '');
  if (authEnabledState && !cur) { toast('Enter your current password first'); return; }
  if (nw.length < 4) { toast('Password must be at least 4 characters'); return; }
  if (nw !== cf) { toast('New passwords do not match'); return; }
  const btn = document.getElementById('authSaveBtn');
  if (btn) btn.disabled = true;
  try {
    const cr = await fetch('/api/auth/challenge', { cache: 'no-store' });
    const ch = await cr.json().catch(() => ({}));
    if (!cr.ok) { toast(ch.error || 'Could not start challenge'); return; }
    const iters = Number(ch.iterations) || 100000;
    const clientNonce = BK_AUTH.randomHex(16);
    const newSalt = BK_AUTH.randomHex(16);
    const newDigest = await BK_AUTH.pbkdf2Hex(nw, newSalt, iters);
    const payload = {
      client_nonce: clientNonce,
      new_salt: newSalt,
      new_digest: newDigest,
      new_iterations: iters
    };
    let sessChallenge = 'setup';
    if (ch.enabled) {
      if (!cur) { toast('Enter your current password first'); return; }
      const curKey = await BK_AUTH.pbkdf2Hex(cur, ch.salt, iters);
      payload.challenge = ch.challenge;
      payload.current_proof = BK_AUTH.hmacHex(
        curKey,
        `password_change
${ch.challenge}
${clientNonce}
${newSalt}
${newDigest}`
      );
      sessChallenge = ch.challenge;
    }
    const r = await fetch('/api/auth/password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      toast(d.error || 'Could not update password');
      return;
    }
    if (d.sid && !_isHaProxy) {
      const sessKey = BK_AUTH.hmacHex(newDigest, `session
${d.sid}
${sessChallenge}
${clientNonce}`);
      BK_AUTH.saveSession(d.sid, sessKey, d.server_time);
    }
    document.getElementById('authCurrentPw').value = '';
    document.getElementById('authNewPw').value = '';
    document.getElementById('authConfirmPw').value = '';
    const wasEnabled = authEnabledState;
    syncAuthUi(true);
    toast(wasEnabled ? 'Portal password updated' : 'Portal access lock enabled');
  } catch (e) {
    toast('Failed to update password');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function removePortalPassword() {
  const cur = (document.getElementById('authCurrentPw').value || '');
  if (!cur) { toast('Enter your current password to remove the lock'); return; }
  if (!confirm('Remove the portal password lock?')) return;
  const btn = document.getElementById('authRemoveBtn');
  if (btn) btn.disabled = true;
  try {
    const cr = await fetch('/api/auth/challenge', { cache: 'no-store' });
    const ch = await cr.json().catch(() => ({}));
    if (!cr.ok || !ch.enabled || !ch.salt || !ch.challenge) {
      toast(ch.error || 'Could not start challenge');
      return;
    }
    const iters = Number(ch.iterations) || 100000;
    const clientNonce = BK_AUTH.randomHex(16);
    const curKey = await BK_AUTH.pbkdf2Hex(cur, ch.salt, iters);
    const proof = BK_AUTH.hmacHex(curKey, `password_remove
${ch.challenge}
${clientNonce}`);
    const r = await fetch('/api/auth/password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ remove: true, challenge: ch.challenge, client_nonce: clientNonce, current_proof: proof })
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      toast(d.error || 'Could not remove password');
      return;
    }
    BK_AUTH.clearSession();
    document.getElementById('authCurrentPw').value = '';
    document.getElementById('authNewPw').value = '';
    document.getElementById('authConfirmPw').value = '';
    syncAuthUi(false);
    toast('Portal access lock removed');
  } catch (e) {
    toast('Failed to remove password');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function logoutPortal() {
  BK_AUTH.clearSession();
  try {
    await _rawFetch('/api/auth/logout', { method: 'POST' });
  } catch (e) {}
  window.location.reload();
}

async function openRawLogs() {
  try {
    const r = await fetch('/api/logs.txt', { cache: 'no-store' });
    if (!r.ok) { toast('Could not load raw logs'); return; }
    const txt = await r.text();
    const blob = new Blob([txt], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    window.open(url, '_blank');
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (e) {
    toast('Could not open raw logs');
  }
}

async function checkScaleFirmware() {
  const btn = document.getElementById('scaleFwCheckBtn');
  if (btn) btn.disabled = true;
  try {
    const r = await fetch('/api/bookoo/firmware/check', { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      toast(d.error || 'Scale firmware check failed');
    } else if (d.update_available) {
      toast(`Scale firmware v${d.latest_version} available!`);
    } else if (d.latest_version) {
      toast(`Scale firmware is up to date (v${d.latest_version})`);
    } else {
      toast('Connect scale once to detect model & firmware');
    }
  } catch (e) {
    toast('Scale firmware check error');
  } finally {
    if (btn) btn.disabled = false;
    poll();
  }
}

async function copyLogs() {
  const txt = document.getElementById('logBox').textContent || '';
  if (!txt) { toast('Log is empty'); return; }
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(txt);
      toast('Copied log to clipboard');
      return;
    }
  } catch (e) {}
  try {
    const ta = document.createElement('textarea');
    ta.value = txt;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-9999px';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    ta.setSelectionRange(0, txt.length);
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    if (ok) { toast('Copied log to clipboard'); return; }
  } catch (e) {}
  openRawLogs();
}

async function downloadLogs() {
  try {
    const r = await fetch('/api/logs.txt', { cache: 'no-store' });
    if (!r.ok) { toast('Log download failed'); return; }
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `bookoo-lm-pi-logs-${new Date().toISOString().replace(/[:.]/g, '-')}.log`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    toast('Downloaded bridge log');
  } catch (e) {
    toast('Download error');
  }
}

async function downloadDiagnostics() {
  const note = (document.getElementById('diagNote').value || '').trim();
  const qs = note ? `?note=${encodeURIComponent(note)}` : '';
  try {
    const r = await fetch('/api/diagnostics' + qs, { cache: 'no-store' });
    if (!r.ok) { toast('Diagnostics download failed'); return; }
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `bookoo-lm-pi-diagnostics-${new Date().toISOString().replace(/[:.]/g, '-')}.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    toast('Downloaded diagnostics JSON');
  } catch (e) {
    toast('Download error');
  }
}

async function clearLogs() {
  await fetch('/api/logs/clear', { method: 'POST' });
  lastLogText = '';
  document.getElementById('logBox').textContent = '';
}

async function startLiveStream() {
  if (_isHaProxy || !window.ReadableStream || !window.TextDecoder) return;
  let backoffMs = 1000;
  while (true) {
    try {
      const r = await fetch('/api/events?live=1', {
        cache: 'no-store',
        headers: { 'Accept': 'text/event-stream' }
      });
      if (r.status === 401) { await handleAuthExpired(); return; }
      if (!r.ok || !r.body) throw new Error('HTTP ' + r.status);
      _sseConnected = true;
      backoffMs = 1000;
      const reader = r.body.getReader();
      const decoder = new TextDecoder();
      let buf = '';
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf('\n\n')) !== -1) {
          const block = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          for (const line of block.split('\n')) {
            if (line.startsWith('data:')) {
              try { applyStatus(JSON.parse(line.slice(5).trim())); } catch (_) {}
            }
          }
        }
      }
    } catch (_) {}
    _sseConnected = false;
    await new Promise(res => setTimeout(res, backoffMs));
    backoffMs = Math.min(5000, backoffMs * 1.5);
  }
}

function schedulePollLoop() {
  const isSysTab = document.getElementById('tab-system')?.classList.contains('active');
  const delayMs = _sseConnected
    ? (isSysTab ? 2500 : 8000)
    : ((_bookooConnected || _activeBrewLive) ? 150 : 1000);
  setTimeout(async () => {
    if (!_sseConnected || document.getElementById('tab-system')?.classList.contains('active')) {
      await poll();
    }
    schedulePollLoop();
  }, delayMs);
}

poll().then(() => {
  startLiveStream();
  schedulePollLoop();
});
setInterval(renderUptime, 1000);
