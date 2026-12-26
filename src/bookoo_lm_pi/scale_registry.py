"""Registry and runtime backend selector for supported physical BLE scale drivers.

``SCALE_TYPE`` (env) / ``--scale-type`` selects the active scale backend:

* ``auto`` (default): resolves to the ``scale_type`` stored with the bound scale in ``state.json``,
  defaulting to ``bookoo`` when nothing is bound or on legacy state files without ``scale_type``.
  Portal scans discover all registered scale drivers; binding a scale belonging to a different
  driver saves the new type and restarts the daemon cleanly (exit ``75``) so systemd brings it back
  with the matching backend.
* ``<driver_id>`` (e.g. ``bookoo``): pins the active backend and restricts scans to that driver.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional, Sequence

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from .scale_base import ScaleDriver

log = logging.getLogger(__name__)

DEFAULT_SCALE_TYPE = "bookoo"
RESTART_EXIT_CODE = 75  # EX_TEMPFAIL: systemd Restart=always starts the bridge with the new backend

_DRIVERS: dict[str, ScaleDriver] = {}
_BUILTINS_LOADED = False


def register_driver(driver: ScaleDriver) -> ScaleDriver:
    """Registers a physical scale driver by its lowercase ``scale_type`` key."""
    key = driver.scale_type.strip().lower()
    if not key or key == "auto":
        raise ValueError(f"Invalid scale driver type: {driver.scale_type!r}")
    _DRIVERS[key] = driver
    return driver


def _ensure_builtins_loaded() -> None:
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    _BUILTINS_LOADED = True
    from .bookoo_client import BOOKOO_DRIVER

    register_driver(BOOKOO_DRIVER)


def get_driver(scale_type: str) -> ScaleDriver:
    """Returns the registered ``ScaleDriver`` for ``scale_type`` (raises KeyError if unknown)."""
    _ensure_builtins_loaded()
    key = (scale_type or DEFAULT_SCALE_TYPE).strip().lower()
    return _DRIVERS[key]


def list_drivers() -> tuple[ScaleDriver, ...]:
    """Returns all registered scale drivers in registration order."""
    _ensure_builtins_loaded()
    return tuple(_DRIVERS.values())


def driver_types() -> tuple[str, ...]:
    """Returns all registered driver IDs (e.g. ``('bookoo', ...)``)."""
    _ensure_builtins_loaded()
    return tuple(_DRIVERS.keys())


def scale_type_choices() -> tuple[str, ...]:
    """Valid CLI / env values for ``SCALE_TYPE``: ``('auto', *driver_types())``."""
    return ("auto",) + driver_types()


def detect_advertisement_driver(
    device: BLEDevice,
    adv: AdvertisementData,
    allowed_types: Optional[Sequence[str]] = None,
) -> Optional[ScaleDriver]:
    """Returns the first registered driver matching an unbound BLE advertisement, or None."""
    _ensure_builtins_loaded()
    candidates = tuple(allowed_types) if allowed_types is not None else tuple(_DRIVERS.keys())
    for key in candidates:
        driver = _DRIVERS.get(key)
        if driver is not None and driver.matches_advertisement(device, adv, None):
            return driver
    return None


def load_saved_scale_type(state_file: Optional[Path]) -> Optional[str]:
    """Reads the ``scale_type`` stored with the bound scale in ``state.json``, or None."""
    _ensure_builtins_loaded()
    if not state_file or not state_file.exists():
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("Could not read scale type from %s: %s", state_file, exc)
        return None
    if not data.get("bookoo_mac"):
        return None
    saved = str(data.get("scale_type") or DEFAULT_SCALE_TYPE).strip().lower()
    return saved if saved in _DRIVERS else None


def resolve_scale_type(setting: Optional[str], state_file: Optional[Path]) -> str:
    """Resolves the active driver ID from ``SCALE_TYPE`` and ``state.json``."""
    _ensure_builtins_loaded()
    choice = (setting or "auto").strip().lower()
    valid = scale_type_choices()
    if choice not in valid:
        raise SystemExit(f"SCALE_TYPE must be one of {', '.join(valid)}, got {setting!r}")
    if choice != "auto":
        return choice
    return load_saved_scale_type(state_file) or DEFAULT_SCALE_TYPE


def resolve_scan_types(setting: Optional[str], active_scale_type: str) -> tuple[str, ...]:
    """Driver IDs included in Web Portal discovery scans."""
    _ensure_builtins_loaded()
    if (setting or "auto").strip().lower() == "auto":
        return driver_types()
    return (active_scale_type,)
