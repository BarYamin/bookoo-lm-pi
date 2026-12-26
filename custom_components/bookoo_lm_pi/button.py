"""Button entities for BOOKOO LM Bridge scale actions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import BookooLmPiConfigEntry
from .const import (
    BOOKOO_SHUTDOWN_PATH,
    BOOKOO_TARE_PATH,
    BOOKOO_TARE_START_PATH,
)
from .coordinator import BookooLmPiCoordinator


@dataclass(frozen=True, kw_only=True)
class BookooButtonDescription(ButtonEntityDescription):
    """Describes a BOOKOO LM Bridge button entity."""

    endpoint_path: str
    capability: str | None = None


BUTTON_DESCRIPTIONS: tuple[BookooButtonDescription, ...] = (
    BookooButtonDescription(
        key="bookoo_tare",
        translation_key="bookoo_tare",
        name="Tare scale",
        icon="mdi:scale-balance",
        endpoint_path=BOOKOO_TARE_PATH,
        capability="tare",
    ),
    BookooButtonDescription(
        key="bookoo_tare_start",
        translation_key="bookoo_tare_start",
        name="Tare & start timer",
        icon="mdi:timer-play-outline",
        endpoint_path=BOOKOO_TARE_START_PATH,
        capability="timer",
    ),
    BookooButtonDescription(
        key="bookoo_shutdown",
        translation_key="bookoo_shutdown",
        name="Power off scale",
        icon="mdi:power",
        endpoint_path=BOOKOO_SHUTDOWN_PATH,
        capability="power_off",
    ),
)


def _bookoo(data: dict[str, Any] | None) -> dict[str, Any]:
    val = (data or {}).get("bookoo")
    return val if isinstance(val, dict) else {}


def _has_cap(bk: dict[str, Any], cap: str | None) -> bool:
    if not cap:
        return True
    caps = bk.get("capabilities")
    return True if not isinstance(caps, dict) else bool(caps.get(cap, True))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BookooLmPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BOOKOO LM Bridge button entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        BookooLmPiButton(coordinator, entry, desc) for desc in BUTTON_DESCRIPTIONS
    )


class BookooLmPiButton(CoordinatorEntity[BookooLmPiCoordinator], ButtonEntity):
    """Action button forwarded to the BOOKOO LM Bridge REST API."""

    entity_description: BookooButtonDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BookooLmPiCoordinator,
        entry: BookooLmPiConfigEntry,
        description: BookooButtonDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        uid_prefix = coordinator.static_mac or entry.entry_id
        self._attr_unique_id = f"{uid_prefix}_{description.key}"

    @property
    def device_info(self):
        return self.coordinator.device_info

    @property
    def available(self) -> bool:
        bk = _bookoo(self.coordinator.data)
        return (
            super().available
            and bool(bk.get("connected"))
            and _has_cap(bk, self.entity_description.capability)
        )

    async def async_press(self) -> None:
        await self.coordinator.async_post(self.entity_description.endpoint_path)
