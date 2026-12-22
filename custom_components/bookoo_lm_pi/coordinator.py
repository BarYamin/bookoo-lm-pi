"""Local-push SSE coordinator for the BOOKOO LM Bridge integration."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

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
    ) -> None:
        self.base_url = normalize_base_url(host)
        self._entry = entry
        self._session = async_get_clientsession(hass, family=socket.AF_INET)
        self._sse_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._curve_shot_id: str | None = None
        self.last_shot_curve: list[list[float]] = []
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=None,
            config_entry=entry,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetches a single snapshot from GET /api/status (initial refresh & fallback)."""
        url = f"{self.base_url}{STATUS_PATH}"
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
        try:
            async with self._session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    raise UpdateFailed(f"HTTP {resp.status} from {url}")
                data = await resp.json()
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
                async with self._session.get(url, timeout=timeout) as resp:
                    if resp.status == 200:
                        payload = await resp.json()
                        shots = payload.get("shots") if isinstance(payload, dict) else None
                        if isinstance(shots, list) and shots and isinstance(shots[0], dict):
                            curve = shots[0].get("curve")
                            if isinstance(curve, list):
                                self.last_shot_curve = curve
                                self._curve_shot_id = sid
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError):
                pass
        if self.last_shot_curve and self._curve_shot_id == sid:
            shot["curve"] = self.last_shot_curve

    async def async_post(
        self,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Sends a POST command to the bridge REST API and refreshes telemetry."""
        url = f"{self.base_url}{path}"
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
        try:
            async with self._session.post(url, json=payload, timeout=timeout) as resp:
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
            async with self._session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    return None
                return await resp.read()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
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

    async def _sse_loop(self) -> None:
        """Maintains a persistent SSE connection to GET /api/events."""
        events_url = f"{self.base_url}{EVENTS_PATH}"
        backoff = SSE_RECONNECT_MIN_SECONDS
        timeout = aiohttp.ClientTimeout(
            total=None,
            connect=HTTP_TIMEOUT_SECONDS,
            sock_connect=HTTP_TIMEOUT_SECONDS,
            sock_read=SSE_SOCK_READ_TIMEOUT_SECONDS,
        )

        while not self._stopping:
            resp: aiohttp.ClientResponse | None = None
            try:
                async with asyncio.timeout(HTTP_TIMEOUT_SECONDS):
                    resp = await self._session.get(
                        events_url,
                        timeout=timeout,
                        headers={"Accept": "text/event-stream", "Connection": "close"},
                    )
                if resp.status == 404:
                    _LOGGER.info(
                        "Bridge at %s does not expose %s yet; falling back to %ds polling",
                        self.base_url,
                        EVENTS_PATH,
                        FALLBACK_POLL_SECONDS,
                    )
                    resp.close()
                    resp = None
                    await self._poll_fallback_until(
                        time.monotonic() + SSE_RETRY_AFTER_404_SECONDS
                    )
                    continue

                if resp.status != 200:
                    raise aiohttp.ClientError(f"HTTP {resp.status} from {events_url}")

                backoff = SSE_RECONNECT_MIN_SECONDS
                _LOGGER.info("Connected to BOOKOO LM Bridge SSE stream at %s", events_url)

                while not self._stopping:
                    async with asyncio.timeout(SSE_SOCK_READ_TIMEOUT_SECONDS):
                        raw_line = await resp.content.readline()
                    if not raw_line:
                        break
                    payload = parse_sse_data_line(raw_line)
                    if payload is not None:
                        await self._async_attach_shot_curve(payload)
                        self.async_set_updated_data(payload)

                if not self._stopping:
                    raise aiohttp.ClientError("SSE stream closed by bridge")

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
                if resp is not None:
                    resp.close()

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
