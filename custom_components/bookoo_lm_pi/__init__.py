"""Native local-push Home Assistant integration for BOOKOO LM Bridge."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant

from .const import DEFAULT_HOST, PLATFORMS
from .coordinator import BookooLmPiCoordinator

BookooLmPiConfigEntry = ConfigEntry[BookooLmPiCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: BookooLmPiConfigEntry) -> bool:
    """Set up BOOKOO LM Bridge from a config entry."""
    host = str(entry.data.get(CONF_HOST) or DEFAULT_HOST)
    coordinator = BookooLmPiCoordinator(hass, entry, host)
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
