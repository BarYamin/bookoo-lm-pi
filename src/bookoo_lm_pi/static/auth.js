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
