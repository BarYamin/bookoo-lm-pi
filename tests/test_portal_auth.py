"""Unit tests for Portal Access Lock, Bookoo-HMAC, HACS auth interop, and vendored JS crypto."""

from __future__ import annotations

import asyncio
import sys

import pytest

from bookoo_lm_pi import acaia_protocol as acaia
from bookoo_lm_pi import bookoo_protocol as bookoo
from bookoo_lm_pi.bluez_gatt import (
    GATT_CHAR_IFACE,
    GATT_SERVICE_IFACE,
    FastLmzAdvertisement,
    LmzAdvertisement,
    build_lmz_adv_payloads,
    build_lunar_gatt_app,
)
from bookoo_lm_pi.state_machine import BridgeSession


@pytest.mark.asyncio
async def test_portal_access_lock_challenge_response_hmac_and_replay_protection(tmp_path) -> None:
    import json
    import secrets
    import socket
    import stat
    from bookoo_lm_pi.portal_auth import (
        PortalAuthManager,
        build_hmac_header,
        compute_login_proof,
        compute_password_change_proof,
        compute_password_remove_proof,
        derive_pbkdf2,
        derive_session_key,
    )
    from bookoo_lm_pi.web_server import PortalCallbacks, WebPortalServer

    now_mono = [1000.0]
    now_wall = [1_798_185_000.0]
    auth = PortalAuthManager(
        state_dir=tmp_path,
        clock=lambda: now_mono[0],
        wall_clock=lambda: now_wall[0],
        iterations=10_000,
    )
    assert auth.is_enabled is False

    async def _noop(*_a, **_kw):
        return True

    cb = PortalCallbacks(
        get_status=lambda: {"bookoo": {"connected": True}, "mini": {}, "logs": ["secret-log-line"]},
        scan_bookoo=lambda: asyncio.sleep(0, result=[]),
        bind_bookoo=_noop,
        forget_bookoo=_noop,
        tare_bookoo=_noop,
        set_advertise_name=_noop,
        set_keepalive_when_off=_noop,
        start_pairing=lambda: asyncio.sleep(0, result=180),
        stop_pairing=_noop,
        clear_logs=lambda: None,
    )
    srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=0, auth=auth)

    # 1. Open LAN by default (no password set)
    st, _, raw = await srv._dispatch("GET", "/api/status", b"")
    assert st == "200 OK"
    assert json.loads(raw.decode())["auth"] == {"enabled": False}
    st, _, raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
    assert st == "200 OK"
    ch0 = json.loads(raw.decode())
    assert ch0["enabled"] is False
    assert ch0["iterations"] == 10_000

    # Plaintext password setup is rejected
    st, _, _ = await srv._dispatch(
        "POST", "/api/auth/password", json.dumps({"new_password": "espresso-secret"}).encode()
    )
    assert st == "400 Bad Request"

    # 2. Setting initial password via PBKDF2 verifier (no plaintext on wire)
    salt1 = secrets.token_hex(16)
    key1 = derive_pbkdf2("espresso-secret", bytes.fromhex(salt1), 10_000)
    cn_setup = secrets.token_hex(16)
    st, _, raw, hdrs = await srv._dispatch_full(
        "POST",
        "/api/auth/password",
        json.dumps(
            {
                "new_salt": salt1,
                "new_digest": key1.hex(),
                "new_iterations": 10_000,
                "client_nonce": cn_setup,
            }
        ).encode(),
    )
    assert st == "200 OK"
    setup_resp = json.loads(raw.decode())
    sid1 = setup_resp["sid"]
    sess_key1 = derive_session_key(key1, sid1, "setup", cn_setup)
    assert auth.is_enabled is True
    assert any("Set-Cookie: bookoo_session=" in h and "HttpOnly" in h and "SameSite=Strict" in h for h in hdrs)
    saved_text = auth.auth_file.read_text(encoding="utf-8")
    assert "espresso-secret" not in saved_text
    assert '"scheme": "pbkdf2_sha256"' in saved_text
    assert stat.S_IMODE(auth.auth_file.stat().st_mode) == 0o600

    # Reload from disk verifies persistence without plaintext
    auth_reloaded = PortalAuthManager(
        state_dir=tmp_path,
        clock=lambda: now_mono[0],
        wall_clock=lambda: now_wall[0],
        iterations=10_000,
    )
    assert auth_reloaded.is_enabled is True
    assert auth_reloaded.verify_password("espresso-secret") is True
    assert auth_reloaded.verify_password("wrong") is False

    # 3. Unauthenticated requests blocked; cookie alone ONLY unlocks GET / shell, NEVER /api/*
    st, ct, html_raw = await srv._dispatch("GET", "/", b"")
    assert st == "200 OK" and ct.startswith("text/html")
    assert b"Unlock Portal" in html_raw
    assert b"BK_AUTH" in html_raw
    assert b"secret-log-line" not in html_raw
    assert b"Software Update (OTA)" not in html_raw

    cookie_val = next(h for h in hdrs if h.startswith("Set-Cookie:")).split(":", 1)[1].split(";", 1)[0].strip()
    st, _, shell_raw = await srv._dispatch("GET", "/", b"", headers={"cookie": cookie_val})
    assert st == "200 OK" and b"Software Update (OTA)" in shell_raw
    # Stolen cookie alone cannot access /api/status!
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"cookie": cookie_val})
    assert st == "401 Unauthorized"
    # Plaintext Bearer token is rejected!
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": "Bearer espresso-secret"})
    assert st == "401 Unauthorized"
    # Plaintext login body is rejected!
    st, _, _ = await srv._dispatch(
        "POST", "/api/auth/login", json.dumps({"password": "espresso-secret"}).encode()
    )
    assert st == "400 Bad Request"

    # 4. Session-signed Bookoo-HMAC unlocks /api/*, blocks replay, body tampering, and stale timestamps
    signed_hdr = build_hmac_header(
        sess_key1, "GET", "/api/status", int(now_wall[0]), secrets.token_hex(16), b"", sid=sid1
    )
    st, _, raw = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": signed_hdr})
    assert st == "200 OK"
    assert json.loads(raw.decode())["auth"] == {"enabled": True}
    # Replaying the exact same signed header is rejected!
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": signed_hdr})
    assert st == "401 Unauthorized"

    # Tampered POST body fails signature check
    post_body = b'{"ble_debug":true}'
    post_hdr = build_hmac_header(
        sess_key1, "POST", "/api/bookoo/tare", int(now_wall[0]), secrets.token_hex(16), post_body, sid=sid1
    )
    st, _, _ = await srv._dispatch("POST", "/api/bookoo/tare", b'{"ble_debug":false}', headers={"authorization": post_hdr})
    assert st == "401 Unauthorized"
    # Original untampered body still succeeds (nonce wasn't burned by failed verification)
    st, _, _ = await srv._dispatch("POST", "/api/bookoo/tare", post_body, headers={"authorization": post_hdr})
    assert st == "200 OK"

    # Stale timestamp (>60s skew) rejected
    stale_hdr = build_hmac_header(
        sess_key1, "GET", "/api/status", int(now_wall[0]) - 120, secrets.token_hex(16), b"", sid=sid1
    )
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": stale_hdr})
    assert st == "401 Unauthorized"

    # 5. Master-key Bookoo-HMAC (HA integration) works on REST & live SSE, rejects replay
    master_hdr = build_hmac_header(key1, "GET", "/api/status", int(now_wall[0]), secrets.token_hex(16))
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": master_hdr})
    assert st == "200 OK"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
    live_srv = WebPortalServer(callbacks=cb, host="127.0.0.1", port=free_port, auth=auth)
    await live_srv.start()
    try:
        # Unauthenticated SSE rejected
        r, w = await asyncio.open_connection("127.0.0.1", free_port)
        w.write(b"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        await w.drain()
        first_line = await asyncio.wait_for(r.readline(), timeout=3.0)
        assert b"401 Unauthorized" in first_line
        w.close()
        await w.wait_closed()

        # Signed master-key SSE accepted
        sse_hdr = build_hmac_header(key1, "GET", "/api/events", int(now_wall[0]), secrets.token_hex(16))
        r, w = await asyncio.open_connection("127.0.0.1", free_port)
        w.write(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: {sse_hdr}\r\n\r\n".encode())
        await w.drain()
        first_line = await asyncio.wait_for(r.readline(), timeout=3.0)
        assert b"200 OK" in first_line
        w.close()
        await w.wait_closed()

        # Replaying the exact same SSE Authorization header rejected
        r, w = await asyncio.open_connection("127.0.0.1", free_port)
        w.write(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: {sse_hdr}\r\n\r\n".encode())
        await w.drain()
        first_line = await asyncio.wait_for(r.readline(), timeout=3.0)
        assert b"401 Unauthorized" in first_line
        w.close()
        await w.wait_closed()
    finally:
        await live_srv.stop()

    # 6. Challenge-response login + single-use challenge + brute-force lockout
    for _ in range(5):
        _, _, ch_raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
        ch = json.loads(ch_raw.decode())["challenge"]
        st, _, _ = await srv._dispatch(
            "POST",
            "/api/auth/login",
            json.dumps({"challenge": ch, "client_nonce": secrets.token_hex(16), "proof": "0" * 64}).encode(),
            client_ip="10.0.0.9",
        )
        assert st == "401 Unauthorized"

    _, _, ch_raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
    ch_locked = json.loads(ch_raw.decode())["challenge"]
    cn_locked = secrets.token_hex(16)
    st, _, _ = await srv._dispatch(
        "POST",
        "/api/auth/login",
        json.dumps(
            {
                "challenge": ch_locked,
                "client_nonce": cn_locked,
                "proof": compute_login_proof(key1, ch_locked, cn_locked),
            }
        ).encode(),
        client_ip="10.0.0.9",
    )
    assert st == "429 Too Many Requests"

    now_mono[0] += 61.0
    _, _, ch_raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
    ch_ok = json.loads(ch_raw.decode())["challenge"]
    cn_ok = secrets.token_hex(16)
    login_body = json.dumps(
        {
            "challenge": ch_ok,
            "client_nonce": cn_ok,
            "proof": compute_login_proof(key1, ch_ok, cn_ok),
        }
    ).encode()
    st, _, raw, login_hdrs = await srv._dispatch_full(
        "POST", "/api/auth/login", login_body, client_ip="10.0.0.9"
    )
    assert st == "200 OK"
    assert any("Set-Cookie: bookoo_session=" in h for h in login_hdrs)
    login_sid = json.loads(raw.decode())["sid"]
    login_sess_key = derive_session_key(key1, login_sid, ch_ok, cn_ok)
    # Replaying the exact same login payload fails (single-use challenge consumed)
    st, _, _ = await srv._dispatch("POST", "/api/auth/login", login_body, client_ip="10.0.0.9")
    assert st == "401 Unauthorized"

    # 7. Rotating password requires bound challenge-response proof and invalidates old sessions
    salt2 = secrets.token_hex(16)
    key2 = derive_pbkdf2("new-pass-2", bytes.fromhex(salt2), 10_000)
    _, _, ch_raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
    ch_rot = json.loads(ch_raw.decode())["challenge"]
    cn_rot = secrets.token_hex(16)
    # Tampering new_digest with proof computed for a different digest fails with 403
    bad_rot_body = json.dumps(
        {
            "challenge": ch_rot,
            "client_nonce": cn_rot,
            "current_proof": compute_password_change_proof(key1, ch_rot, cn_rot, salt2, "f" * 64),
            "new_salt": salt2,
            "new_digest": key2.hex(),
            "new_iterations": 10_000,
        }
    ).encode()
    rot_hdr = build_hmac_header(
        login_sess_key, "POST", "/api/auth/password", int(now_wall[0]), secrets.token_hex(16), bad_rot_body, sid=login_sid
    )
    st, _, _ = await srv._dispatch("POST", "/api/auth/password", bad_rot_body, headers={"authorization": rot_hdr})
    assert st == "403 Forbidden"

    _, _, ch_raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
    ch_rot2 = json.loads(ch_raw.decode())["challenge"]
    cn_rot2 = secrets.token_hex(16)
    good_rot_body = json.dumps(
        {
            "challenge": ch_rot2,
            "client_nonce": cn_rot2,
            "current_proof": compute_password_change_proof(key1, ch_rot2, cn_rot2, salt2, key2.hex()),
            "new_salt": salt2,
            "new_digest": key2.hex(),
            "new_iterations": 10_000,
        }
    ).encode()
    rot_hdr2 = build_hmac_header(
        login_sess_key, "POST", "/api/auth/password", int(now_wall[0]), secrets.token_hex(16), good_rot_body, sid=login_sid
    )
    st, _, raw, _ = await srv._dispatch_full(
        "POST", "/api/auth/password", good_rot_body, headers={"authorization": rot_hdr2}
    )
    assert st == "200 OK"
    sid2 = json.loads(raw.decode())["sid"]
    sess_key2 = derive_session_key(key2, sid2, ch_rot2, cn_rot2)

    # Old session key & old master key are now invalidated
    old_hdr = build_hmac_header(
        login_sess_key, "GET", "/api/status", int(now_wall[0]), secrets.token_hex(16), b"", sid=login_sid
    )
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": old_hdr})
    assert st == "401 Unauthorized"
    # New session key works
    new_hdr = build_hmac_header(
        sess_key2, "GET", "/api/status", int(now_wall[0]), secrets.token_hex(16), b"", sid=sid2
    )
    st, _, _ = await srv._dispatch("GET", "/api/status", b"", headers={"authorization": new_hdr})
    assert st == "200 OK"

    # 8. Removing password requires valid current_proof, wipes auth.json, re-opens LAN
    _, _, ch_raw = await srv._dispatch("GET", "/api/auth/challenge", b"")
    ch_rm = json.loads(ch_raw.decode())["challenge"]
    cn_rm = secrets.token_hex(16)
    rm_body = json.dumps(
        {
            "remove": True,
            "challenge": ch_rm,
            "client_nonce": cn_rm,
            "current_proof": compute_password_remove_proof(key2, ch_rm, cn_rm),
        }
    ).encode()
    rm_hdr = build_hmac_header(
        sess_key2, "POST", "/api/auth/password", int(now_wall[0]), secrets.token_hex(16), rm_body, sid=sid2
    )
    st, _, _ = await srv._dispatch("POST", "/api/auth/password", rm_body, headers={"authorization": rm_hdr})
    assert st == "200 OK"
    assert auth.is_enabled is False
    assert not auth.auth_file.exists()
    st, _, _ = await srv._dispatch("GET", "/api/status", b"")
    assert st == "200 OK"


def test_hacs_hmac_client_interoperates_with_portal_auth(tmp_path) -> None:
    import importlib.util
    import secrets
    import sys
    import types
    from pathlib import Path
    from bookoo_lm_pi.portal_auth import PortalAuthManager, derive_pbkdf2

    # Load custom_components/bookoo_lm_pi/auth.py directly without needing homeassistant installed
    auth_path = Path(__file__).resolve().parents[1] / "custom_components" / "bookoo_lm_pi" / "auth.py"
    pkg_name = "_test_bookoo_cc"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(auth_path.parent)]
    const_mod = types.ModuleType(f"{pkg_name}.const")
    const_mod.AUTH_CHALLENGE_PATH = "/api/auth/challenge"
    const_mod.HTTP_TIMEOUT_SECONDS = 10
    aiohttp_stub = types.ModuleType("aiohttp")
    aiohttp_stub.ClientSession = object
    aiohttp_stub.ClientTimeout = object
    sys.modules[pkg_name] = pkg
    sys.modules[f"{pkg_name}.const"] = const_mod
    orig_aiohttp = sys.modules.get("aiohttp")
    if orig_aiohttp is None:
        sys.modules["aiohttp"] = aiohttp_stub
    try:
        spec = importlib.util.spec_from_file_location(f"{pkg_name}.auth", auth_path)
        assert spec and spec.loader
        cc_auth = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cc_auth)
    finally:
        sys.modules.pop(pkg_name, None)
        sys.modules.pop(f"{pkg_name}.const", None)
        if orig_aiohttp is None:
            sys.modules.pop("aiohttp", None)

    now_wall = 1_798_185_500.0
    mgr = PortalAuthManager(state_dir=tmp_path, wall_clock=lambda: now_wall, iterations=10_000)
    salt_hex = secrets.token_hex(16)
    digest = derive_pbkdf2("latte-pass", bytes.fromhex(salt_hex), 10_000)
    mgr.set_verifier(salt_hex, digest.hex(), 10_000, secrets.token_hex(16))

    key = cc_auth.derive_master_key("latte-pass", salt_hex, 10_000)
    assert key == digest
    body = b'{"ble_debug":true}'
    hdr = cc_auth.build_bookoo_hmac_header(key, "POST", "/api/config", body, ts=int(now_wall))
    assert mgr.verify_hmac_request("POST", "/api/config", body, {"authorization": hdr}) is True
    # Replay rejected
    assert mgr.verify_hmac_request("POST", "/api/config", body, {"authorization": hdr}) is False


def test_pure_js_auth_crypto_matches_python_pbkdf2_and_hmac(tmp_path) -> None:
    import json
    import secrets
    import shutil
    import subprocess
    from bookoo_lm_pi.portal_auth import (
        PortalAuthManager,
        compute_login_proof,
        derive_pbkdf2,
        derive_session_key,
    )
    from bookoo_lm_pi.web_server import _JS_AUTH_CRYPTO

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed locally; verified in GitHub Actions CI")

    salt_hex = "0123456789abcdef0123456789abcdef"
    pw_short = "espresso-test-123!"
    pw_long = "L" * 80  # > 64 bytes exercises HMAC key pre-hashing branch
    challenge = "fedcba9876543210fedcba9876543210"
    client_nonce = "11223344556677889900aabbccddeeff"
    now_wall = 1_798_186_000
    body_str = '{"ble_debug":true}'

    script = f"""
const vm = require("vm");
globalThis.window = {{ isSecureContext: false }};
const store = new Map();
globalThis.localStorage = {{
  getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k)
}};
{_JS_AUTH_CRYPTO}
(async () => {{
  const kShort = await BK_AUTH.pbkdf2Hex({json.dumps(pw_short)}, {json.dumps(salt_hex)}, 10000);
  const kLong = await BK_AUTH.pbkdf2Hex({json.dumps(pw_long)}, {json.dumps(salt_hex)}, 1000);
  const proof = BK_AUTH.hmacHex(kShort, `login\\n{challenge}\\n{client_nonce}`);
  const sid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
  const sessKey = BK_AUTH.hmacHex(kShort, `session\\n${{sid}}\\n{challenge}\\n{client_nonce}`);
  const offset = {now_wall} - Math.floor(Date.now() / 1000);
  const hdr = BK_AUTH.buildHeader({{ sid, key: sessKey, offset }}, "POST", "/api/config?x=1", {json.dumps(body_str)});
  // Also exercise pure browser <script> semantics (no CommonJS module/exports, global window.sha256)
  const sandbox = {{
    TextEncoder, Uint8Array, Uint32Array, Int32Array, Math, Number, String, JSON, Date, Error,
    crypto: globalThis.crypto
  }};
  sandbox.window = sandbox;
  sandbox.window.isSecureContext = false;
  vm.runInNewContext({json.dumps(_JS_AUTH_CRYPTO)} + "\\nthis._BK_AUTH = BK_AUTH;", sandbox);
  const kBrowser = await sandbox._BK_AUTH.pbkdf2Hex({json.dumps(pw_short)}, {json.dumps(salt_hex)}, 10000);
  const browserProof = sandbox._BK_AUTH.hmacHex(kBrowser, `login\\n{challenge}\\n{client_nonce}`);
  console.log(JSON.stringify({{ kShort, kLong, proof, sessKey, hdr, kBrowser, browserProof }}));
}})();
"""
    res = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, f"node failed (rc={res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    out = json.loads(res.stdout.strip())

    py_short = derive_pbkdf2(pw_short, bytes.fromhex(salt_hex), 10_000)
    py_long = derive_pbkdf2(pw_long, bytes.fromhex(salt_hex), 1_000)
    assert out["kShort"] == py_short.hex()
    assert out["kLong"] == py_long.hex()
    assert out["kBrowser"] == py_short.hex()
    assert out["proof"] == compute_login_proof(py_short, challenge, client_nonce)
    assert out["browserProof"] == out["proof"]
    py_sess = derive_session_key(py_short, "a" * 32, challenge, client_nonce)
    assert out["sessKey"] == py_sess.hex()

    # Verify JS-built Bookoo-HMAC header passes server verification & replay check
    mgr = PortalAuthManager(state_dir=tmp_path, wall_clock=lambda: float(now_wall), iterations=10_000)
    mgr.set_verifier(salt_hex, py_short.hex(), 10_000, secrets.token_hex(16))
    mgr._sessions["a" * 32] = (mgr._clock() + 3600, py_sess)
    assert mgr.verify_hmac_request("POST", "/api/config?x=1", body_str.encode("utf-8"), {"authorization": out["hdr"]}) is True
    assert mgr.verify_hmac_request("POST", "/api/config?x=1", body_str.encode("utf-8"), {"authorization": out["hdr"]}) is False
