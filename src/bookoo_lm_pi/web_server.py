"""Zero-dependency asyncio HTTP Web Portal for monitoring and configuring BOOKOO LM Pi."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from . import __version__
from .ota_updater import OtaError
from .portal_auth import AuthError, PortalAuthManager
from .shot_tracker import render_shot_svg, render_shots_csv

log = logging.getLogger(__name__)

MAX_HEADER_BYTES = 16_384
MAX_REQUEST_BYTES = 65_536
HTTP_READ_TIMEOUT_SEC = 5.0
HTML_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "frame-ancestors 'self'"
)

_JS_AUTH_CRYPTO = r"""
const BK_AUTH = (() => {
  const STORAGE_KEY = 'bookoo_hmac_v1';
  const K = new Uint32Array([
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
  ]);
  const IV = new Uint32Array([
    0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19
  ]);
  const W = new Int32Array(64);
  const enc = new TextEncoder();

  function utf8(s) { return enc.encode(s || ''); }
  function bytesToHex(b) {
    let s = '';
    for (let i = 0; i < b.length; i++) s += b[i].toString(16).padStart(2, '0');
    return s;
  }
  function hexToBytes(h) {
    const out = new Uint8Array(h.length >>> 1);
    for (let i = 0; i < out.length; i++) out[i] = parseInt(h.slice(i * 2, i * 2 + 2), 16);
    return out;
  }
  function randomHex(nBytes) {
    const b = new Uint8Array(nBytes);
    crypto.getRandomValues(b);
    return bytesToHex(b);
  }
  function compressWords(st, w) {
    for (let i = 16; i < 64; i++) {
      const x = w[i - 15], y = w[i - 2];
      const s0 = ((x >>> 7) | (x << 25)) ^ ((x >>> 18) | (x << 14)) ^ (x >>> 3);
      const s1 = ((y >>> 17) | (y << 15)) ^ ((y >>> 19) | (y << 13)) ^ (y >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) | 0;
    }
    let a = st[0], b = st[1], c = st[2], d = st[3], e = st[4], f = st[5], g = st[6], h = st[7];
    for (let i = 0; i < 64; i++) {
      const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
      const ch = (e & f) ^ (~e & g);
      const t1 = (h + S1 + ch + K[i] + w[i]) | 0;
      const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const t2 = (S0 + maj) | 0;
      h = g; g = f; f = e; e = (d + t1) | 0;
      d = c; c = b; b = a; a = (t1 + t2) | 0;
    }
    st[0] = (st[0] + a) | 0; st[1] = (st[1] + b) | 0; st[2] = (st[2] + c) | 0; st[3] = (st[3] + d) | 0;
    st[4] = (st[4] + e) | 0; st[5] = (st[5] + f) | 0; st[6] = (st[6] + g) | 0; st[7] = (st[7] + h) | 0;
  }
  function sha256Words(bytes) {
    const len = bytes.length;
    const total = ((len + 9 + 63) & ~63);
    const buf = new Uint8Array(total);
    buf.set(bytes);
    buf[len] = 0x80;
    const bitLen = len * 8;
    const hi = Math.floor(bitLen / 0x100000000);
    const lo = bitLen >>> 0;
    buf[total - 8] = (hi >>> 24) & 0xff; buf[total - 7] = (hi >>> 16) & 0xff;
    buf[total - 6] = (hi >>> 8) & 0xff; buf[total - 5] = hi & 0xff;
    buf[total - 4] = (lo >>> 24) & 0xff; buf[total - 3] = (lo >>> 16) & 0xff;
    buf[total - 2] = (lo >>> 8) & 0xff; buf[total - 1] = lo & 0xff;
    const st = new Uint32Array(IV);
    for (let off = 0; off < total; off += 64) {
      for (let i = 0; i < 16; i++) {
        const j = off + i * 4;
        W[i] = (buf[j] << 24) | (buf[j + 1] << 16) | (buf[j + 2] << 8) | buf[j + 3];
      }
      compressWords(st, W);
    }
    return st;
  }
  function wordsToBytes(st) {
    const out = new Uint8Array(32);
    for (let i = 0; i < 8; i++) {
      const v = st[i] >>> 0;
      out[i * 4] = (v >>> 24) & 0xff; out[i * 4 + 1] = (v >>> 16) & 0xff;
      out[i * 4 + 2] = (v >>> 8) & 0xff; out[i * 4 + 3] = v & 0xff;
    }
    return out;
  }
  function sha256Hex(bytes) { return bytesToHex(wordsToBytes(sha256Words(bytes))); }
  function hmacSha256Bytes(keyBytes, msgBytes) {
    let k = keyBytes;
    if (k.length > 64) k = wordsToBytes(sha256Words(k));
    const ipad = new Uint8Array(64 + msgBytes.length);
    const opad = new Uint8Array(64 + 32);
    for (let i = 0; i < 64; i++) {
      const b = i < k.length ? k[i] : 0;
      ipad[i] = b ^ 0x36;
      opad[i] = b ^ 0x5c;
    }
    ipad.set(msgBytes, 64);
    opad.set(wordsToBytes(sha256Words(ipad)), 64);
    return wordsToBytes(sha256Words(opad));
  }
  function hmacHex(keyHex, text) {
    return bytesToHex(hmacSha256Bytes(hexToBytes(keyHex), utf8(text)));
  }
  async function pbkdf2Hex(password, saltHex, iterations) {
    const saltBytes = hexToBytes(saltHex);
    const pwBytes = utf8(password);
    if (window.isSecureContext && window.crypto && window.crypto.subtle) {
      try {
        const key = await crypto.subtle.importKey('raw', pwBytes, 'PBKDF2', false, ['deriveBits']);
        const bits = await crypto.subtle.deriveBits(
          { name: 'PBKDF2', hash: 'SHA-256', salt: saltBytes, iterations: iterations },
          key, 256
        );
        return bytesToHex(new Uint8Array(bits));
      } catch (_) {}
    }
    // Fast pure-JS PBKDF2-HMAC-SHA256 fallback for plain HTTP LAN contexts
    let k = pwBytes;
    if (k.length > 64) k = wordsToBytes(sha256Words(k));
    const ipadSt = new Uint32Array(IV);
    const opadSt = new Uint32Array(IV);
    for (let i = 0; i < 16; i++) {
      const j = i * 4;
      const b0 = j < k.length ? k[j] : 0, b1 = j + 1 < k.length ? k[j + 1] : 0;
      const b2 = j + 2 < k.length ? k[j + 2] : 0, b3 = j + 3 < k.length ? k[j + 3] : 0;
      W[i] = ((b0 ^ 0x36) << 24) | ((b1 ^ 0x36) << 16) | ((b2 ^ 0x36) << 8) | (b3 ^ 0x36);
    }
    compressWords(ipadSt, W);
    for (let i = 0; i < 16; i++) {
      const j = i * 4;
      const b0 = j < k.length ? k[j] : 0, b1 = j + 1 < k.length ? k[j + 1] : 0;
      const b2 = j + 2 < k.length ? k[j + 2] : 0, b3 = j + 3 < k.length ? k[j + 3] : 0;
      W[i] = ((b0 ^ 0x5c) << 24) | ((b1 ^ 0x5c) << 16) | ((b2 ^ 0x5c) << 8) | (b3 ^ 0x5c);
    }
    compressWords(opadSt, W);

    const firstMsg = new Uint8Array(saltBytes.length + 4);
    firstMsg.set(saltBytes);
    firstMsg[saltBytes.length + 3] = 1;
    const u1Bytes = hmacSha256Bytes(pwBytes, firstMsg);
    const u = new Uint32Array(8);
    const out = new Uint32Array(8);
    for (let i = 0; i < 8; i++) {
      const v = (u1Bytes[i * 4] << 24) | (u1Bytes[i * 4 + 1] << 16) | (u1Bytes[i * 4 + 2] << 8) | u1Bytes[i * 4 + 3];
      u[i] = v; out[i] = v;
    }
    const st = new Uint32Array(8);
    for (let it = 1; it < iterations; it++) {
      st.set(ipadSt);
      for (let i = 0; i < 8; i++) W[i] = u[i];
      W[8] = 0x80000000 | 0; W[9] = 0; W[10] = 0; W[11] = 0; W[12] = 0; W[13] = 0; W[14] = 0; W[15] = 768;
      compressWords(st, W);
      for (let i = 0; i < 8; i++) W[i] = st[i];
      W[8] = 0x80000000 | 0; W[9] = 0; W[10] = 0; W[11] = 0; W[12] = 0; W[13] = 0; W[14] = 0; W[15] = 768;
      st.set(opadSt);
      compressWords(st, W);
      for (let i = 0; i < 8; i++) { u[i] = st[i]; out[i] ^= st[i]; }
    }
    return bytesToHex(wordsToBytes(out));
  }
  function loadSession() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return null;
      const obj = JSON.parse(raw);
      if (!obj || !obj.sid || !obj.key) return null;
      return obj;
    } catch (_) { return null; }
  }
  function saveSession(sid, keyHex, serverTime) {
    const offset = (typeof serverTime === 'number' && isFinite(serverTime))
      ? Math.round(serverTime - Date.now() / 1000) : 0;
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify({ sid, key: keyHex, offset })); } catch (_) {}
  }
  function clearSession() {
    try { localStorage.removeItem(STORAGE_KEY); } catch (_) {}
  }
  function buildHeader(sess, method, rawPath, bodyStr) {
    const ts = Math.floor(Date.now() / 1000) + (Number(sess.offset) || 0);
    const nonce = randomHex(16);
    const bodyHash = sha256Hex(utf8(bodyStr || ''));
    const canonical = `${method.toUpperCase()}\n${rawPath}\n${ts}\n${nonce}\n${bodyHash}`;
    const sig = hmacHex(sess.key, canonical);
    return `Bookoo-HMAC sid=${sess.sid}, ts=${ts}, nonce=${nonce}, sig=${sig}`;
  }
  return { randomHex, hmacHex, pbkdf2Hex, loadSession, saveSession, clearSession, buildHeader };
})();
"""

UNLOCK_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Unlock · BOOKOO ↔ Linea Mini Bridge</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 24px 16px; min-height: 100vh;
    display: flex; align-items: center; justify-content: center;
    background: #0d1117; color: #e6edf3;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  .card {
    width: 100%; max-width: 380px;
    background: #161b22; border: 1px solid #2b313a; border-radius: 16px;
    padding: 22px 20px;
  }
  h1 { margin: 0 0 6px; font-size: 1.15rem; font-weight: 700; }
  .sub { color: #8b949e; font-size: 0.84rem; line-height: 1.4; margin-bottom: 16px; }
  input[type="password"] {
    width: 100%; background: #0d1117; color: #e6edf3;
    border: 1px solid #30363d; border-radius: 10px; padding: 11px 12px;
    font-size: 0.95rem; margin-bottom: 10px;
  }
  button {
    width: 100%; padding: 11px 14px; border-radius: 10px; border: 1px solid #2196f3;
    background: #1976d2; color: #fff; font-size: 0.92rem; font-weight: 600; cursor: pointer;
  }
  button:disabled { opacity: 0.55; cursor: default; }
  .err { color: #ff8a80; font-size: 0.82rem; min-height: 1.2em; margin-top: 10px; }
</style>
</head>
<body>
  <div class="card">
    <h1>BOOKOO ↔ Linea Mini</h1>
    <div class="sub">This bridge portal is password-protected. Your password is verified via challenge-response and never sent in plaintext.</div>
    <form id="unlockForm">
      <input type="password" id="pwInput" autocomplete="current-password" placeholder="Portal password" required autofocus />
      <button type="submit" id="unlockBtn">Unlock Portal</button>
    </form>
    <div class="err" id="errMsg"></div>
  </div>
<script>
__JS_AUTH_CRYPTO__
document.getElementById('unlockForm').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const btn = document.getElementById('unlockBtn');
  const err = document.getElementById('errMsg');
  const pw = document.getElementById('pwInput').value;
  err.textContent = '';
  btn.disabled = true;
  btn.textContent = 'Signing in...';
  try {
    const cr = await fetch('/api/auth/challenge', { cache: 'no-store' });
    const ch = await cr.json().catch(() => ({}));
    if (!cr.ok || !ch.enabled || !ch.salt || !ch.challenge) {
      if (ch.enabled === false) { window.location.reload(); return; }
      err.textContent = ch.error || 'Could not start login challenge';
      return;
    }
    const masterKey = await BK_AUTH.pbkdf2Hex(pw, ch.salt, Number(ch.iterations) || 100000);
    const clientNonce = BK_AUTH.randomHex(16);
    const proof = BK_AUTH.hmacHex(masterKey, `login\n${ch.challenge}\n${clientNonce}`);
    const r = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ challenge: ch.challenge, client_nonce: clientNonce, proof })
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok || !d.sid) {
      err.textContent = d.error || 'Invalid password';
      document.getElementById('pwInput').select();
    } else {
      const sessKey = BK_AUTH.hmacHex(masterKey, `session\n${d.sid}\n${ch.challenge}\n${clientNonce}`);
      BK_AUTH.saveSession(d.sid, sessKey, d.server_time);
      window.location.reload();
    }
  } catch (e) {
    err.textContent = 'Connection error';
  } finally {
    btn.disabled = false;
    btn.textContent = 'Unlock Portal';
  }
});
</script>
</body>
</html>
""".replace("__JS_AUTH_CRYPTO__", _JS_AUTH_CRYPTO)


