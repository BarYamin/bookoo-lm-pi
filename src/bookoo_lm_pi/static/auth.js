/*
 * Portal auth helper (Bookoo-HMAC & challenge-response).
 *
 * Uses native Web Crypto (`window.crypto.subtle`) for PBKDF2 in Secure Contexts
 * (HTTPS / localhost), and falls back to vendored `fast-sha256` v1.3.0
 * (https://github.com/dchest/fast-sha256-js, commit 3aef11eb8222f819dc255996d86ba976f205dca2,
 * Unlicense / Public Domain, SHA-256: ba93f4e2e21d8908a1306d49c0d90056f43d2b1f5eb45ec0a1d0371ea849a050)
 * on plain LAN HTTP origins where browsers disable `crypto.subtle`.
 */
const BK_AUTH = (() => {
  const STORAGE_KEY = 'bookoo_hmac_v1';
  const enc = new TextEncoder();

  function getSha256() {
    if (typeof window !== 'undefined' && typeof window.sha256 === 'function') {
      return window.sha256;
    }
    if (typeof sha256 === 'function') {
      return sha256;
    }
    if (typeof module === 'object' && module && typeof module.exports === 'function') {
      return module.exports;
    }
    throw new Error('fast-sha256 library is not loaded');
  }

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
  function sha256Hex(bytes) {
    return bytesToHex(getSha256()(bytes));
  }
  function hmacHex(keyHex, text) {
    return bytesToHex(getSha256().hmac(hexToBytes(keyHex), utf8(text)));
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
    return bytesToHex(getSha256().pbkdf2(pwBytes, saltBytes, iterations, 32));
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
