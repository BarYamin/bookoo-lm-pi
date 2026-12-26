"""Select entities for BOOKOO LM Bridge scale controls."""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import BookooLmPiConfigEntry
from .const import BOOKOO_MODE_SWITCH_PATH
from .coordinator import BookooLmPiCoordinator

_MINI_OPTIONS: dict[int, str] = {0: "Weight", 1: "Timing", 2: "Auto"}
_ULTRA_OPTIONS: dict[int, str] = {0: "Weight", 1: "Timing", 2: "Ratio", 3: "Auto"}


def _bookoo(data: dict[str, Any] | None) -> dict[str, Any]:
    val = (data or {}).get("bookoo")
    return val if isinstance(val, dict) else {}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BookooLmPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BOOKOO LM Bridge select entities."""
    coordinator = entry.runtime_data
    async_add_entities([BookooScaleModeSelect(coordinator, entry)])


class BookooScaleModeSelect(CoordinatorEntity[BookooLmPiCoordinator], SelectEntity):
    """Selects the active BOOKOO scale operating mode (0x0C)."""

    _attr_has_entity_name = True
    _attr_name = "Scale mode control"
    _attr_icon = "mdi:tune-variant"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator)
        uid_prefix = coordinator.static_mac or entry.entry_id
        self._attr_unique_id = f"{uid_prefix}_bookoo_scale_mode_select"

    @property
    def device_info(self):
        return self.coordinator.device_info

    def _option_map(self) -> dict[int, str]:
        return _ULTRA_OPTIONS if _bookoo(self.coordinator.data).get("model") == "ultra" else _MINI_OPTIONS

    @property
    def options(self) -> list[str]:
        return list(self._option_map().values())

    @property
    def available(self) -> bool:
        b = _bookoo(self.coordinator.data)
        caps = b.get("capabilities")
        if isinstance(caps, dict) and not caps.get("modes", True):
            return False
        return super().available and bool(b.get("connected")) and b.get("current_mode") is not None

    @property
    def current_option(self) -> str | None:
        raw = _bookoo(self.coordinator.data).get("current_mode")
        if raw is None:
            return None
        try:
            return self._option_map().get(int(raw))
        except (TypeError, ValueError):
            return None

    async def async_select_option(self, option: str) -> None:
        for code, label in self._option_map().items():
            if label == option:
                await self.coordinator.async_post(BOOKOO_MODE_SWITCH_PATH, {"mode": code})
                return
