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
