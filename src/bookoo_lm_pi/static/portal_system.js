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
