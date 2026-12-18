"""Read-only real-time binary sensors for the BOOKOO LM Bridge integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import BookooLmPiConfigEntry
from .coordinator import BookooLmPiCoordinator


@dataclass(frozen=True, kw_only=True)
class BookooBinarySensorDescription(BinarySensorEntityDescription):
    """Describes a BOOKOO LM Bridge binary sensor entity."""

    is_on_fn: Callable[[dict[str, Any]], bool]
    attrs_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None


def _bookoo(data: dict[str, Any]) -> dict[str, Any]:
    val = data.get("bookoo")
    return val if isinstance(val, dict) else {}


def _mini(data: dict[str, Any]) -> dict[str, Any]:
    val = data.get("mini")
    return val if isinstance(val, dict) else {}


BINARY_SENSOR_DESCRIPTIONS: tuple[BookooBinarySensorDescription, ...] = (
    BookooBinarySensorDescription(
        key="linea_mini_connected",
        translation_key="linea_mini_connected",
        name="Linea Mini connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        is_on_fn=lambda d: bool(_mini(d).get("connected")),
    ),
    BookooBinarySensorDescription(
        key="bookoo_connected",
        translation_key="bookoo_connected",
        name="BOOKOO scale connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        is_on_fn=lambda d: bool(_bookoo(d).get("connected")),
    ),
    BookooBinarySensorDescription(
        key="bbw_streaming",
        translation_key="bbw_streaming",
        name="Brew-by-Weight streaming",
        icon="mdi:coffee-maker-outline",
        device_class=BinarySensorDeviceClass.RUNNING,
        is_on_fn=lambda d: bool(_mini(d).get("lm_bbw")) and bool(_mini(d).get("streaming")),
        attrs_fn=lambda d: {"stream_hz": _mini(d).get("stream_hz")},
    ),
    BookooBinarySensorDescription(
        key="shot_timer_running",
        translation_key="shot_timer_running",
        name="Shot timer running",
        icon="mdi:timer-play-outline",
        device_class=BinarySensorDeviceClass.RUNNING,
        is_on_fn=lambda d: bool(_mini(d).get("timer_running")),
    ),
    BookooBinarySensorDescription(
        key="ble_advertising",
        translation_key="ble_advertising",
        name="BLE advertising",
        icon="mdi:bluetooth-audio",
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda d: bool(_mini(d).get("advertising")),
    ),
    BookooBinarySensorDescription(
        key="bookoo_released",
        translation_key="bookoo_released",
        name="Scale released for official app",
        icon="mdi:bluetooth-off",
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda d: int(_bookoo(d).get("released_remaining_s") or 0) > 0,
        attrs_fn=lambda d: {"remaining_s": int(_bookoo(d).get("released_remaining_s") or 0)},
    ),
    BookooBinarySensorDescription(
        key="bookoo_bbw_compatible",
        translation_key="bookoo_bbw_compatible",
        name="Scale BBW mode ready",
        icon="mdi:check-decagram-outline",
        is_on_fn=lambda d: bool(_bookoo(d).get("connected")) and _bookoo(d).get("bbw_compatible_mode") is True,
        attrs_fn=lambda d: {
            "current_mode": _bookoo(d).get("current_mode"),
            "current_mode_label": _bookoo(d).get("current_mode_label"),
            "enabled_modes_mask": _bookoo(d).get("enabled_modes_mask"),
        },
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BookooLmPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BOOKOO LM Bridge read-only binary sensor entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        BookooLmPiBinarySensor(coordinator, entry, desc)
        for desc in BINARY_SENSOR_DESCRIPTIONS
    )


class BookooLmPiBinarySensor(
    CoordinatorEntity[BookooLmPiCoordinator], BinarySensorEntity
):
    """Read-only binary sensor backed by the BOOKOO LM Bridge SSE stream."""

    entity_description: BookooBinarySensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BookooLmPiCoordinator,
        entry: BookooLmPiConfigEntry,
        description: BookooBinarySensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        uid_prefix = coordinator.static_mac or entry.entry_id
        self._attr_unique_id = f"{uid_prefix}_{description.key}"

    @property
    def device_info(self):
        return self.coordinator.device_info

    @property
    def is_on(self) -> bool | None:
        if not self.coordinator.data:
            return None
        return self.entity_description.is_on_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if not self.coordinator.data or self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.coordinator.data)
