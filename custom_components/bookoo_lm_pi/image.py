"""Image platform for the BOOKOO LM Bridge integration (Last Shot extraction SVG)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.image import ImageEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import BookooLmPiConfigEntry
from .const import SHOT_CURVE_SVG_PATH
from .coordinator import BookooLmPiCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BookooLmPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Last Shot extraction curve image entity."""
    coordinator = entry.runtime_data
    async_add_entities([BookooLmPiShotCurveImage(hass, coordinator, entry)])


class BookooLmPiShotCurveImage(CoordinatorEntity[BookooLmPiCoordinator], ImageEntity):
    """Live-updating SVG extraction curve for the most recent espresso shot."""

    _attr_has_entity_name = True
    _attr_name = "Last shot curve"
    _attr_icon = "mdi:chart-areaspline"
    _attr_content_type = "image/svg+xml"

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: BookooLmPiCoordinator,
        entry: BookooLmPiConfigEntry,
    ) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        ImageEntity.__init__(self, hass)
        uid_prefix = coordinator.static_mac or entry.entry_id
        self._attr_unique_id = f"{uid_prefix}_last_shot_curve"
        self._last_shot_id: str | None = self._current_shot_id()
        self._attr_image_last_updated = dt_util.utcnow()

    def _current_shot_id(self) -> str | None:
        data = self.coordinator.data or {}
        shot = data.get("last_shot")
        if isinstance(shot, dict) and shot.get("id"):
            return str(shot["id"])
        return None

    @property
    def device_info(self):
        return self.coordinator.device_info

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        data = self.coordinator.data or {}
        shot = data.get("last_shot")
        if not isinstance(shot, dict):
            return None
        return {
            "started_at": shot.get("started_at"),
            "final_weight_g": shot.get("final_weight_g"),
            "extraction_time_s": shot.get("extraction_time_s"),
            "dial_in_label": shot.get("dial_in_label"),
            "brew_mode": shot.get("brew_mode"),
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        new_id = self._current_shot_id()
        if new_id != self._last_shot_id:
            self._last_shot_id = new_id
            self._attr_image_last_updated = dt_util.utcnow()
        super()._handle_coordinator_update()

    async def async_image(self) -> bytes | None:
        """Fetches the latest shot extraction SVG from the Pi bridge."""
        return await self.coordinator.async_fetch_bytes(SHOT_CURVE_SVG_PATH)
