"""Local-push SSE coordinator for the BOOKOO LM Bridge integration."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from typing import Any
from urllib.parse import urlparse

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .auth import BookooHmacClient
from .const import (
    DOMAIN,
    EVENTS_PATH,
    FALLBACK_POLL_SECONDS,
    HTTP_TIMEOUT_SECONDS,
    SHOTS_PATH,
    SSE_RECONNECT_MAX_SECONDS,
    SSE_RECONNECT_MIN_SECONDS,
    SSE_RETRY_AFTER_404_SECONDS,
    SSE_SOCK_READ_TIMEOUT_SECONDS,
    STATUS_PATH,
)
from .sse_parser import normalize_base_url, parse_sse_data_line

_LOGGER = logging.getLogger(__name__)


class BookooLmPiCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Streams real-time bridge telemetry via SSE with automatic reconnect and /api/status fallback."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        host: str,
        access_token: str | None = None,
    ) -> None:
        self.base_url = normalize_base_url(host)
        self._access_token = (access_token or "").strip() or None
        self._hmac = BookooHmacClient(self.base_url, self._access_token)
        self._entry = entry
        self._session = async_get_clientsession(hass, family=socket.AF_INET)
        self._sse_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._last_ipv4: str | None = None
        self._curve_shot_id: str | None = None
        self.last_shot_curve: list[list[float]] = []
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=None,
            config_entry=entry,
        )

    async def _async_signed_headers(
        self,
        method: str,
        raw_path: str,
        body: bytes = b"",
        *,
        force_refresh: bool = False,
    ) -> dict[str, str]:
        if not self._hmac.has_password:
            return {}
        await self._hmac.async_ensure_key(self._session, force_refresh=force_refresh)
        return self._hmac.build_headers(method, raw_path, body)

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetches a single snapshot from GET /api/status (initial refresh & fallback)."""
        url = f"{self.base_url}{STATUS_PATH}"
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
        try:
            for attempt in range(2):
                headers = await self._async_signed_headers(
                    "GET", STATUS_PATH, force_refresh=(attempt == 1)
                )
                async with self._session.get(url, headers=headers or None, timeout=timeout) as resp:
                    if resp.status == 401:
                        if attempt == 0 and self._hmac.has_password:
                            continue
                        raise ConfigEntryAuthFailed(
                            "BOOKOO LM Bridge requires a Portal Password; reconfigure the integration."
                        )
                    if resp.status != 200:
                        raise UpdateFailed(f"HTTP {resp.status} from {url}")
                    data = await resp.json()
                    break
        except ConfigEntryAuthFailed:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise UpdateFailed(f"Cannot reach BOOKOO LM Bridge at {url}: {exc}") from exc

        if not isinstance(data, dict) or "bookoo" not in data or "mini" not in data:
            raise UpdateFailed("Unexpected payload from BOOKOO LM Bridge /api/status")
        await self._async_attach_shot_curve(data)
        return data

    async def _async_attach_shot_curve(self, data: dict[str, Any]) -> None:
        """Fetches & caches the latest shot's [t, g, flow] curve only when last_shot.id changes."""
        shot = data.get("last_shot")
        if not isinstance(shot, dict) or not shot.get("id"):
            self._curve_shot_id = None
            self.last_shot_curve = []
            return
        sid = str(shot["id"])
        if sid != self._curve_shot_id:
            url = f"{self.base_url}{SHOTS_PATH}"
            timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
            try:
                for attempt in range(2):
                    headers = await self._async_signed_headers(
                        "GET", SHOTS_PATH, force_refresh=(attempt == 1)
                    )
                    async with self._session.get(url, headers=headers or None, timeout=timeout) as resp:
                        if resp.status == 401 and attempt == 0 and self._hmac.has_password:
                            continue
                        if resp.status == 200:
                            payload = await resp.json()
                            shots = payload.get("shots") if isinstance(payload, dict) else None
                            if isinstance(shots, list) and shots and isinstance(shots[0], dict):
                                curve = shots[0].get("curve")
                                if isinstance(curve, list):
                                    self.last_shot_curve = curve
                                    self._curve_shot_id = sid
                        break
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError):
                pass
        if self.last_shot_curve and self._curve_shot_id == sid:
            shot["curve"] = self.last_shot_curve

    async def async_post(
        self,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Sends a signed POST command to the bridge REST API and refreshes telemetry."""
        url = f"{self.base_url}{path}"
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
        body_bytes = (
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
            if payload is not None
            else b""
        )
        try:
            for attempt in range(2):
                headers = await self._async_signed_headers(
                    "POST", path, body_bytes, force_refresh=(attempt == 1)
                )
                if payload is not None:
                    headers["Content-Type"] = "application/json"
                async with self._session.post(
                    url, data=body_bytes or None, headers=headers or None, timeout=timeout
                ) as resp:
                    if resp.status == 401 and attempt == 0 and self._hmac.has_password:
                        continue
                    body: dict[str, Any] = {}
                    try:
                        raw = await resp.json()
                        if isinstance(raw, dict):
                            body = raw
                    except ValueError:
                        pass
                    if resp.status != 200:
                        err = body.get("error") or f"HTTP {resp.status}"
                        raise HomeAssistantError(f"BOOKOO LM Bridge rejected {path}: {err}")
                    break
        except HomeAssistantError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise HomeAssistantError(f"Cannot reach BOOKOO LM Bridge at {url}: {exc}") from exc

        try:
            fresh = await self._async_update_data()
            self.async_set_updated_data(fresh)
        except UpdateFailed:
            pass
        return body

    async def async_fetch_bytes(self, path: str) -> bytes | None:
        """Fetches raw bytes (e.g., SVG shot curve) from the bridge REST API."""
        url = f"{self.base_url}{path}"
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
        try:
            for attempt in range(2):
                headers = await self._async_signed_headers(
                    "GET", path, force_refresh=(attempt == 1)
                )
                async with self._session.get(url, headers=headers or None, timeout=timeout) as resp:
                    if resp.status == 401 and attempt == 0 and self._hmac.has_password:
                        continue
                    if resp.status != 200:
                        return None
                    return await resp.read()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            return None
        return None

    def start_sse(self) -> None:
        """Starts the persistent background SSE listener task."""
        if self._sse_task is not None and not self._sse_task.done():
            return
        self._stopping = False
        _LOGGER.info("Starting BOOKOO LM Bridge SSE task for %s%s", self.base_url, EVENTS_PATH)
        self._sse_task = self._entry.async_create_background_task(
            self.hass,
            self._sse_loop(),
            name=f"{DOMAIN}_sse_{self._entry.entry_id}",
        )

    def stop_sse(self) -> None:
        """Stops the background SSE listener cleanly."""
        self._stopping = True
        if self._sse_task is not None and not self._sse_task.done():
            self._sse_task.cancel()
        self._sse_task = None

    def _mark_unavailable(self, err: Exception) -> None:
        if hasattr(self, "async_set_update_error"):
            self.async_set_update_error(err)
        else:
            self.last_update_success = False
            self.async_update_listeners()

    async def _poll_fallback_until(self, deadline: float) -> None:
        """Polls /api/status when talking to an older bridge without /api/events."""
        while not self._stopping and time.monotonic() < deadline:
            try:
                data = await self._async_update_data()
                self.async_set_updated_data(data)
            except UpdateFailed as exc:
                self._mark_unavailable(exc)
            await asyncio.sleep(FALLBACK_POLL_SECONDS)

    async def _open_sse_connection(
        self,
        host: str,
        port: int,
        use_ssl: bool,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Opens an IPv4 TCP/TLS socket to the bridge, falling back to cached IPv4 if mDNS blips."""
        kwargs: dict[str, Any] = {"family": socket.AF_INET, "limit": 262144}
        if use_ssl:
            kwargs["ssl"] = True
        try:
            reader, writer = await asyncio.open_connection(host, port, **kwargs)
        except OSError:
            if not self._last_ipv4 or self._last_ipv4 == host:
                raise
            _LOGGER.debug(
                "mDNS lookup failed for %s; falling back to cached IPv4 %s",
                host,
                self._last_ipv4,
            )
            if use_ssl:
                kwargs["server_hostname"] = host
            reader, writer = await asyncio.open_connection(self._last_ipv4, port, **kwargs)
        peer = writer.get_extra_info("peername")
        if isinstance(peer, tuple) and peer and isinstance(peer[0], str):
            self._last_ipv4 = peer[0]
        return reader, writer

    async def _sse_loop(self) -> None:
        """Maintains a persistent SSE connection to GET /api/events via stdlib asyncio."""
        events_url = f"{self.base_url}{EVENTS_PATH}"
        parsed = urlparse(events_url)
        use_ssl = parsed.scheme == "https"
        host = parsed.hostname or "bookoo-bridge.local"
        port = parsed.port or (443 if use_ssl else 80)
        path = parsed.path or EVENTS_PATH
        if parsed.query:
            path = f"{path}?{parsed.query}"
        host_header = parsed.netloc or host

        backoff = SSE_RECONNECT_MIN_SECONDS
        auth_refreshed = False

        while not self._stopping:
            writer: asyncio.StreamWriter | None = None
            try:
                auth_hdrs = await self._async_signed_headers(
                    "GET", path, force_refresh=auth_refreshed
                )
                auth_line = (
                    f"Authorization: {auth_hdrs['Authorization']}\r\n"
                    if "Authorization" in auth_hdrs
                    else ""
                )
                req_bytes = (
                    f"GET {path} HTTP/1.1\r\n"
                    f"Host: {host_header}\r\n"
                    f"Accept: text/event-stream\r\n"
                    f"Cache-Control: no-cache\r\n"
                    f"{auth_line}"
                    f"Connection: close\r\n"
                    f"\r\n"
                ).encode("utf-8")

                async with asyncio.timeout(HTTP_TIMEOUT_SECONDS):
                    reader, writer = await self._open_sse_connection(host, port, use_ssl)
                    writer.write(req_bytes)
                    await writer.drain()
                    status_raw = await reader.readline()
                    if not status_raw:
                        raise ConnectionError("Empty HTTP status line from SSE endpoint")
                    status_line = status_raw.decode("iso-8859-1", errors="replace").strip()
                    parts = status_line.split(" ", 2)
                    status_code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
                    while True:
                        hdr = await reader.readline()
                        if not hdr or hdr in (b"\r\n", b"\n"):
                            break

                if status_code == 401:
                    writer.close()
                    writer = None
                    if self._hmac.has_password and not auth_refreshed:
                        auth_refreshed = True
                        continue
                    _LOGGER.warning(
                        "BOOKOO LM Bridge SSE returned HTTP 401 — triggering reauth flow"
                    )
                    self._entry.async_start_reauth(self.hass)
                    return

                auth_refreshed = False

                if status_code == 404:
                    _LOGGER.info(
                        "Bridge at %s does not expose %s yet; falling back to %ds polling",
                        self.base_url,
                        EVENTS_PATH,
                        FALLBACK_POLL_SECONDS,
                    )
                    writer.close()
                    writer = None
                    await self._poll_fallback_until(
                        time.monotonic() + SSE_RETRY_AFTER_404_SECONDS
                    )
                    continue

                if status_code != 200:
                    raise ConnectionError(f"HTTP {status_code} ({status_line}) from {events_url}")

                backoff = SSE_RECONNECT_MIN_SECONDS
                _LOGGER.info("Connected to BOOKOO LM Bridge SSE stream at %s", events_url)

                while not self._stopping:
                    async with asyncio.timeout(SSE_SOCK_READ_TIMEOUT_SECONDS):
                        raw_line = await reader.readline()
                    if not raw_line:
                        break
                    payload = parse_sse_data_line(raw_line)
                    if payload is not None:
                        await self._async_attach_shot_curve(payload)
                        self.async_set_updated_data(payload)

                if not self._stopping:
                    raise ConnectionError("SSE stream closed by bridge")

            except asyncio.CancelledError:
                _LOGGER.debug("BOOKOO LM Bridge SSE task cancelled")
                return
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                if self._stopping:
                    return
                _LOGGER.warning(
                    "BOOKOO LM Bridge SSE disconnected (%s: %s); reconnecting in %ds",
                    type(exc).__name__,
                    exc,
                    backoff,
                )
                self._mark_unavailable(exc)
                await asyncio.sleep(backoff)
                backoff = min(SSE_RECONNECT_MAX_SECONDS, backoff * 2)
            except Exception as exc:
                if self._stopping:
                    return
                _LOGGER.warning(
                    "Unexpected BOOKOO LM Bridge SSE error (%s): %s",
                    type(exc).__name__,
                    exc,
                )
                self._mark_unavailable(exc)
                await asyncio.sleep(backoff)
                backoff = min(SSE_RECONNECT_MAX_SECONDS, backoff * 2)
            finally:
                if writer is not None:
                    try:
                        writer.close()
                    except Exception:
                        pass

    @property
    def static_mac(self) -> str | None:
        mini = (self.data or {}).get("mini") or {}
        mac = mini.get("static_mac")
        return str(mac).strip().upper() if mac else None

    @property
    def device_info(self) -> DeviceInfo:
        data = self.data or {}
        mini = data.get("mini") or {}
        mac = self.static_mac
        adv_name = str(mini.get("advertise_name") or "LMZ-BOOKOO")
        version = str(data.get("version") or "")
        identifier = mac or self._entry.entry_id
        connections = {(CONNECTION_BLUETOOTH, mac)} if mac else set()

        return DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            connections=connections,
            name=f"BOOKOO LM Bridge ({adv_name})",
            manufacturer="BOOKOO / La Marzocco Bridge",
            model="Raspberry Pi Zero 2 W",
            sw_version=version or None,
            configuration_url=self.base_url,
        )
