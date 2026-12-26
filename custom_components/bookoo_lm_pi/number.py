"""Number entities for BOOKOO LM Bridge scale settings (buzzer & auto-standby)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import EntityCategory, UnitOfMass, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import BookooLmPiConfigEntry
from .const import BOOKOO_SETTINGS_PATH, CONFIG_PATH
from .coordinator import BookooLmPiCoordinator


def _bookoo(data: dict[str, Any] | None) -> dict[str, Any]:
    val = (data or {}).get("bookoo")
    return val if isinstance(val, dict) else {}


def _has_cap(bk: dict[str, Any], cap: str) -> bool:
    caps = bk.get("capabilities")
    return True if not isinstance(caps, dict) else bool(caps.get(cap, True))


def _mini(data: dict[str, Any] | None) -> dict[str, Any]:
    val = (data or {}).get("mini")
    return val if isinstance(val, dict) else {}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BookooLmPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BOOKOO LM Bridge number entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            BookooBuzzerLevelNumber(coordinator, entry),
            BookooStandbyMinutesNumber(coordinator, entry),
            BookooFirstDropThresholdNumber(coordinator, entry),
            BookooBrewByTimeTargetNumber(coordinator, entry),
        ]
    )


class _BookooBaseNumber(CoordinatorEntity[BookooLmPiCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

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

    @property
    def available(self) -> bool:
        return super().available and bool(_bookoo(self.coordinator.data).get("connected"))


class BookooBuzzerLevelNumber(_BookooBaseNumber):
    """BOOKOO scale buzzer volume level (0 = mute, 1..5 = volume gear)."""

    _attr_name = "Buzzer volume"
    _attr_icon = "mdi:volume-high"
    _attr_native_min_value = 0
    _attr_native_max_value = 5
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "bookoo_buzzer_level")

    @property
    def available(self) -> bool:
        return super().available and _has_cap(_bookoo(self.coordinator.data), "buzzer")

    @property
    def native_value(self) -> float | None:
        val = _bookoo(self.coordinator.data).get("buzzer_level")
        return float(val) if val is not None else None

    async def async_set_native_value(self, value: float) -> None:
        level = max(0, min(5, int(round(value))))
        await self.coordinator.async_post(BOOKOO_SETTINGS_PATH, {"buzzer_level": level})


class BookooStandbyMinutesNumber(_BookooBaseNumber):
    """BOOKOO scale auto-standby shutdown timeout (5..30 minutes)."""

    _attr_name = "Auto-standby timeout"
    _attr_icon = "mdi:timer-sand"
    _attr_native_min_value = 5
    _attr_native_max_value = 30
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "bookoo_standby_minutes")

    @property
    def available(self) -> bool:
        return super().available and _has_cap(_bookoo(self.coordinator.data), "standby_minutes")

    @property
    def native_value(self) -> float | None:
        val = _bookoo(self.coordinator.data).get("standby_minutes")
        return float(val) if val is not None else None

    async def async_set_native_value(self, value: float) -> None:
        minutes = max(5, min(30, int(round(value))))
        await self.coordinator.async_post(BOOKOO_SETTINGS_PATH, {"standby_minutes": minutes})


class BookooFirstDropThresholdNumber(_BookooBaseNumber):
    """Weight threshold (0.1..2.0 g) that triggers 1st-drop timer start."""

    _attr_name = "1st-drop timer threshold"
    _attr_icon = "mdi:water-check-outline"
    _attr_native_min_value = 0.1
    _attr_native_max_value = 2.0
    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = UnitOfMass.GRAMS
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "first_drop_threshold_g")

    @property
    def available(self) -> bool:
        return super(_BookooBaseNumber, self).available

    @property
    def native_value(self) -> float | None:
        val = _mini(self.coordinator.data).get("first_drop_threshold_g")
        return round(float(val), 1) if val is not None else None

    async def async_set_native_value(self, value: float) -> None:
        grams = round(max(0.1, min(2.0, float(value))), 1)
        await self.coordinator.async_post(CONFIG_PATH, {"first_drop_threshold_g": grams})


class BookooBrewByTimeTargetNumber(_BookooBaseNumber):
    """Experimental Brew-by-Time target duration (5.0..60.0 s)."""

    _attr_name = "Brew-by-Time target (Experimental)"
    _attr_icon = "mdi:timer-edit-outline"
    _attr_native_min_value = 5.0
    _attr_native_max_value = 60.0
    _attr_native_step = 0.5
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "brew_by_time_sec")

    @property
    def available(self) -> bool:
        return super(_BookooBaseNumber, self).available

    @property
    def native_value(self) -> float | None:
        val = _mini(self.coordinator.data).get("brew_by_time_sec")
        return round(float(val), 1) if val is not None else None

    async def async_set_native_value(self, value: float) -> None:
        sec = round(max(5.0, min(60.0, float(value))), 1)
        await self.coordinator.async_post(CONFIG_PATH, {"brew_by_time_sec": sec})
