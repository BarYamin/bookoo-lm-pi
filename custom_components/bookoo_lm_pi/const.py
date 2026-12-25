"""Constants for the BOOKOO LM Bridge Home Assistant integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "bookoo_lm_pi"
DEFAULT_HOST = "http://bookoo-bridge.local"
CONF_ACCESS_TOKEN = "access_token"

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.BUTTON,
    Platform.EVENT,
    Platform.IMAGE,
    Platform.UPDATE,
]

STATUS_PATH = "/api/status"
EVENTS_PATH = "/api/events"
AUTH_CHALLENGE_PATH = "/api/auth/challenge"
CONFIG_PATH = "/api/config"
SHOTS_PATH = "/api/shots"
SHOT_CURVE_SVG_PATH = "/api/shots/latest.svg"
CARD_JS_VERSION = "1.5.9"
BOOKOO_TARE_PATH = "/api/bookoo/tare"
BOOKOO_TARE_START_PATH = "/api/bookoo/tare-start"
BOOKOO_SETTINGS_PATH = "/api/bookoo/settings"
BOOKOO_SHUTDOWN_PATH = "/api/bookoo/shutdown"
BOOKOO_RELEASE_PATH = "/api/bookoo/release"
BOOKOO_RESUME_PATH = "/api/bookoo/resume"
BOOKOO_MODE_SWITCH_PATH = "/api/bookoo/mode/switch"
BOOKOO_MODE_VISIBILITY_PATH = "/api/bookoo/mode/visibility"
BOOKOO_ULTRA_PATH = "/api/bookoo/ultra"
BOOKOO_FW_CHECK_PATH = "/api/bookoo/firmware/check"

HTTP_TIMEOUT_SECONDS = 10
SSE_SOCK_READ_TIMEOUT_SECONDS = 45
SSE_RECONNECT_MIN_SECONDS = 2
SSE_RECONNECT_MAX_SECONDS = 30
FALLBACK_POLL_SECONDS = 2
SSE_RETRY_AFTER_404_SECONDS = 300
