"""Daemon entrypoint for the Raspberry Pi BOOKOO <-> Linea Mini BLE bridge + Web Portal."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import time
from pathlib import Path
from typing import Any

from . import acaia_protocol as acaia
from . import bluez_watchdog
from . import scale_registry
from .bluez_gatt import LineaMiniBluezServer
from .diagnostics import build_diagnostics_bundle, collect_bluetooth_probe
from .hci_monitor import HciDisconnectMonitor
from .ota_updater import DEFAULT_CHANNEL, DEFAULT_GITHUB_REPO, OtaUpdater, normalize_channel
from .portal_auth import PortalAuthManager
from .scale_fw_checker import ScaleFirmwareChecker
from .shot_tracker import ShotTracker
from .state_machine import BridgeSession
from .web_server import LogRingBuffer, PortalCallbacks, WebPortalServer

log = logging.getLogger("bookoo_lm_pi")


def _load_state(state_file: Path) -> dict[str, Any]:
    if not state_file.exists():
        return {}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _update_state(state_file: Path, updates: dict[str, Any]) -> None:
    try:
        existing = _load_state(state_file)
        existing.update(updates)
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    except Exception as exc:
        log.debug("Could not persist settings to %s: %s", state_file, exc)


async def run_daemon(
    advertise_name: str,
    adapter: str,
    bookoo_mac: str | None,
    state_file: Path,
    web_port: int,
    keepalive_when_off: bool,
    ble_debug: bool,
    github_repo: str,
    update_channel: str,
    log_buffer: LogRingBuffer,
    scale_type_setting: str = "auto",
) -> None:
    started_at = time.monotonic()
    saved = _load_state(state_file)
    saved_name = str(saved.get("advertise_name") or "").strip()[:20]
    effective_name = saved_name or advertise_name
    effective_keepalive = (
        bool(saved["keepalive_when_off"])
        if "keepalive_when_off" in saved
        else keepalive_when_off
    )
    effective_ble_debug = (
        bool(saved["ble_debug"])
        if "ble_debug" in saved
        else ble_debug
    )
    effective_auto_shutdown = (
        bool(saved["auto_shutdown_on_standby"])
        if "auto_shutdown_on_standby" in saved
        else True
    )
    effective_ready_chime = (
        bool(saved["ready_chime_enabled"])
        if "ready_chime_enabled" in saved
        else True
    )
    effective_auto_compatible_mode = (
        bool(saved["auto_compatible_mode"])
        if "auto_compatible_mode" in saved
        else True
    )
    effective_tap_gestures = (
        bool(saved["tap_gestures_enabled"])
        if "tap_gestures_enabled" in saved
        else True
    )
    effective_auto_tare_on_cup = (
        bool(saved["auto_tare_on_cup"])
        if "auto_tare_on_cup" in saved
        else True
    )
    effective_first_drop = (
        bool(saved["timer_start_on_first_drop"])
        if "timer_start_on_first_drop" in saved
        else False
    )
    effective_first_drop_threshold = saved.get("first_drop_threshold_g")
    effective_bbt_sec = saved.get("brew_by_time_sec")
    effective_bbt_from_first_drop = bool(saved.get("brew_by_time_from_first_drop", False))
    effective_bbt_enabled = bool(saved.get("brew_by_time_enabled", False))

    shot_tracker = ShotTracker(shots_file=state_file.parent / "shots.json")
    session = BridgeSession(shot_tracker=shot_tracker)
    session.keepalive_when_off = effective_keepalive
    session.ble_debug = effective_ble_debug
    session.auto_shutdown_on_standby = effective_auto_shutdown
    session.ready_chime_enabled = effective_ready_chime
    session.auto_compatible_mode = effective_auto_compatible_mode
    session.tap_gestures_enabled = effective_tap_gestures
    session.auto_tare_on_cup = effective_auto_tare_on_cup
    session.timer_start_on_first_drop = effective_first_drop
    if effective_first_drop_threshold is not None:
        try:
            session.set_first_drop_threshold(float(effective_first_drop_threshold))
        except (TypeError, ValueError):
            pass
    if effective_bbt_sec is not None:
        try:
            session.set_brew_by_time_sec(float(effective_bbt_sec))
        except (TypeError, ValueError):
            pass
    session.brew_by_time_from_first_drop = effective_bbt_from_first_drop
    if effective_bbt_enabled:
        try:
            session.set_brew_by_time_enabled(True)
        except ValueError:
            session.brew_by_time_enabled = False
            _update_state(state_file, {"brew_by_time_enabled": False})
    effective_update_channel = normalize_channel(
        str(saved["update_channel"])
        if "update_channel" in saved
        else update_channel
    )
    ota = OtaUpdater(
        state_dir=state_file.parent,
        github_repo=github_repo,
        channel=effective_update_channel,
    )
    portal_auth = PortalAuthManager(state_dir=state_file.parent)

    def _persist_scale_fw(
        model: str | None, raw_u16: int | None, version: str | None
    ) -> None:
        _update_state(
            state_file,
            {
                "scale_model": model,
                "scale_firmware_raw": raw_u16,
                "scale_firmware_version": version,
            },
        )

    saved_scale_raw = saved.get("scale_firmware_raw")
    try:
        parsed_scale_raw = int(saved_scale_raw) if saved_scale_raw is not None else None
    except (TypeError, ValueError):
        parsed_scale_raw = None
    scale_fw = ScaleFirmwareChecker(
        initial_model=str(saved.get("scale_model") or "") or None,
        initial_raw=parsed_scale_raw,
        initial_version=str(saved.get("scale_firmware_version") or "") or None,
        on_scale_info_changed=_persist_scale_fw,
    )

    hci_monitor = HciDisconnectMonitor(adapter=adapter)
    scale_type = scale_registry.resolve_scale_type(scale_type_setting, state_file)
    scale_driver = scale_registry.get_driver(scale_type)
    scale_caps = scale_driver.capabilities
    log.info(
        "Scale backend: %s (%s, SCALE_TYPE=%s)",
        scale_driver.scale_type,
        scale_driver.display_name,
        scale_type_setting,
    )
    bookoo_client = scale_driver.client_cls(
        session=session,
        adapter=adapter,
        pinned_mac=bookoo_mac,
        state_file=state_file,
        hci_monitor=hci_monitor,
        scan_types=scale_registry.resolve_scan_types(scale_type_setting, scale_type),
    )
    hci_monitor._bookoo_mac_getter = lambda: bookoo_client.bound_mac

    async def _relay_tare() -> None:
        await bookoo_client.send_tare()

    async def _on_standby_shutdown() -> None:
        if bookoo_client.is_connected and scale_caps.power_off:
            log.info("Linea Mini standby confirmed -> powering off %s scale", scale_driver.display_name)
            await bookoo_client.send_shutdown()

    lm_server = LineaMiniBluezServer(
        session=session,
        advertise_name=effective_name,
        adapter=adapter,
        on_bookoo_tare=_relay_tare,
        on_bookoo_timer=bookoo_client.send_timer,
        on_mini_disconnected=lambda: bookoo_client.pause_scanning(20.0),
        on_standby_shutdown=_on_standby_shutdown,
        exclude_disconnect_mac=lambda: bookoo_client.bound_mac,
    )
    bookoo_client.on_battery_changed = lambda _pct: lm_server.push_status_update()
    bookoo_client.on_firmware_updated = scale_fw.record_scale_info

    async def _forget_bookoo() -> None:
        await bookoo_client.forget_scale()
        scale_fw.clear_scale_info()

    async def _check_scale_fw() -> dict[str, Any]:
        return await scale_fw.check_now(session.bookoo_model)

    def _get_status() -> dict[str, Any]:
        shot_tracker.tick()
        bbt_ref = session.bbt_reference_profile().to_status_dict()
        return {
            "bookoo": {
                "scale_type": scale_driver.scale_type,
                "display_name": scale_driver.display_name,
                "capabilities": scale_caps.to_dict(),
                "connected": bookoo_client.is_connected,
                "fresh": session.is_weight_fresh(),
                "grams": round(session.weight_grams, 2),
                "flow_gps": round(session.flow_gps, 2),
                "battery": session.battery_percent,
                "bound_mac": bookoo_client.bound_mac,
                "bound_name": bookoo_client.bound_name,
                "scanning": bookoo_client.is_scanning,
                "standby_minutes": session.standby_minutes,
                "buzzer_level": session.buzzer_level,
                "flow_smoothing": session.flow_smoothing,
                "fast_startup": session.bookoo_fast_startup,
                "touch_guard": session.bookoo_touch_guard,
                "cmd_notify_subscribed": session.bookoo_cmd_notify_subscribed,
                "cmd_rx_source": session.bookoo_cmd_rx_source,
                "model": session.bookoo_model,
                "firmware_raw": session.bookoo_firmware_raw,
                "firmware_version": session.bookoo_firmware_version,
                "firmware_capability": session.bookoo_firmware_capability,
                "firmware_extra": session.bookoo_firmware_extra,
                "firmware_update": (
                    scale_fw.get_status(
                        live_model=session.bookoo_model,
                        live_raw=session.bookoo_firmware_raw,
                        live_version=session.bookoo_firmware_version,
                    )
                    if scale_caps.firmware_check
                    else None
                ),
                "serial_number": session.bookoo_serial_number,
                "current_mode": session.bookoo_current_mode,
                "current_mode_label": session.bookoo_current_mode_label,
                "bbw_compatible_mode": session.is_bbw_compatible_mode(),
                "enabled_modes_mask": session.bookoo_enabled_modes_mask,
                "flow_submode": session.bookoo_flow_submode,
                "ratio_submode": session.bookoo_ratio_submode,
                "mode_raw_hex": session.bookoo_mode_raw_hex,
                "auto_compatible_mode": session.auto_compatible_mode,
                "tap_gestures_enabled": session.tap_gestures_enabled,
                "auto_tare_on_cup": session.auto_tare_on_cup,
                "last_tap_event": dict(session.last_tap_event) if session.last_tap_event is not None else None,
                "ultra": {
                    "body_color_code": session.bookoo_ultra_body_color,
                    "weight_limit_code": session.bookoo_ultra_weight_limit,
                    "auto_stop_timing": session.bookoo_ultra_auto_stop_timing,
                    "auto_stop_ratio": session.bookoo_ultra_auto_stop_ratio,
                },
                "released_remaining_s": bookoo_client.release_remaining_sec(),
            },
            "mini": {
                "advertising": lm_server.is_advertising and not session.subscribed,
                "connected": session.subscribed and session.paired,
                "client_subscribed": session.subscribed,
                "lm_bbw": session.lm_gateway_mode,
                "streaming": session.subscribed and session.streaming_enabled,
                "stream_hz": int(1000 // max(1, session.effective_stream_interval_ms())),
                "notify_transport": lm_server.notify_transport,
                "advertise_name": lm_server.advertise_name,
                "static_mac": lm_server.adapter_mac,
                "timer_s": round(session.timer_elapsed_sec(), 1),
                "timer_running": session.timer_running,
                "keepalive_when_off": session.keepalive_when_off,
                "auto_shutdown_on_standby": session.auto_shutdown_on_standby,
                "ready_chime_enabled": session.ready_chime_enabled,
                "ready_mode": session.ready_mode,
                "timer_start_on_first_drop": session.timer_start_on_first_drop,
                "first_drop_threshold_g": round(session.first_drop_threshold_g, 1),
                "awaiting_first_drop": session.awaiting_first_drop,
                "target_dose_g": session.target_dose_g,
                "brew_by_time_enabled": session.brew_by_time_enabled,
                "brew_by_time_sec": round(session.brew_by_time_sec, 1),
                "brew_by_time_from_first_drop": session.brew_by_time_from_first_drop,
                "brew_by_time_active": session.brew_by_time_active,
                "brew_by_time": bbt_ref,
                "ble_debug": session.ble_debug,
                "pairing_remaining_s": session.pairing_remaining_sec(),
            },
            "ota": ota.get_cached_status(),
            "active_shot": shot_tracker.active_shot_snapshot(),
            "last_shot": shot_tracker.last_shot_summary(),
            "logs": log_buffer.snapshot(),
        }

    async def _set_name(raw_name: str) -> str:
        updated = await lm_server.set_advertise_name(raw_name)
        _update_state(state_file, {"advertise_name": updated})
        return updated

    async def _set_keepalive(enabled: bool) -> bool:
        session.keepalive_when_off = enabled
        _update_state(state_file, {"keepalive_when_off": enabled})
        log.info(
            "Standby mode set to: %s",
            "0.00g keepalive (always advertise)" if enabled else "Smart Standby (advertise with BOOKOO)",
        )
        await lm_server.sync_advertising()
        return enabled

    async def _set_ble_debug(enabled: bool) -> bool:
        session.ble_debug = enabled
        _update_state(state_file, {"ble_debug": enabled})
        log.info("Verbose BLE packet logging %s", "ENABLED" if enabled else "DISABLED")
        return enabled

    async def _set_auto_shutdown(enabled: bool) -> bool:
        session.auto_shutdown_on_standby = enabled
        _update_state(state_file, {"auto_shutdown_on_standby": enabled})
        log.info(
            "Auto power-off BOOKOO on Linea Mini standby: %s",
            "ENABLED" if enabled else "DISABLED",
        )
        return enabled

    async def _set_ready_chime_enabled(enabled: bool) -> bool:
        session.ready_chime_enabled = bool(enabled)
        _update_state(state_file, {"ready_chime_enabled": session.ready_chime_enabled})
        log.info(
            "BOOKOO BBW/BBT ready chime: %s",
            "ENABLED" if session.ready_chime_enabled else "DISABLED",
        )
        return session.ready_chime_enabled

    async def _set_auto_compatible_mode(enabled: bool) -> bool:
        session.auto_compatible_mode = bool(enabled)
        _update_state(state_file, {"auto_compatible_mode": session.auto_compatible_mode})
        log.info(
            "BOOKOO BBW auto-guard (auto-switch to Timing mode): %s",
            "ENABLED" if session.auto_compatible_mode else "DISABLED",
        )
        if session.auto_compatible_mode and bookoo_client.is_connected:
            await bookoo_client.ensure_compatible_mode()
        return session.auto_compatible_mode

    async def _set_tap_gestures_enabled(enabled: bool) -> bool:
        session.tap_gestures_enabled = bool(enabled)
        if not session.tap_gestures_enabled:
            session._tap_detector.reset()
        _update_state(state_file, {"tap_gestures_enabled": session.tap_gestures_enabled})
        log.info(
            "BOOKOO platter tap gestures: %s",
            "ENABLED" if session.tap_gestures_enabled else "DISABLED",
        )
        return session.tap_gestures_enabled

    async def _set_auto_tare_on_cup(enabled: bool) -> bool:
        session.auto_tare_on_cup = bool(enabled)
        if not session.auto_tare_on_cup:
            session._cup_tare_detector.reset()
        _update_state(state_file, {"auto_tare_on_cup": session.auto_tare_on_cup})
        log.info(
            "BOOKOO auto-tare on glass settled: %s",
            "ENABLED" if session.auto_tare_on_cup else "DISABLED",
        )
        return session.auto_tare_on_cup

    async def _set_timer_start_on_first_drop(enabled: bool) -> bool:
        session.timer_start_on_first_drop = enabled
        _update_state(state_file, {"timer_start_on_first_drop": enabled})
        log.info(
            "Scale timer start trigger set to: %s",
            f"1st drop (>= {session.first_drop_threshold_g:.1f}g)" if enabled else "In sync with machine valve",
        )
        return enabled

    async def _set_first_drop_threshold_g(grams: float) -> float:
        clamped = session.set_first_drop_threshold(grams)
        _update_state(state_file, {"first_drop_threshold_g": clamped})
        log.info("1st-drop timer threshold set to %.1f g", clamped)
        return clamped

    async def _set_brew_by_time_enabled(enabled: bool) -> bool:
        updated = session.set_brew_by_time_enabled(enabled)
        _update_state(state_file, {"brew_by_time_enabled": updated})
        log.info(
            "Brew-by-Time (Experimental): %s (target=%.1fs, from_first_drop=%s)",
            "ENABLED" if updated else "DISABLED",
            session.brew_by_time_sec,
            session.brew_by_time_from_first_drop,
        )
        return updated

    async def _set_brew_by_time_sec(seconds: float) -> float:
        clamped = session.set_brew_by_time_sec(seconds)
        _update_state(state_file, {"brew_by_time_sec": clamped})
        log.info("Brew-by-Time (Experimental) target set to %.1f s", clamped)
        return clamped

    async def _set_brew_by_time_from_first_drop(enabled: bool) -> bool:
        session.brew_by_time_from_first_drop = bool(enabled)
        _update_state(state_file, {"brew_by_time_from_first_drop": session.brew_by_time_from_first_drop})
        log.info(
            "Brew-by-Time (Experimental) start reference set to: %s",
            "1st drop" if session.brew_by_time_from_first_drop else "valve open",
        )
        return session.brew_by_time_from_first_drop

    def _clear_shots() -> None:
        shot_tracker.clear_history()
        if session.brew_by_time_enabled:
            session.set_brew_by_time_enabled(False)
            _update_state(state_file, {"brew_by_time_enabled": False})
            log.info("Disabled Brew-by-Time because BBW reference shot history was cleared")

    async def _start_pairing() -> int:
        session.start_pairing(180.0)
        await lm_server.sync_advertising()
        return session.pairing_remaining_sec()

    async def _stop_pairing() -> None:
        session.stop_pairing()
        await lm_server.sync_advertising()

    async def _ota_set_channel(channel: str) -> str:
        updated = ota.set_channel(channel)
        _update_state(state_file, {"update_channel": updated})
        return updated

    async def _ota_github_check() -> dict[str, Any]:
        info = await ota.check_github_latest()
        return info.to_dict()

    async def _portal_tare() -> bool:
        return await bookoo_client.send_tare(force=True)

    async def _get_diagnostics(note: str = "") -> dict[str, Any]:
        bt_probe = await collect_bluetooth_probe(adapter=adapter)
        eagain = getattr(lm_server._notify_char, "notify_eagain_count", 0) if lm_server._notify_char else 0
        return build_diagnostics_bundle(
            status=_get_status(),
            uptime_s=int(time.monotonic() - started_at),
            adapter=adapter,
            notify_eagain_count=eagain,
            state_file_data=_load_state(state_file),
            recent_shots=shot_tracker.get_history()[:10],
            bluetooth_probe=bt_probe,
            hci_monitor_active=hci_monitor.active,
            hci_disconnects=hci_monitor.recent_events(),
            note=note,
        )

    web_server = WebPortalServer(
        callbacks=PortalCallbacks(
            get_status=_get_status,
            scan_bookoo=bookoo_client.scan_nearby,
            bind_bookoo=bookoo_client.bind_scale,
            forget_bookoo=_forget_bookoo,
            check_scale_firmware=_check_scale_fw,
            tare_bookoo=_portal_tare,
            tare_start_bookoo=bookoo_client.send_tare_and_start,
            set_bookoo_beep=bookoo_client.send_beep_level,
            set_bookoo_auto_off=bookoo_client.send_auto_off_minutes,
            set_bookoo_smoothing=bookoo_client.send_flow_smoothing,
            set_bookoo_fast_startup=bookoo_client.send_fast_startup,
            set_bookoo_touch_guard=bookoo_client.send_touch_guard,
            shutdown_bookoo=bookoo_client.send_shutdown,
            refresh_bookoo_mode=bookoo_client.request_mode_config,
            switch_bookoo_mode=bookoo_client.send_switch_mode,
            set_bookoo_mode_visibility=bookoo_client.send_mode_visibility,
            set_bookoo_mode_enabled=bookoo_client.set_mode_enabled,
            set_auto_compatible_mode=_set_auto_compatible_mode,
            set_tap_gestures_enabled=_set_tap_gestures_enabled,
            set_auto_tare_on_cup=_set_auto_tare_on_cup,
            set_bookoo_ultra_weight_limit=bookoo_client.send_ultra_weight_limit,
            set_bookoo_ultra_body_color=bookoo_client.send_ultra_body_color,
            set_bookoo_ultra_auto_stop=bookoo_client.send_ultra_auto_stop,
            release_bookoo=bookoo_client.release_scale,
            resume_bookoo=bookoo_client.resume_scale,
            set_advertise_name=_set_name,
            set_keepalive_when_off=_set_keepalive,
            set_auto_shutdown_on_standby=_set_auto_shutdown,
            set_ready_chime_enabled=_set_ready_chime_enabled,
            set_timer_start_on_first_drop=_set_timer_start_on_first_drop,
            set_first_drop_threshold_g=_set_first_drop_threshold_g,
            set_brew_by_time_enabled=_set_brew_by_time_enabled,
            set_brew_by_time_sec=_set_brew_by_time_sec,
            set_brew_by_time_from_first_drop=_set_brew_by_time_from_first_drop,
            set_ble_debug=_set_ble_debug,
            start_pairing=_start_pairing,
            stop_pairing=_stop_pairing,
            clear_logs=log_buffer.clear,
            get_shots=shot_tracker.get_history,
            clear_shots=_clear_shots,
            get_diagnostics=_get_diagnostics,
            ota_set_channel=_ota_set_channel,
            ota_github_check=_ota_github_check,
            ota_github_install=ota.install_from_github,
        ),
        port=web_port,
        auth=portal_auth,
    )
    bookoo_client.on_live_update = web_server.notify_update

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    scale_switch: list[str] = []

    def _on_scale_type_changed(new_type: str) -> None:
        scale_switch.append(new_type)
        # Allow the HTTP bind response to flush cleanly before shutting down for systemd restart.
        loop.call_later(0.3, stop_event.set)

    bookoo_client.on_scale_type_changed = _on_scale_type_changed
    # Started before lm_server registers with bluetoothd: a later bluetoothd restart drops that registration.
    bluez_watch = bluez_watchdog.BluezRestartWatch(on_restart=stop_event.set)
    bluez_watch.start()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    hci_monitor.start()
    await lm_server.start()
    bookoo_client.start()
    await web_server.start()
    ota.start_polling()
    if scale_caps.firmware_check:
        scale_fw.start_polling()
    try:
        from importlib.metadata import version as _pkg_ver
        _ble_deps = f"bleak={_pkg_ver('bleak')}, dbus-fast={_pkg_ver('dbus-fast')}"
    except Exception:
        _ble_deps = "bleak=?, dbus-fast=?"
    log.info(
        "%s <-> Linea Mini bridge running (adapter=%s, scale=%s, name=%s, %s)",
        scale_driver.display_name,
        adapter,
        scale_driver.scale_type,
        lm_server.advertise_name,
        _ble_deps,
    )

    try:
        await stop_event.wait()
    finally:
        log.info("Shutting down bridge...")
        await scale_fw.stop_polling()
        await ota.stop_polling()
        await web_server.stop()
        await bookoo_client.stop()
        await lm_server.stop()
        hci_monitor.stop()
        await bluez_watch.stop()
    if bluez_watch.restarted:
        raise SystemExit(bluez_watchdog.EXIT_CODE)  # systemd starts a fresh bridge
    if scale_switch:
        log.info("Restarting with the '%s' scale backend", scale_switch[-1])
        raise SystemExit(scale_registry.RESTART_EXIT_CODE)


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def cli() -> None:
    parser = argparse.ArgumentParser(
        description="Headless Raspberry Pi BLE bridge between BOOKOO scale and La Marzocco Linea Mini."
    )
    parser.add_argument(
        "--name",
        default=os.environ.get("ADVERTISE_NAME", acaia.DEFAULT_ADVERTISE_NAME),
        help="BLE local name to advertise (default: LMZ-BOOKOO)",
    )
    parser.add_argument(
        "--adapter",
        default=os.environ.get("ADAPTER", "hci0"),
        help="BlueZ HCI adapter name (default: hci0)",
    )
    parser.add_argument(
        "--bookoo-mac",
        default=os.environ.get("BOOKOO_MAC") or None,
        help="Optional scale MAC address to pin (leave blank to pair via Web Portal)",
    )
    parser.add_argument(
        "--scale-type",
        default=os.environ.get("SCALE_TYPE", "auto"),
        choices=list(scale_registry.scale_type_choices()),
        help="Scale backend: auto (default: bound scale type, bookoo if none) or a registered driver ID",
    )
    parser.add_argument(
        "--state-file",
        default=os.environ.get("STATE_FILE", "/var/lib/bookoo-lm-pi/state.json"),
        help="Path to persist auto-bound BOOKOO MAC and portal settings",
    )
    parser.add_argument(
        "--web-port",
        type=int,
        default=int(os.environ.get("WEB_PORT", "80")),
        help="HTTP Web Portal port (default: 80; 0 to disable)",
    )
    parser.add_argument(
        "--keepalive-when-off",
        action=argparse.BooleanOptionalAction,
        default=_parse_bool_env("KEEPALIVE_WHEN_OFF", default=True),
        help="Keep advertising and streaming 0.00g when BOOKOO is off (default: enabled)",
    )
    parser.add_argument(
        "--ble-debug",
        action="store_true",
        default=_parse_bool_env("BLE_DEBUG", default=False),
        help="Log raw BLE GATT reads, writes, 0x26 commands, and priority TX hex",
    )
    parser.add_argument(
        "--github-repo",
        default=os.environ.get("GITHUB_REPO", DEFAULT_GITHUB_REPO),
        help="GitHub owner/repo for 1-click OTA updates (default: BarYamin/bookoo-lm-pi)",
    )
    parser.add_argument(
        "--update-channel",
        default=os.environ.get("UPDATE_CHANNEL", DEFAULT_CHANNEL),
        choices=["stable", "beta"],
        help="GitHub Releases OTA channel: stable (default) or beta (includes prereleases)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=os.environ.get("LOG_LEVEL", "INFO").upper() == "DEBUG",
        help="Enable debug logging",
    )
    args = parser.parse_args()

    log_buffer = LogRingBuffer(capacity=400)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger().addHandler(log_buffer)

    asyncio.run(
        run_daemon(
            advertise_name=args.name,
            adapter=args.adapter,
            bookoo_mac=args.bookoo_mac,
            state_file=Path(args.state_file),
            web_port=args.web_port,
            keepalive_when_off=args.keepalive_when_off,
            ble_debug=args.ble_debug,
            github_repo=args.github_repo,
            update_channel=args.update_channel,
            log_buffer=log_buffer,
            scale_type_setting=args.scale_type,
        )
    )


if __name__ == "__main__":
    cli()