class LogRingBuffer(logging.Handler):
    """Captures recent log lines in memory for the Web Portal live log panel."""

    def __init__(self, capacity: int = 400) -> None:
        super().__init__()
        self._lines: deque[str] = deque(maxlen=capacity)
        self.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._lines.append(self.format(record))
        except Exception:
            pass

    def snapshot(self) -> list[str]:
        return list(self._lines)

    def clear(self) -> None:
        self._lines.clear()


@dataclass
class PortalCallbacks:
    get_status: Callable[[], dict[str, Any]]
    scan_bookoo: Callable[[], Awaitable[list[dict[str, Any]]]]
    bind_bookoo: Callable[[str, str], Awaitable[None]]
    forget_bookoo: Callable[[], Awaitable[None]]
    tare_bookoo: Callable[[], Awaitable[bool]]
    set_advertise_name: Callable[[str], Awaitable[str]]
    set_keepalive_when_off: Callable[[bool], Awaitable[bool]]
    start_pairing: Callable[[], Awaitable[int]]
    stop_pairing: Callable[[], Awaitable[None]]
    clear_logs: Callable[[], None]
    set_ble_debug: Optional[Callable[[bool], Awaitable[bool]]] = None
    set_auto_shutdown_on_standby: Optional[Callable[[bool], Awaitable[bool]]] = None
    set_ready_chime_enabled: Optional[Callable[[bool], Awaitable[bool]]] = None
    set_timer_start_on_first_drop: Optional[Callable[[bool], Awaitable[bool]]] = None
    set_first_drop_threshold_g: Optional[Callable[[float], Awaitable[float]]] = None
    set_brew_by_time_enabled: Optional[Callable[[bool], Awaitable[bool]]] = None
    set_brew_by_time_sec: Optional[Callable[[float], Awaitable[float]]] = None
    set_brew_by_time_from_first_drop: Optional[Callable[[bool], Awaitable[bool]]] = None
    tare_start_bookoo: Optional[Callable[[], Awaitable[bool]]] = None
    set_bookoo_beep: Optional[Callable[[int], Awaitable[bool]]] = None
    set_bookoo_auto_off: Optional[Callable[[int], Awaitable[bool]]] = None
    set_bookoo_smoothing: Optional[Callable[[bool], Awaitable[bool]]] = None
    shutdown_bookoo: Optional[Callable[[], Awaitable[bool]]] = None
    refresh_bookoo_mode: Optional[Callable[[], Awaitable[bool]]] = None
    switch_bookoo_mode: Optional[Callable[[int, Optional[int]], Awaitable[bool]]] = None
    set_bookoo_mode_visibility: Optional[Callable[[int, int], Awaitable[bool]]] = None
    set_bookoo_mode_enabled: Optional[Callable[[int, bool], Awaitable[bool]]] = None
    set_auto_compatible_mode: Optional[Callable[[bool], Awaitable[bool]]] = None
    set_tap_gestures_enabled: Optional[Callable[[bool], Awaitable[bool]]] = None
    set_auto_tare_on_cup: Optional[Callable[[bool], Awaitable[bool]]] = None
    set_bookoo_ultra_weight_limit: Optional[Callable[[int], Awaitable[bool]]] = None
    set_bookoo_ultra_body_color: Optional[Callable[[int], Awaitable[bool]]] = None
    set_bookoo_ultra_auto_stop: Optional[Callable[[int, int], Awaitable[bool]]] = None
    release_bookoo: Optional[Callable[[float], Awaitable[int]]] = None
    resume_bookoo: Optional[Callable[[], Awaitable[None]]] = None
    check_scale_firmware: Optional[Callable[[], Awaitable[dict[str, Any]]]] = None
    ota_set_channel: Optional[Callable[[str], Awaitable[str]]] = None
    ota_github_check: Optional[Callable[[], Awaitable[dict[str, Any]]]] = None
    ota_github_install: Optional[Callable[[], Awaitable[dict[str, Any]]]] = None
    get_shots: Optional[Callable[[], list[dict[str, Any]]]] = None
    clear_shots: Optional[Callable[[], None]] = None
    get_diagnostics: Optional[Callable[[str], Awaitable[dict[str, Any]]]] = None


