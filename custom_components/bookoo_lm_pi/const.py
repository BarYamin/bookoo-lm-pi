"""Constants for the BOOKOO LM Bridge Home Assistant integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "bookoo_lm_pi"
DEFAULT_HOST = "http://bookoo-bridge.local"

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
]

STATUS_PATH = "/api/status"
EVENTS_PATH = "/api/events"

HTTP_TIMEOUT_SECONDS = 10
SSE_SOCK_READ_TIMEOUT_SECONDS = 45
SSE_RECONNECT_MIN_SECONDS = 2
SSE_RECONNECT_MAX_SECONDS = 30
FALLBACK_POLL_SECONDS = 2
SSE_RETRY_AFTER_404_SECONDS = 300
