"""Switch entities for BOOKOO LM Bridge scale controls."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import BookooLmPiConfigEntry
from .const import BOOKOO_RELEASE_PATH, BOOKOO_RESUME_PATH, BOOKOO_SETTINGS_PATH, CONFIG_PATH
from .coordinator import BookooLmPiCoordinator


def _bookoo(data: dict[str, Any] | None) -> dict[str, Any]:
    val = (data or {}).get("bookoo")
    return val if isinstance(val, dict) else {}


def _mini(data: dict[str, Any] | None) -> dict[str, Any]:
    val = (data or {}).get("mini")
    return val if isinstance(val, dict) else {}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BookooLmPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BOOKOO LM Bridge switch entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            BookooFlowSmoothingSwitch(coordinator, entry),
            BookooReleaseSwitch(coordinator, entry),
            BookooFirstDropTimerSwitch(coordinator, entry),
        ]
    )


class _BookooBaseSwitch(CoordinatorEntity[BookooLmPiCoordinator], SwitchEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BookooLmPiCoordinator,
        entry: BookooLmPiConfigEntry,
        key: str,
    ) -> None:
        super().__init__(coordinator)
        uid_prefix = coordinator.static_mac or entry.entry_id
        self._attr_unique_id = f"{uid_prefix}_{key}"

    @property
    def device_info(self):
        return self.coordinator.device_info


class BookooFlowSmoothingSwitch(_BookooBaseSwitch):
    """Toggles the BOOKOO scale's built-in flow rate smoothing (0x08)."""

    _attr_name = "Flow smoothing"
    _attr_icon = "mdi:chart-bell-curve-cumulative"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "bookoo_flow_smoothing")

    @property
    def available(self) -> bool:
        return super().available and bool(_bookoo(self.coordinator.data).get("connected"))

    @property
    def is_on(self) -> bool | None:
        val = _bookoo(self.coordinator.data).get("flow_smoothing")
        return bool(val) if val is not None else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(BOOKOO_SETTINGS_PATH, {"flow_smoothing": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(BOOKOO_SETTINGS_PATH, {"flow_smoothing": False})


class BookooReleaseSwitch(_BookooBaseSwitch):
    """Releases BOOKOO for 5 minutes so the official BOOKOO app can connect (e.g., firmware updates)."""

    _attr_name = "Release scale (5 min)"
    _attr_icon = "mdi:bluetooth-off"

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "bookoo_release")

    @property
    def is_on(self) -> bool:
        return int(_bookoo(self.coordinator.data).get("released_remaining_s") or 0) > 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"remaining_s": int(_bookoo(self.coordinator.data).get("released_remaining_s") or 0)}

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(BOOKOO_RELEASE_PATH, {"duration_s": 300})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(BOOKOO_RESUME_PATH)


class BookooFirstDropTimerSwitch(_BookooBaseSwitch):
    """Starts the BOOKOO timer on 1st drop (ON) instead of machine valve open (OFF)."""

    _attr_name = "Start timer on 1st drop"
    _attr_icon = "mdi:water-outline"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "timer_start_on_first_drop")

    @property
    def is_on(self) -> bool:
        return bool(_mini(self.coordinator.data).get("timer_start_on_first_drop"))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(CONFIG_PATH, {"timer_start_on_first_drop": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(CONFIG_PATH, {"timer_start_on_first_drop": False})
