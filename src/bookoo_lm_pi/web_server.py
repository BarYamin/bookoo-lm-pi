"""Zero-dependency asyncio HTTP Web Portal for monitoring and configuring BOOKOO LM Pi."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass
from pathlib import Path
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

_STATIC_DIR = Path(__file__).resolve().parent / "static"


def _read_static(name: str) -> str:
    return (_STATIC_DIR / name).read_text(encoding="utf-8")


_JS_AUTH_CRYPTO = (
    "\nconst __BK_SHA256 = (() => { const module = { exports: {} }; const define = undefined;\n"
    + _read_static("fast-sha256.min.js").rstrip()
    + "\nreturn module.exports; })();\n"
    + _read_static("auth.js")
)

UNLOCK_HTML = _read_static("unlock.html").replace(
    "\n/* __AUTH_JS__ */\n", _JS_AUTH_CRYPTO, 1
)

_PORTAL_JS_PARTS = (
    "portal_core.js",
    "portal_charts.js",
    "portal_scale.js",
    "portal_brew.js",
    "portal_system.js",
)

PORTAL_HTML = (
    _read_static("portal.html")
    .replace("/* __PORTAL_CSS__ */\n", _read_static("portal.css"), 1)
    .replace("/* __AUTH_JS__ */\n", _JS_AUTH_CRYPTO + "\n", 1)
    .replace(
        "/* __PORTAL_JS__ */\n",
        "\n".join(_read_static(name) for name in _PORTAL_JS_PARTS),
        1,
    )
)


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
    set_bookoo_fast_startup: Optional[Callable[[bool], Awaitable[bool]]] = None
    set_bookoo_touch_guard: Optional[Callable[[bool], Awaitable[bool]]] = None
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
        self._sse_wake_events: set[asyncio.Event] = set()

    def notify_update(self) -> None:
        """Wakes active live SSE streams immediately when new scale or bridge data arrives."""
        for evt in list(self._sse_wake_events):
            evt.set()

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
        self.notify_update()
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
            name = str(req.get("name") or "Scale").strip() or "Scale"
            raw_type = req.get("scale_type")
            scale_type = str(raw_type).strip().lower() if raw_type else None
            if not address:
                return self._json_err("400 Bad Request", "address is required")
            if scale_type:
                try:
                    await self._cb.bind_bookoo(address, name, scale_type)  # type: ignore[call-arg]
                except TypeError:
                    await self._cb.bind_bookoo(address, name)
            else:
                await self._cb.bind_bookoo(address, name)
            resp: dict[str, Any] = {"ok": True, "address": address, "name": name}
            if scale_type:
                resp["scale_type"] = scale_type
            return self._json_ok(resp)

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
            if "fast_startup" in req:
                if self._cb.set_bookoo_fast_startup is None:
                    return self._json_err("501 Not Implemented", "Power-on press control unavailable")
                flag = bool(req.get("fast_startup"))
                ok = await self._cb.set_bookoo_fast_startup(flag)
                resp["fast_startup"] = flag
                resp["ok"] = resp["ok"] and ok
                applied = True
            if "touch_guard" in req:
                if self._cb.set_bookoo_touch_guard is None:
                    return self._json_err("501 Not Implemented", "Touch guard control unavailable")
                flag = bool(req.get("touch_guard"))
                ok = await self._cb.set_bookoo_touch_guard(flag)
                resp["touch_guard"] = flag
                resp["ok"] = resp["ok"] and ok
                applied = True
            if not applied:
                return self._json_err(
                    "400 Bad Request",
                    "Specify at least one of flow_smoothing, buzzer_level, standby_minutes, fast_startup, or touch_guard",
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
            bookoo.get("scale_type"),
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
            bookoo.get("fast_startup"),
            bookoo.get("touch_guard"),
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
        wake_evt = asyncio.Event()
        self._sse_writers.add(writer)
        if include_live:
            self._sse_wake_events.add(wake_evt)
        log.info("SSE client connected (%s, active=%d%s)", peer_str, len(self._sse_writers), ", live" if include_live else "")
        try:
            writer.write(header)
            await writer.drain()

            last_key: Optional[tuple[Any, ...]] = None
            last_data_sent = 0.0
            last_heartbeat_sent = time.monotonic()

            while not self._stopping and not writer.is_closing():
                wake_evt.clear()
                now = time.monotonic()
                snap = self._build_event_snapshot(include_uptime=False, include_live=include_live)
                key = self._event_change_key(snap)
                bookoo_connected = bool((snap.get("bookoo") or {}).get("connected"))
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

                if include_live:
                    timeout = 0.1 if (bookoo_connected or live_active) else 0.25
                    try:
                        await asyncio.wait_for(wake_evt.wait(), timeout=timeout)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(0.2)
            if not writer.is_closing():
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        except (asyncio.CancelledError, ConnectionError, OSError):
            pass
        finally:
            self._sse_wake_events.discard(wake_evt)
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
