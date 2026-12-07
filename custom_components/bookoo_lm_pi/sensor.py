"""Read-only real-time sensors for the BOOKOO LM Bridge integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, PERCENTAGE, UnitOfMass, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import BookooLmPiConfigEntry
from .coordinator import BookooLmPiCoordinator


@dataclass(frozen=True, kw_only=True)
class BookooSensorDescription(SensorEntityDescription):
    """Describes a BOOKOO LM Bridge sensor entity."""

    value_fn: Callable[[dict[str, Any]], Any]
    attrs_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None


def _bookoo(data: dict[str, Any]) -> dict[str, Any]:
    val = data.get("bookoo")
    return val if isinstance(val, dict) else {}


def _mini(data: dict[str, Any]) -> dict[str, Any]:
    val = data.get("mini")
    return val if isinstance(val, dict) else {}


def _battery_value(data: dict[str, Any]) -> int | None:
    bookoo = _bookoo(data)
    if not bookoo.get("connected"):
        return None
    raw = bookoo.get("battery")
    return int(raw) if raw is not None else None


def _version_attrs(data: dict[str, Any]) -> dict[str, Any]:
    bookoo = _bookoo(data)
    mini = _mini(data)
    return {
        "uptime_s": data.get("uptime_s"),
        "static_mac": mini.get("static_mac"),
        "stream_hz": mini.get("stream_hz"),
        "bound_mac": bookoo.get("bound_mac"),
        "bound_name": bookoo.get("bound_name"),
    }


SENSOR_DESCRIPTIONS: tuple[BookooSensorDescription, ...] = (
    BookooSensorDescription(
        key="weight",
        translation_key="weight",
        name="Weight",
        icon="mdi:scale",
        device_class=SensorDeviceClass.WEIGHT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfMass.GRAMS,
        suggested_display_precision=2,
        value_fn=lambda d: round(float(_bookoo(d).get("grams", 0.0)), 2),
    ),
    BookooSensorDescription(
        key="flow_rate",
        translation_key="flow_rate",
        name="Flow rate",
        icon="mdi:waves-arrow-right",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="g/s",
        suggested_display_precision=2,
        value_fn=lambda d: round(float(_bookoo(d).get("flow_gps", 0.0)), 2),
    ),
    BookooSensorDescription(
        key="shot_timer",
        translation_key="shot_timer",
        name="Shot timer",
        icon="mdi:timer-outline",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_display_precision=1,
        value_fn=lambda d: round(float(_mini(d).get("timer_s", 0.0)), 1),
    ),
    BookooSensorDescription(
        key="bookoo_battery",
        translation_key="bookoo_battery",
        name="Scale battery",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=_battery_value,
    ),
    BookooSensorDescription(
        key="bridge_version",
        translation_key="bridge_version",
        name="Bridge version",
        icon="mdi:tag-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("version"),
        attrs_fn=_version_attrs,
    ),
    BookooSensorDescription(
        key="advertise_name",
        translation_key="advertise_name",
        name="Advertise name",
        icon="mdi:bluetooth",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _mini(d).get("advertise_name"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BookooLmPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BOOKOO LM Bridge read-only sensor entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        BookooLmPiSensor(coordinator, entry, desc) for desc in SENSOR_DESCRIPTIONS
    )


class BookooLmPiSensor(CoordinatorEntity[BookooLmPiCoordinator], SensorEntity):
    """Read-only sensor backed by the BOOKOO LM Bridge SSE stream."""

    entity_description: BookooSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BookooLmPiCoordinator,
        entry: BookooLmPiConfigEntry,
        description: BookooSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        uid_prefix = coordinator.static_mac or entry.entry_id
        self._attr_unique_id = f"{uid_prefix}_{description.key}"

    @property
    def device_info(self):
        return self.coordinator.device_info

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if not self.coordinator.data or self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.coordinator.data)
