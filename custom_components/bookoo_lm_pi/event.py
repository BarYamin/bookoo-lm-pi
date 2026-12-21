"""Event entities for BOOKOO LM Bridge platter tap gestures."""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import BookooLmPiConfigEntry
from .coordinator import BookooLmPiCoordinator


def _last_tap_event(data: dict[str, Any] | None) -> dict[str, Any] | None:
    bookoo = (data or {}).get("bookoo")
    if not isinstance(bookoo, dict):
        return None
    evt = bookoo.get("last_tap_event")
    return evt if isinstance(evt, dict) else None


def _tap_seq(evt: dict[str, Any] | None) -> int:
    if not evt:
        return 0
    raw = evt.get("seq")
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0


def _tap_at(evt: dict[str, Any] | None) -> str | None:
    if not evt:
        return None
    raw = evt.get("at")
    return str(raw) if raw else None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BookooLmPiConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BOOKOO LM Bridge event entities."""
    coordinator = entry.runtime_data
    async_add_entities([BookooScaleTapEvent(coordinator, entry)])


class BookooScaleTapEvent(CoordinatorEntity[BookooLmPiCoordinator], EventEntity):
    """Fires when an intentional platter tap gesture (e.g. triple_tap) is detected on the BOOKOO scale."""

    _attr_has_entity_name = True
    _attr_name = "Scale tap"
    _attr_icon = "mdi:gesture-tap-button"
    _attr_device_class = EventDeviceClass.BUTTON
    _attr_event_types = ["triple_tap"]

    def __init__(
        self,
        coordinator: BookooLmPiCoordinator,
        entry: BookooLmPiConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        uid_prefix = coordinator.static_mac or entry.entry_id
        self._attr_unique_id = f"{uid_prefix}_scale_tap"
        initial = _last_tap_event(coordinator.data)
        self._last_seq: int = _tap_seq(initial)
        self._last_at: str | None = _tap_at(initial)

    @property
    def device_info(self):
        return self.coordinator.device_info

    @callback
    def _handle_coordinator_update(self) -> None:
        evt = _last_tap_event(self.coordinator.data)
        seq = _tap_seq(evt)
        at = _tap_at(evt)
        if seq <= 0:
            self._last_seq = 0
            self._last_at = None
        elif seq > self._last_seq or (
            seq < self._last_seq and at is not None and at != self._last_at
        ):
            self._last_seq = seq
            self._last_at = at
            gesture = str((evt or {}).get("gesture") or "")
            if gesture in self.event_types:
                self._trigger_event(
                    gesture,
                    {
                        "seq": seq,
                        "at": at,
                        "peaks_g": (evt or {}).get("peaks_g"),
                        "span_s": (evt or {}).get("span_s"),
                    },
                )
        super()._handle_coordinator_update()
