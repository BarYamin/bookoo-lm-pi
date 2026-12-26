"""Read-only Home Assistant Update entity for BOOKOO scale firmware."""

from __future__ import annotations

from typing import Any

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import BookooLmPiConfigEntry
from .coordinator import BookooLmPiCoordinator


class BookooScaleFirmwareUpdateEntity(
    CoordinatorEntity[BookooLmPiCoordinator], UpdateEntity
):
    """Notifies when official BOOKOO Mini / Ultra scale firmware is newer than installed."""

    _attr_has_entity_name = True
    _attr_name = "Scale firmware"
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = UpdateEntityFeature.RELEASE_NOTES

    def __init__(
        self,
        coordinator: BookooLmPiCoordinator,
        entry: BookooLmPiConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_scale_firmware_update"
        self._attr_device_info = coordinator.device_info

    def _fw_update(self) -> dict[str, Any]:
        bookoo = (self.coordinator.data or {}).get("bookoo") or {}
        fw = bookoo.get("firmware_update")
        return fw if isinstance(fw, dict) else {}

    @property
    def available(self) -> bool:
        bookoo = (self.coordinator.data or {}).get("bookoo") or {}
        caps = bookoo.get("capabilities")
        if isinstance(caps, dict) and not caps.get("firmware_check", True):
            return False
        return super().available

    @property
    def title(self) -> str:
        model = self._fw_update().get("model")
        if model == "ultra":
            return "BOOKOO Themis Ultra Firmware"
        if model == "mini":
            return "BOOKOO Themis Mini Firmware"
        return "BOOKOO Scale Firmware"

    @property
    def installed_version(self) -> str | None:
        fw = self._fw_update()
        ver = fw.get("installed_version")
        if ver:
            return str(ver)
        bookoo = (self.coordinator.data or {}).get("bookoo") or {}
        live_ver = bookoo.get("firmware_version")
        return str(live_ver) if live_ver else None

    @property
    def latest_version(self) -> str | None:
        ver = self._fw_update().get("latest_version")
        return str(ver) if ver else None

    @property
    def release_summary(self) -> str | None:
        fw = self._fw_update()
        if not fw.get("update_available"):
            return None
        return (
            "Release the scale for 5 min in the bridge portal (or HA) and update "
            "via the official BOOKOO N mobile app."
        )

    async def async_release_notes(self) -> str | None:
        fw = self._fw_update()
        notes = str(fw.get("release_notes") or "").strip()
        howto = (
            "**How to update:** Press **Release BOOKOO (5 min)** in the bridge portal "
            "(or Home Assistant), then open the official **BOOKOO N** app → **Settings → "
            "Version Settings → OTA Update**."
        )
        if notes:
            return f"{howto}\n\n---\n\n{notes}"
        return howto if fw.get("latest_version") else None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BookooLmPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the BOOKOO scale firmware update entity."""
    coordinator = entry.runtime_data
    async_add_entities([BookooScaleFirmwareUpdateEntity(coordinator, entry)])
