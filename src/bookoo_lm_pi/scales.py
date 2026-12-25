"""Scale backends: which BLE scale client runs, and how the portal presents it.

SCALE_TYPE (env) / --scale-type selects the backend:

* ``auto`` (default): the type stored with the bound scale (``scale_type`` in the state file); BOOKOO
  when nothing is bound yet, so existing installs behave exactly as before. The portal scan lists
  every supported scale; binding one of another type restarts the bridge with that backend.
* ``bookoo`` / ``felicita``: always that backend; the scan lists only that type.

The backend is fixed for the lifetime of the process: main.py wires the client's callbacks into the
LM server, the web portal and Home Assistant once at startup, so a type switch is a clean restart
(exit RESTART_EXIT_CODE, systemd Restart=always) rather than a hot swap.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Optional

from .bookoo_client import BookooBleClient
from .felicita_client import FelicitaBleClient

log = logging.getLogger(__name__)

SCALE_TYPE_CHOICES = ("auto", "bookoo", "felicita")
CLIENT_CLASSES: dict[str, type[BookooBleClient]] = {
    "bookoo": BookooBleClient,
    "felicita": FelicitaBleClient,
}
BRANDS = {"bookoo": "BOOKOO", "felicita": "Felicita"}
RESTART_EXIT_CODE = 75  # same as a bluetoothd restart: systemd starts the bridge again

# Portal elements that only work with a BOOKOO (the Felicita protocol has no such command).
BOOKOO_ONLY_SELECTORS = (
    "#shutdownBtn",  # remote power-off
    "label.toggle-row:has(#smoothCheck)",  # flow smoothing
    ".ctl-row:has(#beepSelect)",  # buzzer volume
    ".ctl-row:has(#standbyInput)",  # auto-standby minutes
    "#fastStartupRow",  # power-on press (0x27 fast_startup)
    "label.toggle-row:has(#autoCompatibleModeCheck)",  # BBW Auto-Guard (scale modes)
    "#bkModeSection",  # scale modes
    "#bkUltraSection",  # BOOKOO Ultra settings
    "label.toggle-row:has(#autoShutdownCheck)",  # power-off on machine standby
    "label.toggle-row:has(#readyChimeCheck)",  # ready chime (beeps)
)
# (BOOKOO text, text for scales without a buzzer)
NO_BUZZER_TEXT = (
    ("(emits HA event + 2 beeps; paused while brewing)", "(emits HA event; paused while brewing)"),
)
# The product word only: not LMZ-BOOKOO (advertised name), not identifiers like BOOKOO_MAC.
_BRAND_WORD = re.compile(r"(?<![\w-])BOOKOO(?![\w-])")


def load_saved_scale_type(state_file: Optional[Path]) -> Optional[str]:
    """Type stored with the bound scale, or None (nothing bound, or bound before types existed)."""
    if not state_file or not state_file.exists():
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("Could not read scale type from %s: %s", state_file, exc)
        return None
    if not data.get("bookoo_mac"):
        return None
    saved = str(data.get("scale_type") or "bookoo").strip().lower()
    return saved if saved in CLIENT_CLASSES else None


def resolve_scale_type(setting: Optional[str], state_file: Optional[Path]) -> str:
    """Backend for this run from SCALE_TYPE and the state file (see module docstring)."""
    choice = (setting or "auto").strip().lower()
    if choice not in SCALE_TYPE_CHOICES:
        raise SystemExit(f"SCALE_TYPE must be one of {', '.join(SCALE_TYPE_CHOICES)}, got {setting!r}")
    if choice != "auto":
        return choice
    return load_saved_scale_type(state_file) or "bookoo"


def scan_types(setting: Optional[str], scale_type: str) -> tuple[str, ...]:
    """Scale types the portal scan lists: every type in auto mode, else only the fixed one."""
    if (setting or "auto").strip().lower() == "auto":
        return tuple(CLIENT_CLASSES)
    return (scale_type,)


def portal_html_for(html: str, scale_type: str) -> str:
    """Portal page for the backend: BOOKOO unchanged; other scales get their name, no BOOKOO-only controls."""
    if scale_type == "bookoo":
        return html
    for old, new in NO_BUZZER_TEXT:
        html = html.replace(old, new)
    html = _BRAND_WORD.sub(BRANDS[scale_type], html)
    css = "<style>/* scale backend */ " + ", ".join(BOOKOO_ONLY_SELECTORS) + " { display: none !important; }</style>"
    return html.replace("</head>", css + "\n</head>", 1)


def unlock_html_for(html: str, scale_type: str) -> str:
    """Portal unlock page with the scale's name."""
    if scale_type == "bookoo":
        return html
    return _BRAND_WORD.sub(BRANDS[scale_type], html)
