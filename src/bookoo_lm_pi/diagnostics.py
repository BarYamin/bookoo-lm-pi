"""Privacy-safe local diagnostic bundle collector for BOOKOO LM Pi."""

from __future__ import annotations

import asyncio
import logging
import platform
import re
import shutil
from datetime import datetime, timezone
from typing import Any, Optional

from . import __version__

log = logging.getLogger(__name__)

SENSITIVE_KEY_TOKENS = ("password", "passwd", "token", "secret", "dsn", "auth", "apikey", "api_key")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def sanitize_dict(obj: Any) -> Any:
    """Recursively scrubs any sensitive keys (passwords, tokens, secrets) from diagnostic snapshots."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            low = str(k).lower()
            if any(tok in low for tok in SENSITIVE_KEY_TOKENS):
                cleaned[str(k)] = "[REDACTED]"
            else:
                cleaned[str(k)] = sanitize_dict(v)
        return cleaned
    if isinstance(obj, list):
        return [sanitize_dict(item) for item in obj]
    return obj


async def _run_probe_cmd(cmd: list[str], timeout_sec: float = 2.0) -> Optional[str]:
    proc: Optional[asyncio.subprocess.Process] = None
    try:
        # Provide an open stdin PIPE instead of inheriting systemd's /dev/null:
        # BlueZ `btmgmt` attaches fd 0 to epoll via bt_shell_attach(), which fails
        # with EPERM on /dev/null and exits with empty output before printing.
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        text = _ANSI_ESCAPE_RE.sub("", (out or err).decode("utf-8", errors="replace")).strip()
        return text[:1500] if text else None
    except Exception:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        return None
    finally:
        if proc is not None and proc.stdin is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass


async def collect_bluetooth_probe(adapter: str = "hci0") -> dict[str, Any]:
    """Collects non-sensitive local BlueZ capability info for troubleshooting."""
    idx = adapter.rsplit("hci", 1)[-1]
    idx = idx if idx.isdigit() else "0"
    bt_ver = await _run_probe_cmd(["bluetoothd", "--version"])
    if not bt_ver:
        bt_ver = await _run_probe_cmd(["/usr/libexec/bluetooth/bluetoothd", "--version"])
    advinfo = await _run_probe_cmd(["btmgmt", "--index", idx, "advinfo"])
    info = await _run_probe_cmd(["btmgmt", "--index", idx, "info"])
    return {
        "adapter": adapter,
        "bluetoothd_version": bt_ver,
        "btmgmt_available": shutil.which("btmgmt") is not None,
        "hcitool_available": shutil.which("hcitool") is not None,
        "btmgmt_advinfo": advinfo,
        "btmgmt_info": info,
    }


def build_diagnostics_bundle(
    *,
    status: dict[str, Any],
    uptime_s: int,
    adapter: str,
    notify_eagain_count: int,
    state_file_data: dict[str, Any],
    recent_shots: list[dict[str, Any]],
    bluetooth_probe: dict[str, Any],
    hci_monitor_active: bool = False,
    hci_disconnects: Optional[list[dict[str, Any]]] = None,
    note: str = "",
) -> dict[str, Any]:
    """Assembles a complete, secret-scrubbed local diagnostics JSON bundle."""
    logs = list(status.get("logs") or [])
    clean_status = {k: v for k, v in status.items() if k != "logs"}
    return {
        "schema_version": 1,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "version": __version__,
        "uptime_s": int(uptime_s),
        "tester_note": note.strip()[:500],
        "environment": {
            "runtime": "raspberry-pi",
            "python_version": platform.python_version(),
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "adapter": adapter,
        },
        "bluetooth": {
            **sanitize_dict(bluetooth_probe),
            "notify_transport": (clean_status.get("mini") or {}).get("notify_transport", "idle"),
            "notify_eagain_count": int(notify_eagain_count),
            "hci_monitor_active": bool(hci_monitor_active),
            "hci_disconnects": sanitize_dict(list(hci_disconnects or [])),
        },
        "status": sanitize_dict(clean_status),
        "state_file": sanitize_dict(state_file_data),
        "recent_shots": sanitize_dict(recent_shots),
        "logs": logs,
    }
