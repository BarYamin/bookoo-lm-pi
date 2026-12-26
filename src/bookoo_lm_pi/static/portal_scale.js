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