PORTAL_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>BOOKOO ↔ Linea Mini Bridge</title>
<style>
  :root {
    --bg: #0f1216; --card: #1a1e24; --border: #2b313a; --text: #f0f4f8;
    --muted: #90a4ae; --cyan: #4fc3f7; --amber: #ffd54f; --green: #66bb6a;
    --blue: #29b6f6; --red: #ef5350; --btn: #28303b; --btn-hover: #343f4d;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 20px 14px 40px;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  .wrap { max-width: 560px; margin: 0 auto; }
  header { display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 14px; }
  h1 { font-size: 1.25rem; margin: 0; }
  .ver { font-size: 0.78rem; color: var(--muted); font-family: ui-monospace, SFMono-Regular, monospace; }
  .card {
    background: var(--card); border: 1px solid var(--border);
    border-radius: 14px; padding: 14px 16px; margin-bottom: 12px;
  }
  .card h2 { font-size: 0.92rem; margin: 0 0 10px; color: #cfd8dc; letter-spacing: 0.02em; }
  .weight {
    text-align: center; font-size: 3.2rem; font-weight: 700;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    color: var(--cyan); line-height: 1.1; margin: 4px 0 10px;
  }
  .weight.stale { color: #546e7a; }
  .metrics {
    display: flex; justify-content: space-around; text-align: center;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 1.05rem; margin-bottom: 4px;
  }
  .m-lbl { display: block; font-size: 0.7rem; color: var(--muted); font-family: sans-serif; margin-bottom: 2px; }
  .timer { color: var(--amber); }
  .flow { color: var(--green); }
  .row { display: flex; align-items: center; gap: 10px; padding: 8px 0; }
  .row + .row { border-top: 1px solid #242a32; }
  .dot { width: 11px; height: 11px; border-radius: 50%; background: #546e7a; flex: 0 0 auto; }
  .dot.ok { background: var(--green); box-shadow: 0 0 8px rgba(102,187,106,0.55); }
  .dot.wait { background: var(--blue); }
  .info { flex: 1; min-width: 0; }
  .info strong { display: block; font-size: 0.92rem; }
  .sub { font-size: 0.78rem; color: var(--muted); overflow-wrap: anywhere; }
  .actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 10px; }
  button {
    background: var(--btn); color: var(--text); border: 1px solid #3a4452;
    border-radius: 9px; padding: 9px 13px; font-size: 0.84rem; font-weight: 600;
    cursor: pointer; flex: 1; min-width: 110px;
  }
  button:hover { background: var(--btn-hover); }
  button:disabled { opacity: 0.5; cursor: default; }
  button.primary { background: #1976d2; border-color: #2196f3; }
  button.primary:hover { background: #1e88e5; }
  button.danger { background: #4a2325; border-color: #7a3438; }
  input[type=text], input[type=password], input[type=number], select {
    width: 100%; background: #11151a; color: var(--text);
    border: 1px solid #333c48; border-radius: 9px; padding: 9px 11px;
    font-size: 0.9rem; font-family: ui-monospace, SFMono-Regular, monospace;
  }
  select:disabled, input:disabled { opacity: 0.5; }
  .ctl-row {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 8px 0; border-top: 1px solid #242a32; font-size: 0.85rem;
  }
  .ctl-row:first-of-type { border-top: none; padding-top: 2px; }
  .ctl-right { display: flex; align-items: center; gap: 6px; flex: 0 0 auto; }
  .ctl-right select { width: 132px; padding: 7px 9px; font-size: 0.84rem; }
  .ctl-right input[type=number] { width: 76px; padding: 7px 9px; font-size: 0.84rem; text-align: center; }
  .ctl-right button { flex: 0 0 auto; min-width: 60px; padding: 7px 11px; font-size: 0.8rem; }
  input[type=file] { width: 100%; font-size: 0.82rem; color: var(--muted); }
  .ota-banner {
    display: none; margin-top: 10px; padding: 9px 12px; border-radius: 9px;
    background: #2b2412; border: 1px solid #7a6220; color: var(--amber); font-size: 0.82rem;
  }
  .ota-banner.show { display: block; }
  .ota-banner.ok { background: #142a1b; border-color: #2e7d32; color: #a5d6a7; }
  .ota-banner.err { background: #2d1618; border-color: #8e2c32; color: #ef9a9a; }
  .inline { display: flex; gap: 8px; align-items: center; }
  .inline button { flex: 0 0 auto; min-width: 96px; }
  .toggle-row {
    display: flex; align-items: center; gap: 10px; margin-top: 12px;
    padding-top: 10px; border-top: 1px solid #242a32; cursor: pointer; font-size: 0.84rem;
  }
  .toggle-row input { width: 17px; height: 17px; accent-color: #2196f3; cursor: pointer; }
  .scan-list { margin-top: 10px; display: flex; flex-direction: column; gap: 6px; }
  .scan-item {
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
    background: #13171d; border: 1px solid #262e38; border-radius: 9px; padding: 8px 10px;
  }
  .scan-item button { flex: 0 0 auto; min-width: 72px; padding: 6px 10px; font-size: 0.78rem; }
  .log-box {
    background: #0b0e12; border: 1px solid #222831; border-radius: 9px;
    padding: 10px; height: 200px; overflow-y: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 0.75rem; color: #a5d6a7; white-space: pre-wrap; line-height: 1.4;
    user-select: text; -webkit-user-select: text;
  }
  .toast {
    position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%);
    background: #263238; color: #fff; border: 1px solid #455a64;
    padding: 8px 14px; border-radius: 999px; font-size: 0.82rem;
    opacity: 0; pointer-events: none; transition: opacity 0.2s;
  }
  .toast.show { opacity: 1; }
  .shot-hdr { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; }
  .shot-hdr h2 { margin: 0; }
  .badge {
    display: inline-block; padding: 3px 9px; border-radius: 999px;
    font-size: 0.74rem; font-weight: 700; letter-spacing: 0.02em;
    background: #24303a; color: #cfd8dc; border: 1px solid #3a4a58;
  }
  .badge.balanced { background: #142a1b; border-color: #2e7d32; color: #a5d6a7; }
  .badge.fast { background: #2b2412; border-color: #8d6e1f; color: var(--amber); }
  .badge.slow { background: #132536; border-color: #1e6ea8; color: var(--cyan); }
  .badge.channeling, .badge.choked { background: #2d1618; border-color: #8e2c32; color: #ef9a9a; }
  .badge.live { background: #102a36; border-color: #29b6f6; color: var(--cyan); animation: livePulse 1.4s ease-in-out infinite; }
  .badge.settling { background: #2b2412; border-color: #8d6e1f; color: var(--amber); }
  @keyframes livePulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.62; } }
  .dose-wrap { margin-top: 10px; display: none; }
  .dose-meta { display: flex; justify-content: space-between; font-size: 0.74rem; color: var(--muted); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; margin-bottom: 4px; }
  .dose-track { height: 7px; border-radius: 999px; background: #12171e; border: 1px solid #242c36; overflow: hidden; }
  .dose-fill { height: 100%; width: 0%; background: linear-gradient(90deg, #29b6f6, #4fc3f7); transition: width 90ms linear; border-radius: 999px; }
  .dose-fill.near { background: linear-gradient(90deg, #43a047, #66bb6a); }
  .dose-fill.over { background: linear-gradient(90deg, #fb8c00, #ffd54f); }
  .shot-grid {
    display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; margin-bottom: 10px;
  }
  .shot-stat {
    background: #13171d; border: 1px solid #242a32; border-radius: 10px; padding: 8px 10px;
  }
  .shot-stat .m-lbl { margin-bottom: 3px; }
  .shot-stat strong { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.98rem; }
  .shot-curve {
    width: 100%; height: auto; display: block; background: #0d1117;
    border: 1px solid #242a32; border-radius: 10px; margin-bottom: 6px;
    cursor: crosshair; touch-action: none; user-select: none; -webkit-user-select: none;
  }
  .chart-bar {
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
    margin-bottom: 6px; flex-wrap: wrap;
  }
  .chart-tools { display: flex; gap: 4px; align-items: center; }
  .chart-btn {
    flex: 0 0 auto; min-width: 28px; padding: 3px 8px; font-size: 0.72rem;
    border-radius: 6px; background: #161c24; border: 1px solid #2b3440; color: #cfd8dc;
  }
  .chart-btn:hover { background: #222b37; }
  .chart-btn:disabled { opacity: 0.4; }
  .chart-readout {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 0.76rem; color: #cfd8dc; min-height: 1.1em;
  }
  .shot-hist { margin-top: 8px; display: flex; flex-direction: column; gap: 5px; max-height: 170px; overflow-y: auto; }
  .shot-row {
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
    background: #13171d; border: 1px solid #242a32; border-radius: 8px; padding: 6px 10px;
    cursor: pointer; font-size: 0.78rem;
  }
  .shot-row.active { border-color: #2196f3; background: #17212b; }
  .shot-row code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: #fff; }
  .shot-row-meta { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
  .shot-row-when { color: #8b949e; font-size: 0.71rem; }
  .exp-box {
    background: #231e12; border: 1px solid #6b551c; border-radius: 10px;
    padding: 9px 11px; margin-bottom: 10px; font-size: 0.77rem; color: #ffe082; line-height: 1.4;
  }
  .exp-prog {
    height: 7px; border-radius: 999px; background: #11151a; border: 1px solid #2b313a;
    overflow: hidden; margin: 6px 0 8px;
  }
  .exp-prog > div { height: 100%; background: #4fc3f7; transition: width 0.25s; }
  .exp-prog.ready > div { background: var(--green); }
  .tabs {
    position: sticky; top: 8px; z-index: 20;
    display: grid; grid-template-columns: repeat(4, 1fr); gap: 5px;
    padding: 5px; margin-bottom: 14px;
    background: rgba(20, 24, 30, 0.94); backdrop-filter: blur(10px);
    -webkit-backdrop-filter: blur(10px);
    border: 1px solid var(--border); border-radius: 14px;
  }
  .tab-btn {
    position: relative; flex: none; min-width: 0; width: 100%;
    padding: 9px 4px; border: none; border-radius: 10px;
    background: transparent; color: var(--muted);
    font-size: 0.8rem; font-weight: 600; cursor: pointer;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    transition: background 0.15s, color 0.15s;
  }
  .tab-btn:hover { background: rgba(255, 255, 255, 0.05); color: var(--text); }
  .tab-btn.active { background: #1e88e5; color: #fff; }
  .tab-dot {
    display: none; width: 6px; height: 6px; border-radius: 50%;
    position: absolute; top: 6px; right: 6px; background: var(--amber);
  }
  .tab-dot.show { display: inline-block; }
  .tab-dot.cyan { background: var(--cyan); }
  .tab-panel { display: none; }
  .tab-panel.active { display: block; }
  .quick-link {
    display: inline-block; margin-top: 6px; font-size: 0.78rem;
    color: var(--cyan); cursor: pointer; text-decoration: none;
  }
  .quick-link:hover { text-decoration: underline; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>BOOKOO ↔ Linea Mini</h1>
    <span class="ver" id="ver">RPi Bridge</span>
  </header>

  <nav class="tabs" role="tablist" aria-label="Bridge sections">
    <button class="tab-btn active" role="tab" aria-selected="true" data-tab="live" onclick="switchTab('live')">Live</button>
    <button class="tab-btn" role="tab" aria-selected="false" data-tab="scale" onclick="switchTab('scale')">Scale<span class="tab-dot" id="scaleTabDot"></span></button>
    <button class="tab-btn" role="tab" aria-selected="false" data-tab="brew" onclick="switchTab('brew')">Brew &amp; Bridge</button>
    <button class="tab-btn" role="tab" aria-selected="false" data-tab="system" onclick="switchTab('system')">System<span class="tab-dot cyan" id="sysTabDot"></span></button>
  </nav>

  <section class="tab-panel active" id="tab-live" role="tabpanel">
    <div class="card">
      <div class="weight stale" id="weight">--.- g</div>
      <div class="metrics">
        <div><span class="m-lbl">TIMER</span><span class="timer" id="timer">00:00.0</span></div>
        <div><span class="m-lbl">FLOW</span><span class="flow" id="flow">0.00 g/s</span></div>
        <div><span class="m-lbl">BATTERY</span><span id="batt">--%</span></div>
      </div>
      <div class="dose-wrap" id="doseBarWrap">
        <div class="dose-meta"><span id="doseBarLbl">TARGET DOSE</span><span id="doseBarVal">0.0 / 36.0 g</span></div>
        <div class="dose-track"><div class="dose-fill" id="doseBarFill"></div></div>
      </div>
      <div class="actions" style="margin-top:12px">
        <button class="primary" id="tareBtn" onclick="tareScale()">Tare</button>
        <button id="tareStartBtn" onclick="tareStartScale()" disabled>Tare + Start</button>
        <button class="danger" id="shutdownBtn" onclick="shutdownScale()" disabled>Power Off</button>
      </div>
    </div>

    <div class="card">
      <h2>Connection Status</h2>
      <div class="row">
        <span class="dot" id="bkDot"></span>
        <div class="info">
          <strong id="bkTitle">BOOKOO Scale</strong>
          <div class="sub" id="bkSub">Loading...</div>
          <a class="quick-link" id="pairShortcut" style="display:none" onclick="switchTab('scale')">Pair a BOOKOO scale →</a>
        </div>
      </div>
      <div class="row">
        <span class="dot" id="lmDot"></span>
        <div class="info">
          <strong id="lmTitle">Linea Mini (LMZ-BOOKOO)</strong>
          <div class="sub" id="lmSub">Loading...</div>
        </div>
      </div>
    </div>

    <div class="card" id="shotCard">
      <div class="shot-hdr">
        <h2 id="shotCardTitle">Last Shot &amp; Dial-In</h2>
        <span class="badge" id="shotBadge">No shots yet</span>
      </div>
      <div class="sub" id="shotHint" style="margin-bottom:8px">Pull an espresso shot (&gt;= 5 g) to record extraction curve, drip-tail, and dial-in hints.</div>
      <div id="shotBody" style="display:none">
        <div class="shot-grid">
          <div class="shot-stat"><span class="m-lbl">YIELD (CUT + DRIP)</span><strong id="shotYield">--</strong></div>
          <div class="shot-stat"><span class="m-lbl">1ST DROP / EXTRACTION</span><strong id="shotTime">--</strong></div>
          <div class="shot-stat"><span class="m-lbl">AVG / PEAK FLOW</span><strong id="shotFlow">--</strong></div>
          <div class="shot-stat"><span class="m-lbl">VALVE TIME / RECORDED</span><strong id="shotValve">--</strong></div>
        </div>
        <div class="chart-bar">
          <div class="chart-readout" id="shotReadout">Hover or drag to inspect · scroll/pinch to zoom</div>
          <div class="chart-tools">
            <button class="chart-btn" id="zoomOutBtn" onclick="zoomShotChart(1.5)" title="Zoom out">−</button>
            <button class="chart-btn" id="zoomInBtn" onclick="zoomShotChart(0.65)" title="Zoom in">+</button>
            <button class="chart-btn" id="zoomResetBtn" onclick="resetShotZoom()" disabled>Reset</button>
          </div>
        </div>
        <svg class="shot-curve" id="shotCurve" viewBox="0 0 480 175"></svg>
        <div class="sub" style="display:flex;justify-content:space-between;margin-bottom:6px">
          <span><span style="color:#ffd54f">■</span> Weight (g) · <span style="color:#4fc3f7">■</span> Flow (g/s)</span>
          <span id="shotLegend"></span>
        </div>
        <div class="shot-hist" id="shotHist"></div>
        <div class="actions" style="margin-top:8px">
          <button class="primary" onclick="downloadShotsCsv()">Export CSV</button>
          <button onclick="clearShotHistory()">Clear Shot History</button>
        </div>
      </div>
    </div>
  </section>

  <section class="tab-panel" id="tab-scale" role="tabpanel">
    <div class="card">
      <h2>Scale Pairing &amp; App Release</h2>
      <div class="actions" style="margin-top:0">
        <button class="primary" id="scanBtn" onclick="scanScales()">Scan BOOKOO</button>
        <button class="danger" id="forgetBtn" onclick="forgetScale()" disabled>Forget Scale</button>
      </div>
      <div id="scanPicker" style="display:none;margin-top:10px">
        <div class="inline">
          <select id="scanSelect"></select>
          <button class="primary" id="bindSelBtn" onclick="bindSelectedScale()">Pair Scale</button>
        </div>
      </div>
      <div class="sub" id="scanMsg" style="margin-top:6px"></div>
      <div id="scaleFwSection" style="display:none;margin-top:10px;padding-top:10px;border-top:1px solid #242a32">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px">
          <div>
            <strong style="font-size:0.86rem" id="scaleFwTitle">Scale Firmware</strong>
            <div class="sub" id="scaleFwSub"></div>
          </div>
          <div style="display:flex;align-items:center;gap:6px">
            <span class="badge" id="scaleFwBadge"></span>
            <button id="scaleFwCheckBtn" onclick="checkScaleFirmware()" style="flex:0 0 auto;min-width:60px;padding:5px 10px;font-size:0.76rem">Check</button>
          </div>
        </div>
        <div class="ota-banner" id="scaleFwBanner">
          <div id="scaleFwBannerMsg"></div>
          <details id="scaleFwNotesWrap" style="display:none;margin-top:6px">
            <summary style="cursor:pointer;font-weight:600">Release notes</summary>
            <pre id="scaleFwNotes" style="margin:6px 0 0;white-space:pre-wrap;font-family:inherit;font-size:0.78rem;line-height:1.45;color:#e6edf3"></pre>
          </details>
        </div>
      </div>
      <div style="margin-top:10px;padding-top:10px;border-top:1px solid #242a32">
        <div class="sub" style="margin-bottom:6px">
          Need the official BOOKOO app (e.g. for scale firmware updates)? Release the scale so your phone can connect:
        </div>
        <div class="actions" style="margin-top:0">
          <button id="releaseBtn" onclick="toggleRelease()">Release BOOKOO (5 min)</button>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>BOOKOO Scale Controls</h2>
      <label class="toggle-row" style="margin-top:0;padding-top:2px;border-top:none">
        <input type="checkbox" id="smoothCheck" onchange="toggleSmoothing(this.checked)" disabled />
        <span>Flow rate smoothing <span class="sub">(turn OFF for lowest BBW lag)</span></span>
      </label>
      <div class="ctl-row">
        <span>Buzzer volume</span>
        <div class="ctl-right">
          <select id="beepSelect" onchange="setBeepLevel(this.value)" disabled>
            <option value="0">0 · Mute</option>
            <option value="1">1 · Quiet</option>
            <option value="2">2 · Low</option>
            <option value="3">3 · Medium</option>
            <option value="4">4 · Loud</option>
            <option value="5">5 · Max</option>
          </select>
        </div>
      </div>
      <div class="ctl-row">
        <span>Auto-standby <span class="sub">(5–30 min)</span></span>
        <div class="ctl-right">
          <input type="number" id="standbyInput" min="5" max="30" placeholder="10" disabled />
          <button id="standbyBtn" onclick="setStandbyMinutes()" disabled>Set</button>
        </div>
      </div>
      <label class="toggle-row">
        <input type="checkbox" id="autoCompatibleModeCheck" onchange="toggleAutoCompatibleMode(this.checked)" />
        <span>BBW Auto-Guard <span class="sub">(auto-switch scale to Timing mode on connect)</span></span>
      </label>
      <label class="toggle-row">
        <input type="checkbox" id="tapGesturesCheck" onchange="toggleTapGestures(this.checked)" />
        <span>Platter triple-tap gesture <span class="sub">(emits HA event + 2 beeps; paused while brewing)</span></span>
      </label>
      <label class="toggle-row">
        <input type="checkbox" id="autoTareOnCupCheck" onchange="toggleAutoTareOnCup(this.checked)" />
        <span>Auto-tare when glass settles <span class="sub">(pre-tares cups &ge; 35 g before BBW; paused during/after brew)</span></span>
      </label>
      <div id="bkModeSection" style="display:none;margin-top:8px;padding-top:8px;border-top:1px solid #242a32">
        <div class="ctl-row" style="margin-top:0">
          <span>Scale mode <strong id="bkModeBadge" style="color:var(--cyan);margin-left:4px">--</strong></span>
          <div class="ctl-right">
            <select id="bkModeSelect" onchange="switchBookooMode(this.value)">
              <option value="0">Weight</option>
              <option value="1">Timing (BBW)</option>
              <option value="2" id="bkModeOpt2">Auto</option>
            </select>
          </div>
        </div>
        <div class="sub" style="margin:6px 0 4px">Enabled modes on scale:</div>
        <div style="display:flex;gap:12px;flex-wrap:wrap;font-size:13px">
          <label style="display:flex;align-items:center;gap:5px"><input type="checkbox" id="modeVis0" onchange="toggleBookooModeVis(0, this.checked)" /> Weight</label>
          <label style="display:flex;align-items:center;gap:5px"><input type="checkbox" id="modeVis1" onchange="toggleBookooModeVis(1, this.checked)" /> Timing (BBW)</label>
          <label style="display:flex;align-items:center;gap:5px"><input type="checkbox" id="modeVis2" onchange="toggleBookooModeVis(2, this.checked)" /> <span id="modeVis2Lbl">Auto</span></label>
          <label id="modeVis3Wrap" style="display:none;align-items:center;gap:5px"><input type="checkbox" id="modeVis3" onchange="toggleBookooModeVis(3, this.checked)" /> Auto</label>
        </div>
      </div>
      <div id="bkUltraSection" style="display:none;margin-top:8px;padding-top:8px;border-top:1px solid #242a32">
        <div class="sub" style="margin-bottom:4px;color:var(--cyan)">BOOKOO Ultra Settings</div>
        <div class="ctl-row">
          <span>Weight limit</span>
          <div class="ctl-right">
            <select id="ultraWeightLimitSel" onchange="setUltraSetting({weight_limit_code: Number(this.value)})">
              <option value="1">Limit 1</option>
              <option value="2">Limit 2</option>
            </select>
          </div>
        </div>
        <div class="ctl-row">
          <span>Body color</span>
          <div class="ctl-right">
            <select id="ultraBodyColorSel" onchange="setUltraSetting({body_color_code: Number(this.value)})">
              <option value="1">Color 1</option>
              <option value="2">Color 2</option>
            </select>
          </div>
        </div>
        <div class="ctl-row">
          <span>Auto-stop (Timing)</span>
          <div class="ctl-right">
            <select id="ultraAutoStopSel" onchange="setUltraSetting({auto_stop_timing: Number(this.value)})">
              <option value="0">0 · Flow stop</option>
              <option value="1">1 · Cup/filter removed</option>
              <option value="2">2 · Server removed</option>
            </select>
          </div>
        </div>
      </div>
    </div>
  </section>

  <section class="tab-panel" id="tab-brew" role="tabpanel">
    <div class="card">
      <h2>Brew Automations</h2>
      <label class="toggle-row" style="margin-top:0;padding-top:2px;border-top:none">
        <input type="checkbox" id="autoShutdownCheck" onchange="toggleAutoShutdown(this.checked)" />
        <span>Auto power-off BOOKOO when Linea Mini enters standby</span>
      </label>
      <label class="toggle-row">
        <input type="checkbox" id="readyChimeCheck" onchange="toggleReadyChime(this.checked)" />
        <span>Chime BOOKOO when BBW/BBT ready <span class="sub">(1 beep = BBW · 2 beeps = BBT)</span></span>
      </label>
      <label class="toggle-row">
        <input type="checkbox" id="firstDropCheck" onchange="toggleFirstDrop(this.checked)" />
        <span>Start scale timer on 1st drop <span class="sub">(OFF = sync with machine valve)</span></span>
      </label>
      <div class="ctl-row">
        <span>1st-drop weight threshold <span class="sub">(0.1–2.0 g)</span></span>
        <div class="ctl-right">
          <input type="number" id="firstDropInput" min="0.1" max="2.0" step="0.1" placeholder="0.3" />
          <button id="firstDropBtn" onclick="setFirstDropThreshold()">Set</button>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="shot-hdr">
        <h2>Brew-by-Time</h2>
        <span class="badge fast">EXPERIMENTAL</span>
      </div>
      <div class="exp-box">
        <strong>Experimental disclaimer:</strong> Streams a synthetic weight curve shaped from your real BBW shots so the Linea Mini closes its valve at your target time while landing on your active Dose target (0.0 g error). Requires <strong>Dose 1</strong> or <strong>Dose 2</strong> mode (not Continuous). Although shaped to preserve La Marzocco's adaptive drip predictor, synthetic curves may still affect drip prediction over time — monitor your next BBW shot after switching back.
      </div>
      <div class="sub" id="bbtStatusText">Checking BBW reference data...</div>
      <div class="exp-prog" id="bbtProg"><div id="bbtProgBar" style="width:0%"></div></div>
      <label class="toggle-row" style="margin-top:6px">
        <input type="checkbox" id="bbtEnableCheck" onchange="toggleBbtEnabled(this.checked)" disabled />
        <span>Enable Brew-by-Time (Experimental) <span class="sub" id="bbtDoseHint"></span></span>
      </label>
      <div class="ctl-row">
        <span>Target brew time <span class="sub">(5–60 s)</span></span>
        <div class="ctl-right">
          <input type="number" id="bbtSecInput" min="5" max="60" step="0.5" placeholder="28.0" />
          <button id="bbtSecBtn" onclick="setBbtSec()">Set</button>
        </div>
      </div>
      <label class="toggle-row">
        <input type="checkbox" id="bbtFirstDropCheck" onchange="toggleBbtFirstDrop(this.checked)" />
        <span>Count time from 1st drop <span class="sub">(requires BOOKOO on; falls back to valve open if off)</span></span>
      </label>
    </div>

    <div class="card">
      <h2>Bridge Identity &amp; Standby</h2>
      <div class="sub" style="margin-bottom:8px">Static Public BLE MAC: <strong id="staticMac" style="color:#fff">--</strong></div>
      <div class="inline">
        <input type="text" id="advName" maxlength="20" placeholder="LMZ-BOOKOO" />
        <button class="primary" onclick="saveName()">Save</button>
      </div>
      <div class="actions">
        <button id="pairBtn" onclick="togglePairing()">Pairing / Test Mode (3m)</button>
      </div>
      <label class="toggle-row">
        <input type="checkbox" id="keepaliveCheck" onchange="toggleKeepalive(this.checked)" />
        <span>Keep Mini connected when BOOKOO is off (0.00 g keepalive)</span>
      </label>
    </div>
  </section>

  <section class="tab-panel" id="tab-system" role="tabpanel">
    <div class="card">
      <h2>Software Update (OTA)</h2>
      <div class="sub" style="margin-bottom:8px">
        GitHub Releases (<span id="ghRepo">BarYamin/bookoo-lm-pi</span> · <strong id="ghChannelState" style="color:#4fc3f7">Stable</strong>)
      </div>
      <div class="ctl-row" style="margin-top:0;border-top:none;padding-top:0;margin-bottom:8px">
        <span>Release channel <span class="sub">(Beta includes experimental prereleases)</span></span>
        <div class="ctl-right">
          <select id="otaChannelSel" onchange="setOtaChannel(this.value)">
            <option value="stable">Stable</option>
            <option value="beta">Beta</option>
          </select>
        </div>
      </div>
      <div class="sub" id="ghUpdateStatus" style="margin-bottom:8px">Checks public GitHub Releases automatically every 15 min</div>
      <div class="actions" style="margin-top:0">
        <button id="ghCheckBtn" onclick="checkGithub()">Check Latest</button>
        <button class="primary" id="ghPullBtn" onclick="pullGithub()" disabled>Pull &amp; Install</button>
      </div>
      <div class="ota-banner" id="otaBanner"></div>
    </div>

    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px">
        <h2 style="margin:0">Portal Access Lock</h2>
        <span class="badge" id="authBadge">Open LAN</span>
      </div>
      <div class="sub" id="authDesc" style="margin-bottom:8px">
        Optional password lock for shared Wi-Fi networks. Stored only as a salted PBKDF2-SHA256 digest (never plaintext).
      </div>
      <div id="authCurrentRow" class="inline" style="margin-bottom:8px;display:none">
        <input type="password" id="authCurrentPw" autocomplete="current-password" placeholder="Current password" />
      </div>
      <div class="inline" style="margin-bottom:8px">
        <input type="password" id="authNewPw" autocomplete="new-password" placeholder="New password (min 4 chars)" />
      </div>
      <div class="inline" style="margin-bottom:8px">
        <input type="password" id="authConfirmPw" autocomplete="new-password" placeholder="Confirm new password" />
      </div>
      <div class="actions" style="margin-top:0">
        <button class="primary" id="authSaveBtn" onclick="savePortalPassword()">Enable Lock</button>
        <button class="danger" id="authRemoveBtn" onclick="removePortalPassword()" style="display:none">Remove Lock</button>
        <button id="authLogoutBtn" onclick="logoutPortal()" style="display:none">Sign Out</button>
      </div>
      <div class="sub" style="margin-top:8px">
        Forgot password? Run <code>sudo rm /var/lib/bookoo-lm-pi/auth.json &amp;&amp; sudo systemctl restart bookoo-lm-bridge</code> via SSH.
      </div>
    </div>

    <div class="card">
      <h2>Diagnostics Export</h2>
      <div class="sub" style="margin-bottom:8px">
        Download a scrubbed JSON diagnostics bundle (logs, BlueZ info, recent shots — zero credentials) to attach to a bug report.
      </div>
      <div class="inline" style="margin-bottom:8px">
        <input type="text" id="diagNote" maxlength="200" placeholder="Optional note (e.g. shot stopped early at 28g)" />
      </div>
      <div class="actions" style="margin-top:0">
        <button class="primary" onclick="downloadDiagnostics()">Download Diagnostics JSON</button>
      </div>
    </div>

    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px">
        <h2 style="margin:0">Live Bridge Log</h2>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button style="flex:0 0 auto;min-width:54px;padding:5px 10px;font-size:0.75rem" onclick="copyLogs()">Copy</button>
          <button style="flex:0 0 auto;min-width:68px;padding:5px 10px;font-size:0.75rem" onclick="downloadLogs()">Download</button>
          <button style="flex:0 0 auto;min-width:50px;padding:5px 10px;font-size:0.75rem" onclick="openRawLogs()">Raw</button>
          <button style="flex:0 0 auto;min-width:54px;padding:5px 10px;font-size:0.75rem" onclick="clearLogs()">Clear</button>
        </div>
      </div>
      <label class="toggle-row" style="margin-top:0;margin-bottom:8px;padding-top:0;border-top:none">
        <input type="checkbox" id="bleDebugCheck" onchange="toggleBleDebug(this.checked)" />
        <span>Verbose BLE packet log (captures all RX/TX, 0x26, 4C8A &amp; Air Patch hex)</span>
      </label>
      <div class="log-box" id="logBox"></div>
    </div>
  </section>
</div>
<div class="toast" id="toast"></div>

<script>
__JS_AUTH_CRYPTO__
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
const VALID_TABS = ['live', 'scale', 'brew', 'system'];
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
let _sseConnected = false;
let _liveRenderMode = false;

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
      : 'Release BOOKOO (5 min)';
    relBtn.className = releaseActive ? 'primary' : '';

    const bkDot = document.getElementById('bkDot');
    bkDot.className = 'dot ' + (d.bookoo.connected && d.bookoo.fresh ? 'ok' : ((d.bookoo.bound_mac && !releaseActive) ? 'wait' : ''));
    document.getElementById('forgetBtn').disabled = !d.bookoo.bound_mac;
    document.getElementById('bkTitle').textContent = d.bookoo.bound_name ? `BOOKOO · ${d.bookoo.bound_name}` : 'BOOKOO Scale';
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
    if (scaleFwSec && scaleFw && (scaleFw.installed_version || scaleFw.latest_version)) {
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
        fwBadge.textContent = `v${scaleFw.latest_version} Available`;
        fwBadge.className = 'badge fast';
      } else if (scaleFw.installed_version && scaleFw.latest_version) {
        fwBadge.textContent = 'Up to date';
        fwBadge.className = 'badge balanced';
      } else {
        fwBadge.textContent = scaleFw.checking ? 'Checking...' : 'Unknown';
        fwBadge.className = 'badge';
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
      const newLogs = d.logs.join('\\n');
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
  msg.textContent = 'Scanning 5s — make sure your BOOKOO scale is ON...';
  try {
    const r = await fetch('/api/bookoo/scan', { method: 'POST' });
    const d = await r.json();
    scannedScales = d.scales || [];
    sel.innerHTML = '';
    if (!scannedScales.length) {
      msg.textContent = 'No BOOKOO scales found nearby.';
    } else {
      scannedScales.forEach(s => {
        const opt = document.createElement('option');
        opt.value = s.address;
        opt.textContent = `${s.name} · ${s.address} (${s.rssi} dBm)`;
        sel.appendChild(opt);
      });
      picker.style.display = 'block';
      msg.textContent = `Found ${scannedScales.length} BOOKOO scale${scannedScales.length === 1 ? '' : 's'} — choose one and click Pair Scale.`;
    }
  } catch (e) {
    msg.textContent = 'Scan failed.';
  } finally {
    btn.disabled = false; btn.textContent = 'Scan BOOKOO';
  }
}

async function bindSelectedScale() {
  const sel = document.getElementById('scanSelect');
  const addr = sel.value;
  if (!addr) { toast('Select a BOOKOO scale first'); return; }
  const match = scannedScales.find(s => s.address === addr);
  await bindScale(addr, match ? match.name : 'BOOKOO Scale');
}

async function bindScale(address, name) {
  await fetch('/api/bookoo/bind', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ address, name })
  });
  document.getElementById('scanPicker').style.display = 'none';
  document.getElementById('scanMsg').textContent = '';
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
        `password_change\n${ch.challenge}\n${clientNonce}\n${newSalt}\n${newDigest}`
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
      const sessKey = BK_AUTH.hmacHex(newDigest, `session\n${d.sid}\n${sessChallenge}\n${clientNonce}`);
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
    const proof = BK_AUTH.hmacHex(curKey, `password_remove\n${ch.challenge}\n${clientNonce}`);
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
        while ((idx = buf.indexOf('\\n\\n')) !== -1) {
          const block = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          for (const line of block.split('\\n')) {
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
    : (_activeBrewLive ? 200 : 800);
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
</script>
</body>
</html>
""".replace("__JS_AUTH_CRYPTO__", _JS_AUTH_CRYPTO)


class WebPortalServer:
    """Minimal pure-asyncio HTTP/1.1 server hosting the bridge cockpit & JSON API."""

    def __init__(
        self,
        callbacks: PortalCallbacks,
        host: str = "0.0.0.0",
        port: int = 80,
        auth: Optional[PortalAuthManager] = None,
    ) -> None:
        self._cb = callbacks
        self._host = host
        self._requested_port = port
        self._auth = auth
        self.bound_port: Optional[int] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._started_at = time.monotonic()
        self._stopping = False
        self._sse_writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> Optional[int]:
        if self._requested_port <= 0:
            log.info("Web portal disabled (WEB_PORT=%d)", self._requested_port)
            return None

        ports_to_try = [self._requested_port]
        if self._requested_port == 80:
            ports_to_try.append(8080)

        for port in ports_to_try:
            try:
                self._server = await asyncio.start_server(self._handle_client, self._host, port)
                sock = self._server.sockets[0] if self._server.sockets else None
                self.bound_port = sock.getsockname()[1] if sock else port
                log.info("Web portal listening on http://%s:%d", self._host, self.bound_port)
                return self.bound_port
            except OSError as exc:
                log.warning("Could not bind web portal on port %d: %s", port, exc)

        log.error("Web portal could not start (BLE bridge continues normally)")
        return None

    async def stop(self) -> None:
        self._stopping = True
        for writer in list(self._sse_writers):
            try:
                writer.close()
            except Exception:
                pass
        self._sse_writers.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            self.bound_port = None

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            method, path, body, headers = await self._read_request(reader)
            if not method:
                return
            peer = writer.get_extra_info("peername")
            client_ip = str(peer[0]) if isinstance(peer, tuple) and peer else ""
            if method == "GET" and path.split("?", 1)[0] == "/api/events":
                if self._auth is not None and not self._auth.verify_hmac_request(method, path, body, headers):
                    await self._write_response(
                        writer,
                        "401 Unauthorized",
                        "application/json; charset=utf-8",
                        json.dumps({"error": "Authentication required", "auth_required": True}).encode("utf-8"),
                    )
                    return
                _, _, qs = path.partition("?")
                include_live = "live=1" in qs.split("&")
                await self._stream_events(writer, include_live=include_live)
                return
            status, content_type, payload, extra_headers = await self._dispatch_full(
                method, path, body, headers=headers, client_ip=client_ip
            )
            await self._write_response(writer, status, content_type, payload, extra_headers=extra_headers)
        except (asyncio.TimeoutError, ConnectionError):
            pass
        except ValueError as exc:
            try:
                await self._write_response(
                    writer,
                    "400 Bad Request",
                    "application/json; charset=utf-8",
                    json.dumps({"error": str(exc)}).encode("utf-8"),
                )
            except Exception:
                pass
        except Exception as exc:
            log.debug("Web request error: %s", exc)
            try:
                await self._write_response(
                    writer,
                    "500 Internal Server Error",
                    "application/json; charset=utf-8",
                    json.dumps({"error": str(exc)}).encode("utf-8"),
                )
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _read_request(self, reader: asyncio.StreamReader) -> tuple[str, str, bytes, dict[str, str]]:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=HTTP_READ_TIMEOUT_SEC)
        if len(head) > MAX_HEADER_BYTES:
            raise ValueError("Headers too large")
        lines = head.decode("iso-8859-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) < 2:
            return "", "", b"", {}
        method = parts[0].upper()
        path = parts[1]

        headers: dict[str, str] = {}
        content_len = 0
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                kl = k.strip().lower()
                vs = v.strip()
                headers[kl] = vs
                if kl == "content-length":
                    content_len = int(vs)

        if content_len < 0 or content_len > MAX_REQUEST_BYTES:
            raise ValueError(f"Request body too large ({content_len} bytes; max {MAX_REQUEST_BYTES})")

        body = (
            await asyncio.wait_for(reader.readexactly(content_len), timeout=HTTP_READ_TIMEOUT_SEC)
            if content_len > 0
            else b""
        )
        return method, path, body, headers

    @staticmethod
    def _normalize_host_port(netloc: str, default_port: int = 80) -> tuple[str, int]:
        parsed = urllib.parse.urlsplit(f"//{netloc.strip()}")
        host = (parsed.hostname or "").lower()
        try:
            port = parsed.port or default_port
        except ValueError:
            return ("", -1)
        return (host, port)

    @classmethod
    def _check_csrf(cls, method: str, headers: Optional[dict[str, str]]) -> Optional[str]:
        """Blocks cross-site browser POST/mutating requests (CSRF) while permitting same-origin & API clients."""
        if method in ("GET", "HEAD", "OPTIONS") or not headers:
            return None
        fetch_site = headers.get("sec-fetch-site", "").strip().lower()
        if fetch_site and fetch_site not in ("same-origin", "same-site", "none"):
            return "Cross-site request blocked"
        origin = headers.get("origin", "").strip()
        if origin:
            if origin.lower() == "null":
                return "Null origin request blocked"
            parsed = urllib.parse.urlsplit(origin)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                return "Invalid origin header"
            host_hdr = headers.get("host", "").strip()
            if not host_hdr:
                return "Missing Host header"
            origin_default = 443 if parsed.scheme == "https" else 80
            origin_hp = cls._normalize_host_port(parsed.netloc, origin_default)
            host_hp = cls._normalize_host_port(host_hdr, 80)
            if origin_hp != host_hp:
                return "Cross-origin request blocked"
        return None

    async def _dispatch(
        self,
        method: str,
        raw_path: str,
        body: bytes,
        headers: Optional[dict[str, str]] = None,
        client_ip: str = "",
    ) -> tuple[str, str, bytes]:
        status, content_type, payload, _ = await self._dispatch_full(
            method, raw_path, body, headers=headers, client_ip=client_ip
        )
        return status, content_type, payload

    async def _dispatch_full(
        self,
        method: str,
        raw_path: str,
        body: bytes,
        headers: Optional[dict[str, str]] = None,
        client_ip: str = "",
    ) -> tuple[str, str, bytes, list[str]]:
        csrf_err = self._check_csrf(method, headers)
        if csrf_err is not None:
            log.warning("Blocked %s %s (%s)", method, raw_path, csrf_err)
            st, ct, raw = self._json_err("403 Forbidden", csrf_err)
            return st, ct, raw, []
        path, _, query = raw_path.partition("?")
        auth = self._auth
        auth_enabled = bool(auth and auth.is_enabled)

        if method == "GET" and path == "/api/auth/challenge":
            if auth is None:
                st, ct, raw = self._json_ok({"enabled": False, "server_time": int(time.time())})
                return st, ct, raw, []
            st, ct, raw = self._json_ok(auth.create_challenge())
            return st, ct, raw, []

        if method == "POST" and path == "/api/auth/login":
            if auth is None or not auth.is_enabled:
                st, ct, raw = self._json_ok({"ok": True, "enabled": False})
                return st, ct, raw, []
            req = self._parse_json(body)
            if "password" in req:
                st, ct, raw = self._json_err(
                    "400 Bad Request",
                    "Plaintext password login is disabled; use challenge-response",
                )
                return st, ct, raw, []
            try:
                sid, server_time = auth.login_with_proof(
                    challenge=str(req.get("challenge") or ""),
                    client_nonce=str(req.get("client_nonce") or ""),
                    proof=str(req.get("proof") or ""),
                    client_ip=client_ip,
                )
            except AuthError as exc:
                st, ct, raw = self._json_err(exc.status, str(exc))
                return st, ct, raw, []
            st, ct, raw = self._json_ok(
                {"ok": True, "enabled": True, "sid": sid, "server_time": server_time}
            )
            return st, ct, raw, [f"Set-Cookie: {auth.build_set_cookie(sid)}"]

        if method == "POST" and path == "/api/auth/logout":
            if auth is not None:
                auth.logout(auth.extract_session_cookie(headers))
                cookie = auth.build_set_cookie(None)
                st, ct, raw = self._json_ok({"ok": True})
                return st, ct, raw, [f"Set-Cookie: {cookie}"]
            st, ct, raw = self._json_ok({"ok": True})
            return st, ct, raw, []

        # Per-request HMAC verification (checked once per request so nonces are never double-consumed)
        is_hmac_authed = True if auth is None else auth.verify_hmac_request(method, raw_path, body, headers)

        if method == "GET" and path == "/api/auth/status":
            st, ct, raw = self._json_ok({"enabled": auth_enabled, "authenticated": is_hmac_authed})
            return st, ct, raw, []

        if method == "GET" and path in ("/", "/index.html"):
            has_shell_cookie = bool(auth is None or auth.has_valid_session_cookie(headers))
            if auth_enabled and not (is_hmac_authed or has_shell_cookie):
                return "200 OK", "text/html; charset=utf-8", UNLOCK_HTML.encode("utf-8"), []
            return "200 OK", "text/html; charset=utf-8", PORTAL_HTML.encode("utf-8"), []

        if auth_enabled and not is_hmac_authed:
            return (
                "401 Unauthorized",
                "application/json; charset=utf-8",
                json.dumps({"error": "Authentication required", "auth_required": True}).encode("utf-8"),
                [],
            )

        if method == "POST" and path == "/api/auth/password":
            if auth is None:
                st, ct, raw = self._json_err("501 Not Implemented", "Portal authentication unavailable")
                return st, ct, raw, []
            req = self._parse_json(body)
            if "new_password" in req or "current_password" in req:
                st, ct, raw = self._json_err(
                    "400 Bad Request",
                    "Plaintext passwords are not accepted; use challenge-response",
                )
                return st, ct, raw, []
            remove = bool(req.get("remove"))
            try:
                if remove:
                    auth.remove_verifier(
                        challenge=str(req.get("challenge") or ""),
                        client_nonce=str(req.get("client_nonce") or ""),
                        current_proof=str(req.get("current_proof") or ""),
                        client_ip=client_ip,
                    )
                    st, ct, raw = self._json_ok({"ok": True, "enabled": False})
                    return st, ct, raw, [f"Set-Cookie: {auth.build_set_cookie(None)}"]
                sid, server_time = auth.set_verifier(
                    new_salt_hex=str(req.get("new_salt") or ""),
                    new_digest_hex=str(req.get("new_digest") or ""),
                    new_iterations=int(req.get("new_iterations") or 0),
                    client_nonce=str(req.get("client_nonce") or ""),
                    challenge=str(req.get("challenge") or ""),
                    current_proof=str(req.get("current_proof") or ""),
                    client_ip=client_ip,
                )
                st, ct, raw = self._json_ok(
                    {"ok": True, "enabled": True, "sid": sid, "server_time": server_time}
                )
                return st, ct, raw, [f"Set-Cookie: {auth.build_set_cookie(sid)}"]
            except AuthError as exc:
                st, ct, raw = self._json_err(exc.status, str(exc))
                return st, ct, raw, []

        st, ct, raw = await self._dispatch_authed(method, path, query, body)
        return st, ct, raw, []

    async def _dispatch_authed(
        self,
        method: str,
        path: str,
        query: str,
        body: bytes,
    ) -> tuple[str, str, bytes]:
        if method == "GET" and path == "/api/status":
            data = dict(self._cb.get_status())
            data["version"] = __version__
            data["uptime_s"] = int(time.monotonic() - self._started_at)
            data["auth"] = {"enabled": bool(self._auth and self._auth.is_enabled)}
            return self._json_ok(data)

        if method == "GET" and path == "/api/logs.txt":
            data = self._cb.get_status()
            lines = data.get("logs") or []
            return "200 OK", "text/plain; charset=utf-8", "\n".join(str(x) for x in lines).encode("utf-8")

        if method == "POST" and path == "/api/bookoo/scan":
            scales = await self._cb.scan_bookoo()
            return self._json_ok({"scales": scales})

        if method == "POST" and path == "/api/bookoo/bind":
            req = self._parse_json(body)
            address = str(req.get("address") or "").strip().upper()
            name = str(req.get("name") or "BOOKOO").strip() or "BOOKOO"
            if not address:
                return self._json_err("400 Bad Request", "address is required")
            await self._cb.bind_bookoo(address, name)
            return self._json_ok({"ok": True, "address": address, "name": name})

        if method == "POST" and path == "/api/bookoo/forget":
            await self._cb.forget_bookoo()
            return self._json_ok({"ok": True})

        if method == "POST" and path == "/api/bookoo/tare":
            ok = await self._cb.tare_bookoo()
            return self._json_ok({"ok": ok})

        if method == "POST" and path == "/api/bookoo/tare-start":
            if self._cb.tare_start_bookoo is None:
                return self._json_err("501 Not Implemented", "Tare + start unavailable")
            ok = await self._cb.tare_start_bookoo()
            return self._json_ok({"ok": ok})

        if method == "POST" and path == "/api/bookoo/settings":
            req = self._parse_json(body)
            resp: dict[str, Any] = {"ok": True}
            applied = False
            if "flow_smoothing" in req:
                if self._cb.set_bookoo_smoothing is None:
                    return self._json_err("501 Not Implemented", "Flow smoothing control unavailable")
                flag = bool(req.get("flow_smoothing"))
                ok = await self._cb.set_bookoo_smoothing(flag)
                resp["flow_smoothing"] = flag
                resp["ok"] = resp["ok"] and ok
                applied = True
            if "buzzer_level" in req:
                if self._cb.set_bookoo_beep is None:
                    return self._json_err("501 Not Implemented", "Buzzer control unavailable")
                try:
                    level = max(0, min(5, int(req.get("buzzer_level"))))
                except (TypeError, ValueError):
                    return self._json_err("400 Bad Request", "buzzer_level must be an integer 0..5")
                ok = await self._cb.set_bookoo_beep(level)
                resp["buzzer_level"] = level
                resp["ok"] = resp["ok"] and ok
                applied = True
            if "standby_minutes" in req:
                if self._cb.set_bookoo_auto_off is None:
                    return self._json_err("501 Not Implemented", "Standby control unavailable")
                try:
                    minutes = max(5, min(30, int(req.get("standby_minutes"))))
                except (TypeError, ValueError):
                    return self._json_err("400 Bad Request", "standby_minutes must be an integer 5..30")
                ok = await self._cb.set_bookoo_auto_off(minutes)
                resp["standby_minutes"] = minutes
                resp["ok"] = resp["ok"] and ok
                applied = True
            if not applied:
                return self._json_err(
                    "400 Bad Request",
                    "Specify at least one of flow_smoothing, buzzer_level, or standby_minutes",
                )
            return self._json_ok(resp)

        if method == "POST" and path == "/api/bookoo/shutdown":
            if self._cb.shutdown_bookoo is None:
                return self._json_err("501 Not Implemented", "Shutdown control unavailable")
            ok = await self._cb.shutdown_bookoo()
            return self._json_ok({"ok": ok})

        if method == "POST" and path == "/api/bookoo/mode/refresh":
            if self._cb.refresh_bookoo_mode is None:
                return self._json_err("501 Not Implemented", "Mode probe unavailable")
            ok = await self._cb.refresh_bookoo_mode()
            return self._json_ok({"ok": ok})

        if method == "POST" and path == "/api/bookoo/mode/switch":
            if self._cb.switch_bookoo_mode is None:
                return self._json_err("501 Not Implemented", "Mode switch unavailable")
            req = self._parse_json(body)
            if "mode" not in req:
                return self._json_err("400 Bad Request", "mode is required (integer 0..255)")
            try:
                mode_val = max(0, min(255, int(req.get("mode"))))
                submode_val = (
                    max(0, min(255, int(req.get("submode"))))
                    if "submode" in req and req.get("submode") is not None
                    else None
                )
            except (TypeError, ValueError):
                return self._json_err("400 Bad Request", "mode and submode must be integers 0..255")
            ok = await self._cb.switch_bookoo_mode(mode_val, submode_val)
            return self._json_ok({"ok": ok, "mode": mode_val, "submode": submode_val})

        if method == "POST" and path == "/api/bookoo/mode/visibility":
            req = self._parse_json(body)
            if "mode" in req and "enabled" in req:
                if self._cb.set_bookoo_mode_enabled is None:
                    return self._json_err("501 Not Implemented", "Mode visibility unavailable")
                try:
                    mode_idx = max(0, min(7, int(req.get("mode"))))
                except (TypeError, ValueError):
                    return self._json_err("400 Bad Request", "mode must be an integer 0..7")
                enabled_flag = bool(req.get("enabled"))
                try:
                    ok = await self._cb.set_bookoo_mode_enabled(mode_idx, enabled_flag)
                except ValueError as exc:
                    return self._json_err("400 Bad Request", str(exc))
                return self._json_ok({"ok": ok, "mode": mode_idx, "enabled": enabled_flag})
            if self._cb.set_bookoo_mode_visibility is None:
                return self._json_err("501 Not Implemented", "Mode visibility unavailable")
            if "arg1" not in req:
                return self._json_err("400 Bad Request", "Specify mode+enabled or arg1 (0..255)")
            try:
                arg1 = max(0, min(255, int(req.get("arg1"))))
                arg2 = max(0, min(255, int(req.get("arg2", 0))))
            except (TypeError, ValueError):
                return self._json_err("400 Bad Request", "arg1 and arg2 must be integers 0..255")
            ok = await self._cb.set_bookoo_mode_visibility(arg1, arg2)
            return self._json_ok({"ok": ok, "arg1": arg1, "arg2": arg2})

        if method == "POST" and path == "/api/bookoo/firmware/check":
            if self._cb.check_scale_firmware is None:
                return self._json_err("501 Not Implemented", "Scale firmware check unavailable")
            info = await self._cb.check_scale_firmware()
            return self._json_ok(info)

        if method == "POST" and path == "/api/bookoo/ultra":
            req = self._parse_json(body)
            resp_u: dict[str, Any] = {"ok": True}
            applied_u = False
            if "weight_limit_code" in req:
                if self._cb.set_bookoo_ultra_weight_limit is None:
                    return self._json_err("501 Not Implemented", "Ultra weight limit unavailable")
                try:
                    wl = int(req.get("weight_limit_code"))
                except (TypeError, ValueError):
                    return self._json_err("400 Bad Request", "weight_limit_code must be 1 or 2")
                if wl not in (1, 2):
                    return self._json_err("400 Bad Request", "weight_limit_code must be 1 or 2")
                resp_u["weight_limit_code"] = wl
                resp_u["ok"] = resp_u["ok"] and await self._cb.set_bookoo_ultra_weight_limit(wl)
                applied_u = True
            if "body_color_code" in req:
                if self._cb.set_bookoo_ultra_body_color is None:
                    return self._json_err("501 Not Implemented", "Ultra body color unavailable")
                try:
                    bc = int(req.get("body_color_code"))
                except (TypeError, ValueError):
                    return self._json_err("400 Bad Request", "body_color_code must be 1 or 2")
                if bc not in (1, 2):
                    return self._json_err("400 Bad Request", "body_color_code must be 1 or 2")
                resp_u["body_color_code"] = bc
                resp_u["ok"] = resp_u["ok"] and await self._cb.set_bookoo_ultra_body_color(bc)
                applied_u = True
            if "auto_stop_timing" in req:
                if self._cb.set_bookoo_ultra_auto_stop is None:
                    return self._json_err("501 Not Implemented", "Ultra auto-stop unavailable")
                try:
                    cond = max(0, min(2, int(req.get("auto_stop_timing"))))
                except (TypeError, ValueError):
                    return self._json_err("400 Bad Request", "auto_stop_timing must be 0..2")
                resp_u["auto_stop_timing"] = cond
                resp_u["ok"] = resp_u["ok"] and await self._cb.set_bookoo_ultra_auto_stop(cond, 1)
                applied_u = True
            if "auto_stop_ratio" in req:
                if self._cb.set_bookoo_ultra_auto_stop is None:
                    return self._json_err("501 Not Implemented", "Ultra auto-stop unavailable")
                try:
                    cond_r = max(0, min(2, int(req.get("auto_stop_ratio"))))
                except (TypeError, ValueError):
                    return self._json_err("400 Bad Request", "auto_stop_ratio must be 0..2")
                resp_u["auto_stop_ratio"] = cond_r
                resp_u["ok"] = resp_u["ok"] and await self._cb.set_bookoo_ultra_auto_stop(cond_r, 2)
                applied_u = True
            if not applied_u:
                return self._json_err(
                    "400 Bad Request",
                    "Specify weight_limit_code, body_color_code, auto_stop_timing, or auto_stop_ratio",
                )
            return self._json_ok(resp_u)

        if method == "POST" and path == "/api/bookoo/release":
            if self._cb.release_bookoo is None:
                return self._json_err("501 Not Implemented", "Release control unavailable")
            req = self._parse_json(body)
            raw_dur = req.get("duration_s", 300)
            try:
                dur = float(raw_dur)
            except (TypeError, ValueError):
                return self._json_err("400 Bad Request", "duration_s must be numeric")
            rem = await self._cb.release_bookoo(dur)
            return self._json_ok({"ok": True, "released_remaining_s": rem})

        if method == "POST" and path == "/api/bookoo/resume":
            if self._cb.resume_bookoo is None:
                return self._json_err("501 Not Implemented", "Resume control unavailable")
            await self._cb.resume_bookoo()
            return self._json_ok({"ok": True, "released_remaining_s": 0})

        if method == "POST" and path == "/api/pairing/start":
            rem = await self._cb.start_pairing()
            return self._json_ok({"ok": True, "pairing_remaining_s": rem})

        if method == "POST" and path == "/api/pairing/stop":
            await self._cb.stop_pairing()
            return self._json_ok({"ok": True, "pairing_remaining_s": 0})

        if method == "POST" and path == "/api/config":
            req = self._parse_json(body)
            resp: dict[str, Any] = {"ok": True}
            if "advertise_name" in req:
                raw_name = str(req.get("advertise_name") or "").strip()
                resp["advertise_name"] = await self._cb.set_advertise_name(raw_name)
            if "keepalive_when_off" in req:
                enabled = bool(req.get("keepalive_when_off"))
                resp["keepalive_when_off"] = await self._cb.set_keepalive_when_off(enabled)
            if "auto_shutdown_on_standby" in req and self._cb.set_auto_shutdown_on_standby is not None:
                resp["auto_shutdown_on_standby"] = await self._cb.set_auto_shutdown_on_standby(
                    bool(req.get("auto_shutdown_on_standby"))
                )
            if "ready_chime_enabled" in req and self._cb.set_ready_chime_enabled is not None:
                resp["ready_chime_enabled"] = await self._cb.set_ready_chime_enabled(
                    bool(req.get("ready_chime_enabled"))
                )
            if "auto_compatible_mode" in req and self._cb.set_auto_compatible_mode is not None:
                resp["auto_compatible_mode"] = await self._cb.set_auto_compatible_mode(
                    bool(req.get("auto_compatible_mode"))
                )
            if "tap_gestures_enabled" in req and self._cb.set_tap_gestures_enabled is not None:
                resp["tap_gestures_enabled"] = await self._cb.set_tap_gestures_enabled(
                    bool(req.get("tap_gestures_enabled"))
                )
            if "auto_tare_on_cup" in req and self._cb.set_auto_tare_on_cup is not None:
                resp["auto_tare_on_cup"] = await self._cb.set_auto_tare_on_cup(
                    bool(req.get("auto_tare_on_cup"))
                )
            if "timer_start_on_first_drop" in req and self._cb.set_timer_start_on_first_drop is not None:
                resp["timer_start_on_first_drop"] = await self._cb.set_timer_start_on_first_drop(
                    bool(req.get("timer_start_on_first_drop"))
                )
            if "first_drop_threshold_g" in req and self._cb.set_first_drop_threshold_g is not None:
                try:
                    threshold = float(req.get("first_drop_threshold_g"))
                except (TypeError, ValueError):
                    return self._json_err("400 Bad Request", "first_drop_threshold_g must be numeric (0.1..2.0)")
                resp["first_drop_threshold_g"] = await self._cb.set_first_drop_threshold_g(threshold)
            if "brew_by_time_sec" in req and self._cb.set_brew_by_time_sec is not None:
                try:
                    sec = float(req.get("brew_by_time_sec"))
                except (TypeError, ValueError):
                    return self._json_err("400 Bad Request", "brew_by_time_sec must be numeric (5..60)")
                resp["brew_by_time_sec"] = await self._cb.set_brew_by_time_sec(sec)
            if "brew_by_time_from_first_drop" in req and self._cb.set_brew_by_time_from_first_drop is not None:
                resp["brew_by_time_from_first_drop"] = await self._cb.set_brew_by_time_from_first_drop(
                    bool(req.get("brew_by_time_from_first_drop"))
                )
            if "brew_by_time_enabled" in req and self._cb.set_brew_by_time_enabled is not None:
                try:
                    resp["brew_by_time_enabled"] = await self._cb.set_brew_by_time_enabled(
                        bool(req.get("brew_by_time_enabled"))
                    )
                except ValueError as exc:
                    return self._json_err("400 Bad Request", str(exc))
            if "ble_debug" in req and self._cb.set_ble_debug is not None:
                resp["ble_debug"] = await self._cb.set_ble_debug(bool(req.get("ble_debug")))
            if "update_channel" in req and self._cb.ota_set_channel is not None:
                resp["update_channel"] = await self._cb.ota_set_channel(str(req.get("update_channel") or "stable"))
            return self._json_ok(resp)

        if method == "POST" and path == "/api/logs/clear":
            self._cb.clear_logs()
            return self._json_ok({"ok": True})

        if method == "GET" and path == "/api/diagnostics":
            if self._cb.get_diagnostics is None:
                return self._json_err("501 Not Implemented", "Diagnostics unavailable")
            qs = urllib.parse.parse_qs(query)
            note = (qs.get("note") or [""])[0]
            bundle = await self._cb.get_diagnostics(note)
            return self._json_ok(bundle)

        if method == "GET" and path == "/api/shots":
            shots = self._cb.get_shots() if self._cb.get_shots is not None else []
            return self._json_ok({"shots": shots})

        if method == "GET" and path == "/api/shots.csv":
            shots = self._cb.get_shots() if self._cb.get_shots is not None else []
            csv_text = render_shots_csv(shots)
            return "200 OK", "text/csv; charset=utf-8", csv_text.encode("utf-8")

        if method == "GET" and path == "/api/shots/latest.svg":
            shots = self._cb.get_shots() if self._cb.get_shots is not None else []
            svg = render_shot_svg(shots[0] if shots else None)
            return "200 OK", "image/svg+xml; charset=utf-8", svg.encode("utf-8")

        if method == "POST" and path == "/api/shots/clear":
            if self._cb.clear_shots is not None:
                self._cb.clear_shots()
            return self._json_ok({"ok": True})

        if method == "POST" and path == "/api/ota/channel":
            if self._cb.ota_set_channel is None:
                return self._json_err("501 Not Implemented", "OTA channel control unavailable")
            req = self._parse_json(body)
            channel = await self._cb.ota_set_channel(str(req.get("channel") or "stable"))
            return self._json_ok({"ok": True, "channel": channel})

        if method == "POST" and path == "/api/ota/github/check":
            if self._cb.ota_github_check is None:
                return self._json_err("501 Not Implemented", "GitHub OTA unavailable")
            try:
                release = await self._cb.ota_github_check()
                return self._json_ok({"ok": True, "release": release})
            except OtaError as exc:
                return self._json_err("400 Bad Request", str(exc))

        if method == "POST" and path == "/api/ota/github/install":
            if self._cb.ota_github_install is None:
                return self._json_err("501 Not Implemented", "GitHub OTA unavailable")
            try:
                res = await self._cb.ota_github_install()
                return self._json_ok(res)
            except OtaError as exc:
                return self._json_err("400 Bad Request", str(exc))

        return self._json_err("404 Not Found", f"Unknown endpoint {method} {path}")

    def _build_event_snapshot(
        self,
        now: Optional[float] = None,
        include_uptime: bool = True,
        include_live: bool = False,
    ) -> dict[str, Any]:
        raw = dict(self._cb.get_status())
        raw.pop("logs", None)
        if not include_live:
            raw.pop("active_shot", None)
        raw["version"] = __version__
        raw["auth"] = {"enabled": bool(self._auth and self._auth.is_enabled)}
        if include_uptime:
            raw["uptime_s"] = int((time.monotonic() if now is None else now) - self._started_at)
        return raw

    @staticmethod
    def _event_change_key(snap: dict[str, Any]) -> tuple[Any, ...]:
        bookoo = snap.get("bookoo") or {}
        mini = snap.get("mini") or {}
        ota = snap.get("ota") or {}
        last_shot = snap.get("last_shot") or {}
        active_shot = snap.get("active_shot") or {}
        fw_upd = bookoo.get("firmware_update") or {}
        bbt = mini.get("brew_by_time") or {}
        return (
            bool(bookoo.get("connected")),
            bool(bookoo.get("fresh")),
            round(float(bookoo.get("grams", 0.0)), 2),
            round(float(bookoo.get("flow_gps", 0.0)), 2),
            int(bookoo.get("battery", 0)),
            bookoo.get("bound_mac"),
            bookoo.get("bound_name"),
            bookoo.get("standby_minutes"),
            bookoo.get("buzzer_level"),
            bookoo.get("flow_smoothing"),
            bookoo.get("model"),
            bookoo.get("firmware_raw"),
            bookoo.get("firmware_version"),
            fw_upd.get("latest_version"),
            bool(fw_upd.get("update_available")),
            bookoo.get("serial_number"),
            bookoo.get("current_mode"),
            bookoo.get("bbw_compatible_mode"),
            bookoo.get("enabled_modes_mask"),
            bookoo.get("auto_compatible_mode"),
            bool(bookoo.get("tap_gestures_enabled", True)),
            bool(bookoo.get("auto_tare_on_cup", True)),
            (bookoo.get("last_tap_event") or {}).get("seq"),
            (bookoo.get("ultra") or {}).get("weight_limit_code"),
            (bookoo.get("ultra") or {}).get("body_color_code"),
            (bookoo.get("ultra") or {}).get("auto_stop_timing"),
            bool((bookoo.get("released_remaining_s") or 0) > 0),
            bool(mini.get("advertising")),
            bool(mini.get("connected")),
            bool(mini.get("client_subscribed")),
            bool(mini.get("lm_bbw")),
            bool(mini.get("streaming")),
            int(mini.get("stream_hz", 10)),
            mini.get("advertise_name"),
            mini.get("static_mac"),
            round(float(mini.get("timer_s", 0.0)), 1),
            bool(mini.get("timer_running")),
            bool(mini.get("timer_start_on_first_drop")),
            round(float(mini.get("first_drop_threshold_g", 0.3)), 1),
            mini.get("target_dose_g"),
            bool(mini.get("brew_by_time_enabled")),
            round(float(mini.get("brew_by_time_sec", 28.0)), 1),
            bool(mini.get("brew_by_time_from_first_drop")),
            bool(bbt.get("ready")),
            int(bbt.get("reference_shots") or 0),
            ota.get("channel"),
            ota.get("latest_version"),
            bool(ota.get("update_available")),
            active_shot.get("state"),
            active_shot.get("elapsed_s"),
            len(active_shot.get("curve") or []),
            last_shot.get("id"),
            last_shot.get("final_weight_g"),
            last_shot.get("dial_in_tag"),
            snap.get("version"),
        )

    async def _stream_events(
        self,
        writer: asyncio.StreamWriter,
        *,
        include_live: bool = False,
    ) -> None:
        """Streams real-time bridge status over SSE (10 Hz live cockpit / 5 Hz HA, 15 s idle keepalive)."""
        if len(self._sse_writers) >= 8:
            await self._write_response(
                writer,
                "503 Service Unavailable",
                "application/json; charset=utf-8",
                json.dumps({"error": "Too many SSE clients"}).encode("utf-8"),
            )
            return

        header = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream; charset=utf-8\r\n"
            "Cache-Control: no-cache, no-store\r\n"
            "Transfer-Encoding: chunked\r\n"
            "Connection: close\r\n"
            "X-Accel-Buffering: no\r\n"
            "\r\n"
        ).encode("ascii")

        def _chunk(data: bytes) -> bytes:
            return f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n"

        peer = writer.get_extra_info("peername")
        peer_str = f"{peer[0]}:{peer[1]}" if isinstance(peer, tuple) and len(peer) >= 2 else str(peer)
        self._sse_writers.add(writer)
        log.info("SSE client connected (%s, active=%d%s)", peer_str, len(self._sse_writers), ", live" if include_live else "")
        try:
            writer.write(header)
            await writer.drain()

            last_key: Optional[tuple[Any, ...]] = None
            last_data_sent = 0.0
            last_heartbeat_sent = time.monotonic()

            while not self._stopping and not writer.is_closing():
                now = time.monotonic()
                snap = self._build_event_snapshot(include_uptime=False, include_live=include_live)
                key = self._event_change_key(snap)
                timer_running = bool((snap.get("mini") or {}).get("timer_running"))
                live_active = bool(snap.get("active_shot")) or timer_running

                if last_key is None or key != last_key or timer_running or (now - last_data_sent) >= 60.0:
                    snap["uptime_s"] = int(now - self._started_at)
                    frame = f"event: status\ndata: {json.dumps(snap, separators=(',', ':'))}\n\n".encode("utf-8")
                    writer.write(_chunk(frame))
                    await writer.drain()
                    last_key = key
                    last_data_sent = now
                    last_heartbeat_sent = now
                elif (now - last_heartbeat_sent) >= 15.0:
                    writer.write(_chunk(b": keepalive\n\n"))
                    await writer.drain()
                    last_heartbeat_sent = now

                await asyncio.sleep(0.1 if (include_live and live_active) else 0.2)
            if not writer.is_closing():
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        except (asyncio.CancelledError, ConnectionError, OSError):
            pass
        finally:
            self._sse_writers.discard(writer)
            log.info("SSE client disconnected (%s, active=%d)", peer_str, len(self._sse_writers))

    @staticmethod
    def _parse_json(body: bytes) -> dict[str, Any]:
        if not body:
            return {}
        val = json.loads(body.decode("utf-8"))
        return val if isinstance(val, dict) else {}

    @staticmethod
    def _json_ok(data: dict[str, Any]) -> tuple[str, str, bytes]:
        return "200 OK", "application/json; charset=utf-8", json.dumps(data).encode("utf-8")

    @staticmethod
    def _json_err(status: str, msg: str) -> tuple[str, str, bytes]:
        return status, "application/json; charset=utf-8", json.dumps({"error": msg}).encode("utf-8")

    @staticmethod
    async def _write_response(
        writer: asyncio.StreamWriter,
        status: str,
        content_type: str,
        payload: bytes,
        extra_headers: Optional[list[str]] = None,
    ) -> None:
        extra = ""
        if content_type.lower().startswith("text/html"):
            extra += f"Content-Security-Policy: {HTML_CSP}\r\n"
        for hdr in extra_headers or []:
            extra += f"{hdr}\r\n"
        header = (
            f"HTTP/1.1 {status}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(payload)}\r\n"
            f"Cache-Control: no-store\r\n"
            f"X-Content-Type-Options: nosniff\r\n"
            f"X-Frame-Options: SAMEORIGIN\r\n"
            f"Referrer-Policy: no-referrer\r\n"
            f"{extra}"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("ascii")
        writer.write(header + payload)
        await writer.drain()
