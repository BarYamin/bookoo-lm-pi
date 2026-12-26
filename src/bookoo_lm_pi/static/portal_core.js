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
