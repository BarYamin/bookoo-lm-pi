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
    """Set up BOOKOO LM Bridge switch entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            BookooFlowSmoothingSwitch(coordinator, entry),
            BookooReleaseSwitch(coordinator, entry),
            BookooFirstDropTimerSwitch(coordinator, entry),
            BookooBrewByTimeSwitch(coordinator, entry),
            BookooBrewByTimeFromFirstDropSwitch(coordinator, entry),
            BookooAutoCompatibleModeSwitch(coordinator, entry),
            BookooTapGesturesSwitch(coordinator, entry),
            BookooAutoTareOnCupSwitch(coordinator, entry),
            BookooFastStartupSwitch(coordinator, entry),
            BookooTouchGuardSwitch(coordinator, entry),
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
        bk = _bookoo(self.coordinator.data)
        return super().available and bool(bk.get("connected")) and _has_cap(bk, "flow_smoothing")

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


class BookooBrewByTimeSwitch(_BookooBaseSwitch):
    """Experimental Brew-by-Time toggle (gated until >= 3 real BBW reference shots)."""

    _attr_name = "Brew-by-Time (Experimental)"
    _attr_icon = "mdi:timer-cog-outline"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "brew_by_time_enabled")

    def _bbt(self) -> dict[str, Any]:
        val = _mini(self.coordinator.data).get("brew_by_time")
        return val if isinstance(val, dict) else {}

    @property
    def available(self) -> bool:
        return super().available and bool(self._bbt().get("ready"))

    @property
    def is_on(self) -> bool:
        return bool(self._bbt().get("ready")) and bool(
            _mini(self.coordinator.data).get("brew_by_time_enabled")
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        bbt = self._bbt()
        return {
            "experimental": True,
            "ready": bool(bbt.get("ready")),
            "reference_shots": bbt.get("reference_shots", 0),
            "min_reference_shots": bbt.get("min_reference_shots", 3),
            "status_text": bbt.get("status_text"),
            "learned_lead_time_s": bbt.get("learned_lead_time_s"),
            "learned_cut_flow_gps": bbt.get("learned_cut_flow_gps"),
            "target_dose_g": _mini(self.coordinator.data).get("target_dose_g"),
            "disclaimer": bbt.get("disclaimer"),
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(CONFIG_PATH, {"brew_by_time_enabled": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(CONFIG_PATH, {"brew_by_time_enabled": False})


class BookooBrewByTimeFromFirstDropSwitch(_BookooBaseSwitch):
    """Counts Experimental Brew-by-Time duration from 1st drop instead of valve open."""

    _attr_name = "Brew-by-Time from 1st drop (Experimental)"
    _attr_icon = "mdi:water-clock"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "brew_by_time_from_first_drop")

    @property
    def is_on(self) -> bool:
        return bool(_mini(self.coordinator.data).get("brew_by_time_from_first_drop"))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(CONFIG_PATH, {"brew_by_time_from_first_drop": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(CONFIG_PATH, {"brew_by_time_from_first_drop": False})


class BookooAutoCompatibleModeSwitch(_BookooBaseSwitch):
    """Automatically switches the BOOKOO scale to BBW-compatible Timing mode on connect."""

    _attr_name = "BBW Auto-Guard"
    _attr_icon = "mdi:auto-fix"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "auto_compatible_mode")

    @property
    def available(self) -> bool:
        return super().available and _has_cap(_bookoo(self.coordinator.data), "auto_compatible_mode")

    @property
    def is_on(self) -> bool:
        val = _bookoo(self.coordinator.data).get("auto_compatible_mode")
        return True if val is None else bool(val)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(CONFIG_PATH, {"auto_compatible_mode": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(CONFIG_PATH, {"auto_compatible_mode": False})


class BookooTapGesturesSwitch(_BookooBaseSwitch):
    """Enables or disables BOOKOO platter triple-tap gesture detection."""

    _attr_name = "Platter tap gestures"
    _attr_icon = "mdi:gesture-tap-button"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "tap_gestures_enabled")

    @property
    def is_on(self) -> bool:
        val = _bookoo(self.coordinator.data).get("tap_gestures_enabled")
        return True if val is None else bool(val)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(CONFIG_PATH, {"tap_gestures_enabled": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(CONFIG_PATH, {"tap_gestures_enabled": False})


class BookooAutoTareOnCupSwitch(_BookooBaseSwitch):
    """Automatically tares the BOOKOO scale when a glass/cup settles on the platter."""

    _attr_name = "Auto-tare on glass settled"
    _attr_icon = "mdi:cup-outline"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "auto_tare_on_cup")

    @property
    def is_on(self) -> bool:
        val = _bookoo(self.coordinator.data).get("auto_tare_on_cup")
        return True if val is None else bool(val)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(CONFIG_PATH, {"auto_tare_on_cup": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(CONFIG_PATH, {"auto_tare_on_cup": False})


class BookooFastStartupSwitch(_BookooBaseSwitch):
    """Toggles BOOKOO Mini v1.5.1+ short-press power-on (ON=short press, OFF=long press)."""

    _attr_name = "Short-press power on"
    _attr_icon = "mdi:power-settings"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "bookoo_fast_startup")

    @property
    def available(self) -> bool:
        bk = _bookoo(self.coordinator.data)
        if not (super().available and bool(bk.get("connected")) and _has_cap(bk, "fast_startup")):
            return False
        return bk.get("fast_startup") is not None or (
            bk.get("model") == "mini" and int(bk.get("firmware_raw") or 0) >= 151
        )

    @property
    def is_on(self) -> bool | None:
        val = _bookoo(self.coordinator.data).get("fast_startup")
        return bool(val) if val is not None else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(BOOKOO_SETTINGS_PATH, {"fast_startup": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(BOOKOO_SETTINGS_PATH, {"fast_startup": False})


class BookooTouchGuardSwitch(_BookooBaseSwitch):
    """Toggles BOOKOO Mini v1.5.1+ Touch Guard (0x10: guards short-hold mode switch & power-off)."""

    _attr_name = "Touch guard (Experimental)"
    _attr_icon = "mdi:gesture-tap-hold"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BookooLmPiCoordinator, entry: BookooLmPiConfigEntry) -> None:
        super().__init__(coordinator, entry, "bookoo_touch_guard")

    @property
    def available(self) -> bool:
        bk = _bookoo(self.coordinator.data)
        if not (super().available and bool(bk.get("connected")) and _has_cap(bk, "touch_guard")):
            return False
        return bk.get("touch_guard") is not None or (
            bk.get("model") == "mini" and int(bk.get("firmware_raw") or 0) >= 151
        )

    @property
    def is_on(self) -> bool | None:
        val = _bookoo(self.coordinator.data).get("touch_guard")
        return bool(val) if val is not None else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(BOOKOO_SETTINGS_PATH, {"touch_guard": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_post(BOOKOO_SETTINGS_PATH, {"touch_guard": False})
