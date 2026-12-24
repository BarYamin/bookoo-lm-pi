"""Native local-push Home Assistant integration for BOOKOO LM Bridge."""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant

from .const import CARD_JS_VERSION, CONF_ACCESS_TOKEN, DEFAULT_HOST, DOMAIN, PLATFORMS
from .coordinator import BookooLmPiCoordinator

_LOGGER = logging.getLogger(__name__)

BookooLmPiConfigEntry = ConfigEntry[BookooLmPiCoordinator]


async def _async_register_frontend_card(hass: HomeAssistant) -> None:
    """Serves and auto-registers the interactive bookoo-shot-card Lovelace JS module."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get("card_registered"):
        return
    card_path = Path(__file__).parent / "www" / "bookoo-shot-card.js"
    if not card_path.exists():
        return
    static_url = f"/{DOMAIN}/bookoo-shot-card.js"
    try:
        from homeassistant.components.frontend import add_extra_js_url
        from homeassistant.components.http import StaticPathConfig

        await hass.http.async_register_static_paths(
            [StaticPathConfig(static_url, str(card_path), cache_headers=False)]
        )
        add_extra_js_url(hass, f"{static_url}?v={CARD_JS_VERSION}")
        domain_data["card_registered"] = True
        _LOGGER.debug("Registered interactive Lovelace card at %s", static_url)
    except Exception as exc:
        _LOGGER.debug("Skipping bookoo-shot-card frontend registration: %s", exc)


async def async_setup_entry(hass: HomeAssistant, entry: BookooLmPiConfigEntry) -> bool:
    """Set up BOOKOO LM Bridge from a config entry."""
    await _async_register_frontend_card(hass)
    host = str(entry.data.get(CONF_HOST) or DEFAULT_HOST)
    access_token = str(entry.data.get(CONF_ACCESS_TOKEN) or "").strip() or None
    coordinator = BookooLmPiCoordinator(hass, entry, host, access_token=access_token)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    coordinator.start_sse()

    def _on_ha_stop(_event: Event) -> None:
        coordinator.stop_sse()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_ha_stop))
    entry.async_on_unload(coordinator.stop_sse)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BookooLmPiConfigEntry) -> bool:
    """Unload a BOOKOO LM Bridge config entry."""
    coordinator = entry.runtime_data
    coordinator.stop_sse()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
