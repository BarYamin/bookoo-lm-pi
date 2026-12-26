"""BlueZ GATT peripheral server and LE advertisement lifecycle for LMZ-BOOKOO."""

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Optional

from dbus_fast import BusType, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.errors import DBusError

from . import acaia_protocol as acaia
from .bluez_dbus import (
    ADAPTER_IFACE,
    ADV_PATH,
    APP_ROOT_PATH,
    BLUEZ_SERVICE,
    DBUS_OM_IFACE,
    DBUS_PROP_IFACE,
    DEFAULT_ADV_TX_POWER_DBM,
    DEVICE_IFACE,
    GATT_CHAR_IFACE,
    GATT_MANAGER_IFACE,
    GATT_SERVICE_IFACE,
    LE_ADV_IFACE,
    LE_ADV_MANAGER_IFACE,
    NOTIFY_PEER_CLOSE_DELAY_SEC,
    NOTIFY_SOCK_SNDBUF_BYTES,
    FastLmzAdvertisement,
    GattApplication,
    GattCharacteristic,
    GattService,
    LmzAdvertisement,
    NotifyGattCharacteristic,
    _short_uuid,
    build_hci_set_adv_data_cmd,
    build_lmz_adv_payloads,
    build_lunar_gatt_app,
)
from .state_machine import BridgeSession

log = logging.getLogger(__name__)

UNIDENTIFIED_SUBSCRIBE_TIMEOUT_SEC = 75.0
STANDBY_SHUTDOWN_DELAY_SEC = 5.0
SMART_STANDBY_DISCONNECT_GRACE_SEC = 5.0
PRIORITY_TX_HOLD_SEC = 0.25
PRIORITY_FRAME_GAP_SEC = 0.035
BOOKOO_RELAY_DELAY_SEC = 0.035
PRIORITY_EAGAIN_RETRIES = 2
PRIORITY_EAGAIN_BACKOFF_SEC = 0.025


class LineaMiniBluezServer:
    """Runs the BlueZ GATT peripheral & LE advertisement for LMZ-BOOKOO."""

    def __init__(
        self,
        session: BridgeSession,
        advertise_name: str = acaia.DEFAULT_ADVERTISE_NAME,
        adapter: str = "hci0",
        on_bookoo_tare: Optional[Callable[[], Awaitable[None]]] = None,
        on_bookoo_timer: Optional[Callable[[acaia.TimerAction, bool], Awaitable[None]]] = None,
        on_mini_disconnected: Optional[Callable[[], None]] = None,
        on_standby_shutdown: Optional[Callable[[], Awaitable[None]]] = None,
        exclude_disconnect_mac: Optional[Callable[[], Optional[str]]] = None,
        unidentified_timeout_sec: float = UNIDENTIFIED_SUBSCRIBE_TIMEOUT_SEC,
        standby_shutdown_delay_sec: float = STANDBY_SHUTDOWN_DELAY_SEC,
        smart_standby_disconnect_grace_sec: float = SMART_STANDBY_DISCONNECT_GRACE_SEC,
    ) -> None:
        self._session = session
        self._advertise_name = advertise_name.strip()[:20] or acaia.DEFAULT_ADVERTISE_NAME
        self._adapter_path = f"/org/bluez/{adapter}"
        self._on_bookoo_tare = on_bookoo_tare
        self._on_bookoo_timer = on_bookoo_timer
        self._on_mini_disconnected = on_mini_disconnected
        self._on_standby_shutdown = on_standby_shutdown
        self._exclude_disconnect_mac = exclude_disconnect_mac
        self._unidentified_timeout_sec = max(0.0, float(unidentified_timeout_sec))
        self._standby_shutdown_delay_sec = max(0.0, float(standby_shutdown_delay_sec))
        self._smart_standby_disconnect_grace_sec = max(0.0, float(smart_standby_disconnect_grace_sec))
        self._bookoo_offline_since: Optional[float] = None

        self._bus: Optional[MessageBus] = None
        self._adapter_props = None
        self._adv_mgr = None
        self._adapter_mac: Optional[str] = None
        self._notify_char: Optional[GattCharacteristic] = None
        self._adv: Optional[LmzAdvertisement] = None
        self._adv_registered = False
        self._mgmt_adv_active = False
        self._app_registered = False
        self._running = False
        self._adv_lock = asyncio.Lock()
        self._stream_task: Optional[asyncio.Task] = None
        self._priority_tx_task: Optional[asyncio.Task] = None
        self._priority_tx_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=32)
        self._priority_tx_until: float = 0.0
        self._last_rx_payload: bytes = b""
        self._last_rx_repeat_count: int = 0
        self._last_rx_window_start: float = 0.0
        self._info_task: Optional[asyncio.Task] = None
        self._unidentified_watchdog_task: Optional[asyncio.Task] = None
        self._standby_shutdown_task: Optional[asyncio.Task] = None
        self._readv_task: Optional[asyncio.Task] = None
        self._refresh_adv_task: Optional[asyncio.Task] = None
        self._adv_sync_task: Optional[asyncio.Task] = None

    @property
    def advertise_name(self) -> str:
        return self._advertise_name

    @property
    def adapter_mac(self) -> Optional[str]:
        return self._adapter_mac

    @property
    def is_advertising(self) -> bool:
        return self._adv_registered

    @property
    def notify_transport(self) -> str:
        if self._notify_char is None:
            return "idle"
        return self._notify_char.notify_transport

    async def set_advertise_name(self, new_name: str) -> str:
        clean = new_name.strip()[:20] or acaia.DEFAULT_ADVERTISE_NAME
        if clean == self._advertise_name:
            return clean
        self._advertise_name = clean
        async with self._adv_lock:
            if self._adapter_props is not None:
                try:
                    await self._adapter_props.call_set(ADAPTER_IFACE, "Alias", Variant("s", clean))
                except Exception as exc:
                    log.warning("Could not update BlueZ Alias: %s", exc)
            if self._adv_mgr is not None and self._adv_registered:
                await self._unregister_advertisement_locked()
                if self._session.should_advertise():
                    await self._register_advertisement_locked()
        return clean

    async def sync_advertising(self) -> None:
        """Aligns BlueZ LE advertising with Smart Standby / Pairing / Keepalive state."""
        if not self._running or self._adv_mgr is None:
            return
        want_adv = self._session.should_advertise()
        if want_adv == self._adv_registered:
            return
        async with self._adv_lock:
            if not self._running or self._adv_mgr is None:
                return
            want_adv = self._session.should_advertise()
            if want_adv and not self._adv_registered:
                await self._register_advertisement_locked()
            elif not want_adv and self._adv_registered:
                await self._unregister_advertisement_locked()
                log.info(
                    "Smart Standby: BOOKOO offline — paused advertising '%s'",
                    self._advertise_name,
                )

    async def start(self) -> None:
        self._running = True
        try:
            self._bus = await MessageBus(bus_type=BusType.SYSTEM, negotiate_unix_fd=True).connect()
        except Exception as exc:
            log.warning("System D-Bus unix FD negotiation failed (%s) — falling back to PropertiesChanged", exc)
            self._bus = await MessageBus(bus_type=BusType.SYSTEM).connect()

        introspection = await self._bus.introspect(BLUEZ_SERVICE, self._adapter_path)
        adapter_obj = self._bus.get_proxy_object(BLUEZ_SERVICE, self._adapter_path, introspection)
        adapter_props = adapter_obj.get_interface(DBUS_PROP_IFACE)
        gatt_mgr = adapter_obj.get_interface(GATT_MANAGER_IFACE)
        adv_mgr = adapter_obj.get_interface(LE_ADV_MANAGER_IFACE)
        self._adapter_props = adapter_props
        self._adv_mgr = adv_mgr

        # Ensure adapter is powered and has friendly alias set to LMZ-BOOKOO
        await adapter_props.call_set(ADAPTER_IFACE, "Powered", Variant("b", True))
        await adapter_props.call_set(ADAPTER_IFACE, "Alias", Variant("s", self._advertise_name))
        mac_var = await adapter_props.call_get(ADAPTER_IFACE, "Address")
        adapter_mac = str(mac_var.value) if mac_var else None
        self._adapter_mac = adapter_mac

        app, notify_char = build_lunar_gatt_app(
            session=self._session,
            adapter_mac=adapter_mac,
            on_write_bytes=self._handle_write,
            on_start_notify=self._handle_start_notify,
            on_stop_notify=self._handle_stop_notify,
        )
        self._notify_char = notify_char

        # Export entire ObjectManager tree onto system D-Bus
        self._bus.export(app.path, app)
        for svc in app.services:
            self._bus.export(svc.path, svc)
            for ch in svc.characteristics:
                self._bus.export(ch.path, ch)

        await gatt_mgr.call_register_application(APP_ROOT_PATH, {})
        self._app_registered = True
        log.info("Registered Lunar 2021 GATT services on %s (Static Public MAC: %s)", self._adapter_path, adapter_mac)

        if self._session.should_advertise():
            async with self._adv_lock:
                await self._register_advertisement_locked()
        else:
            log.info(
                "Smart Standby: waiting for BOOKOO (or Pairing Mode) before advertising '%s'",
                self._advertise_name,
            )

        self._stream_task = asyncio.create_task(self._stream_loop(), name="lm-weight-stream")
        self._priority_tx_task = asyncio.create_task(self._priority_tx_loop(), name="lm-priority-tx")
        self._adv_sync_task = asyncio.create_task(self._adv_sync_loop(), name="lm-adv-sync")

    def _adapter_index(self) -> str:
        tail = self._adapter_path.rsplit("hci", 1)[-1]
        return tail if tail.isdigit() else "0"

    async def _unregister_mgmt_adv(self) -> None:
        idx = self._adapter_index()
        try:
            proc = await asyncio.create_subprocess_exec(
                "btmgmt",
                "--index",
                idx,
                "rm-adv",
                "1",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.communicate()
        except FileNotFoundError:
            pass
        except Exception as exc:
            log.debug("btmgmt rm-adv warning: %s", exc)
        self._mgmt_adv_active = False

    async def _register_mgmt_adv(self) -> bool:
        """Registers exact LMZ Lunar ADV_IND (Flags+TXPower+Name+Mfg0x4242) + SCAN_RSP (ISSC UUID) at 100ms."""
        adv_bytes, rsp_bytes = build_lmz_adv_payloads(self._advertise_name)
        adv_hex = adv_bytes.hex()
        rsp_hex = rsp_bytes.hex()
        idx = self._adapter_index()

        # Prefer explicit Flags 0x06 + kernel TX Power (-c -p); fallback to kernel-managed Flags (-c -g -p).
        attempts = (
            (["-c", "-p"], adv_hex),
            (["-c", "-g", "-p"], adv_bytes[3:].hex()),
        )
        for flags, data_hex in attempts:
            cmds = (
                ["btmgmt", "--index", idx, "rm-adv", "1"],
                ["btmgmt", "--index", idx, "add-ext-adv-params", *flags, "-r", "0xa0", "-x", "0xf0", "1"],
                ["btmgmt", "--index", idx, "add-ext-adv-data", "-d", data_hex, "-s", rsp_hex, "1"],
            )
            ok = True
            for step_idx, cmd in enumerate(cmds):
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                except FileNotFoundError:
                    log.debug("btmgmt not installed — falling back to BlueZ D-Bus LEAdvertisement1")
                    return False
                out, err = await proc.communicate()
                if step_idx > 0 and proc.returncode != 0:
                    log.warning(
                        "btmgmt %s (%s) failed (rc=%s): %s %s",
                        cmd[3],
                        " ".join(flags),
                        proc.returncode,
                        out.decode(errors="replace").strip(),
                        err.decode(errors="replace").strip(),
                    )
                    ok = False
                    break
            if ok:
                txp_label = "TXPower(hw)"
                hci_cmd = build_hci_set_adv_data_cmd(idx, adv_bytes, DEFAULT_ADV_TX_POWER_DBM)
                if hci_cmd is not None:
                    try:
                        hproc = await asyncio.create_subprocess_exec(
                            *hci_cmd,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        _, herr = await hproc.communicate()
                        if hproc.returncode == 0:
                            txp_label = f"TXPower={DEFAULT_ADV_TX_POWER_DBM}dBm"
                        else:
                            log.warning(
                                "hcitool TXPower override failed (rc=%s): %s",
                                hproc.returncode,
                                herr.decode(errors="replace").strip(),
                            )
                    except FileNotFoundError:
                        log.debug("hcitool not installed — keeping kernel hardware TX Power")
                    except Exception as exc:
                        log.warning("hcitool TXPower override skipped: %s", exc)
                self._adv_registered = True
                self._mgmt_adv_active = True
                log.info(
                    "Advertising '%s' (MGMT ADV_IND=Flags+%s+Name+Mfg0x4242, SCAN_RSP=ISSC-UUID, interval=100ms) — ready for Linea Mini",
                    self._advertise_name,
                    txp_label,
                )
                return True
        return False

    async def _register_advertisement_locked(self) -> None:
        adv_mgr = self._adv_mgr
        if adv_mgr is None or self._bus is None:
            return

        if await self._register_mgmt_adv():
            return

        def _on_released() -> None:
            self._adv_registered = False
            if self._running and self._session.should_advertise() and (
                self._readv_task is None or self._readv_task.done()
            ):
                self._readv_task = asyncio.create_task(self._reregister_adv_soon())

        # Linea Mini BLE scan filters require the ISSC 49535343-... ServiceUUID in the advertisement.
        # Prefer 100-150 ms fast interval (matches real Lunar 2021) with automatic fallback.
        candidates = (
            (FastLmzAdvertisement, True, "100ms"),
            (LmzAdvertisement, True, "default"),
            (LmzAdvertisement, False, "default"),
        )
        for idx, (adv_cls, include_uuid, interval_lbl) in enumerate(candidates):
            if self._adv is not None:
                try:
                    self._bus.unexport(ADV_PATH, self._adv)
                except Exception:
                    pass
            adv = adv_cls(
                local_name=self._advertise_name,
                include_service_uuid=include_uuid,
                on_released=_on_released,
            )
            self._adv = adv
            self._bus.export(ADV_PATH, adv)
            try:
                await adv_mgr.call_register_advertisement(ADV_PATH, {})
                self._adv_registered = True
                log.info(
                    "Advertising '%s' (Mfg 0x4242 '01', ServiceUUID=%s, interval=%s) — ready for Linea Mini",
                    self._advertise_name,
                    include_uuid,
                    interval_lbl,
                )
                return
            except DBusError as exc:
                log.warning(
                    "RegisterAdvertisement (ServiceUUID=%s, interval=%s) failed: %s",
                    include_uuid,
                    interval_lbl,
                    exc,
                )
                if idx == len(candidates) - 1:
                    raise

    async def _unregister_advertisement_locked(self) -> None:
        if self._mgmt_adv_active:
            await self._unregister_mgmt_adv()
        if self._adv_mgr is not None and self._adv_registered and self._adv is not None:
            try:
                await self._adv_mgr.call_unregister_advertisement(ADV_PATH)
            except Exception as exc:
                log.debug("UnregisterAdvertisement warning: %s", exc)
        if self._adv is not None and self._bus is not None:
            try:
                self._bus.unexport(ADV_PATH, self._adv)
            except Exception:
                pass
            self._adv = None
        self._adv_registered = False

    async def _reregister_adv_soon(self) -> None:
        await asyncio.sleep(2.0)
        if self._running and self._session.should_advertise() and not self._adv_registered:
            try:
                async with self._adv_lock:
                    if self._running and self._session.should_advertise() and not self._adv_registered:
                        await self._register_advertisement_locked()
            except Exception as exc:
                log.error("Failed to re-register advertisement: %s", exc)

    async def check_smart_standby_disconnect(self, now: Optional[float] = None) -> bool:
        """Drops a zombie Linea Mini link if BOOKOO stays offline in Smart Standby."""
        ts = time.monotonic() if now is None else now
        if (
            not self._running
            or not self._session.subscribed
            or self._session.should_advertise()
            or self._session.brew_by_time_active
        ):
            self._bookoo_offline_since = None
            return False
        if self._bookoo_offline_since is None:
            self._bookoo_offline_since = ts
            if self._smart_standby_disconnect_grace_sec > 0.0:
                return False
        if (ts - self._bookoo_offline_since) < self._smart_standby_disconnect_grace_sec:
            return False
        self._bookoo_offline_since = None
        disconnected = await self._disconnect_stale_centrals()
        if disconnected:
            log.info(
                "Smart Standby: BOOKOO offline for %.0fs — disconnected Linea Mini (%s) so BBW won't stall and BLE radio can reconnect to BOOKOO",
                self._smart_standby_disconnect_grace_sec,
                ", ".join(disconnected),
            )
        else:
            log.info(
                "Smart Standby: BOOKOO offline for %.0fs — resetting stale Linea Mini session",
                self._smart_standby_disconnect_grace_sec,
            )
            if self._notify_char is not None:
                self._notify_char.stop_notify()
            else:
                self._handle_stop_notify()
        return True

    async def _adv_sync_loop(self) -> None:
        while self._running:
            try:
                await self.sync_advertising()
                await self.check_smart_standby_disconnect()
            except Exception as exc:
                log.debug("Advertising sync warning: %s", exc)
            await asyncio.sleep(0.5)

    async def stop(self) -> None:
        self._running = False
        for task in (
            self._stream_task,
            self._priority_tx_task,
            self._info_task,
            self._unidentified_watchdog_task,
            self._standby_shutdown_task,
            self._readv_task,
            self._refresh_adv_task,
            self._adv_sync_task,
        ):
            if task and not task.done():
                task.cancel()
        if self._notify_char is not None:
            self._notify_char.close_notify_channel()
        if self._mgmt_adv_active:
            await self._unregister_mgmt_adv()
        if self._bus is not None:
            try:
                introspection = await self._bus.introspect(BLUEZ_SERVICE, self._adapter_path)
                adapter_obj = self._bus.get_proxy_object(BLUEZ_SERVICE, self._adapter_path, introspection)
                if self._adv_registered and self._adv is not None:
                    adv_mgr = adapter_obj.get_interface(LE_ADV_MANAGER_IFACE)
                    await adv_mgr.call_unregister_advertisement(ADV_PATH)
                if self._app_registered:
                    gatt_mgr = adapter_obj.get_interface(GATT_MANAGER_IFACE)
                    await gatt_mgr.call_unregister_application(APP_ROOT_PATH)
            except Exception as exc:
                log.debug("Cleanup warning: %s", exc)
            finally:
                self._bus.disconnect()
                self._bus = None
        self._adv_registered = False
        self._app_registered = False
        log.info("Stopped Linea Mini GATT server")

    def _handle_start_notify(self) -> None:
        log.info("BLE central subscribed to 1E4D notifications")
        if self._standby_shutdown_task and not self._standby_shutdown_task.done():
            self._standby_shutdown_task.cancel()
            log.info("Cancelled pending BOOKOO standby shutdown (Linea Mini reconnected)")
        if self._refresh_adv_task and not self._refresh_adv_task.done():
            self._refresh_adv_task.cancel()
        self._session.on_mini_subscribed()
        if self._info_task and not self._info_task.done():
            self._info_task.cancel()
        self._info_task = asyncio.create_task(self._send_unsolicited_info_delayed())
        if self._unidentified_watchdog_task and not self._unidentified_watchdog_task.done():
            self._unidentified_watchdog_task.cancel()
        if self._unidentified_timeout_sec > 0:
            self._unidentified_watchdog_task = asyncio.create_task(self._unidentified_client_watchdog())

    def _handle_stop_notify(self) -> None:
        log.info("BLE central unsubscribed / disconnected — refreshing BLE advertising")
        was_standby = self._session.paired and self._session.stop_stream_received
        if self._info_task and not self._info_task.done():
            self._info_task.cancel()
        if self._unidentified_watchdog_task and not self._unidentified_watchdog_task.done():
            self._unidentified_watchdog_task.cancel()
        if self._standby_shutdown_task and not self._standby_shutdown_task.done():
            self._standby_shutdown_task.cancel()
        self._session.on_mini_unsubscribed()
        self._bookoo_offline_since = None
        self._priority_tx_until = 0.0
        while not self._priority_tx_queue.empty():
            try:
                self._priority_tx_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        if self._on_mini_disconnected and self._session.should_advertise():
            self._on_mini_disconnected()
        if (
            was_standby
            and self._session.auto_shutdown_on_standby
            and self._on_standby_shutdown is not None
        ):
            log.info(
                "Linea Mini standby detected (LM_STOP_STREAM + disconnect) — powering off BOOKOO in %.0fs unless Mini reconnects",
                self._standby_shutdown_delay_sec,
            )
            self._standby_shutdown_task = asyncio.create_task(self._standby_shutdown_delayed())
        if self._refresh_adv_task and not self._refresh_adv_task.done():
            self._refresh_adv_task.cancel()
        self._refresh_adv_task = asyncio.create_task(self._refresh_advertisement_after_disconnect())

    async def _standby_shutdown_delayed(self) -> None:
        """Waits briefly after LM_STOP_STREAM + disconnect before powering off BOOKOO."""
        try:
            if self._standby_shutdown_delay_sec > 0:
                await asyncio.sleep(self._standby_shutdown_delay_sec)
        except asyncio.CancelledError:
            return
        if not self._running or self._session.subscribed or not self._session.auto_shutdown_on_standby:
            return
        if self._on_standby_shutdown is not None:
            try:
                await self._on_standby_shutdown()
            except Exception as exc:
                log.warning("BOOKOO standby auto-shutdown failed: %s", exc)

    async def _unidentified_client_watchdog(self) -> None:
        """Disconnects stale BLE centrals that subscribe to 1E4D without sending IDENTIFY."""
        try:
            await asyncio.sleep(self._unidentified_timeout_sec)
        except asyncio.CancelledError:
            return
        if not self._running or not self._session.subscribed or self._session.paired:
            return
        disconnected = await self._disconnect_stale_centrals()
        if disconnected:
            log.warning(
                "Unidentified BLE client held 1E4D for %ds without IDENTIFY — disconnected stale central(s): %s",
                int(self._unidentified_timeout_sec),
                ", ".join(disconnected),
            )
        else:
            log.warning(
                "Unidentified BLE client held 1E4D for %ds without IDENTIFY (no BlueZ peer connected) — resetting session & advertising",
                int(self._unidentified_timeout_sec),
            )
            if self._notify_char is not None:
                self._notify_char.stop_notify()
            else:
                self._handle_stop_notify()

    async def _disconnect_stale_centrals(self) -> list[str]:
        """Disconnects connected BlueZ Device1 peers on our adapter except the BOOKOO scale."""
        if self._bus is None:
            return []
        excluded: Optional[str] = None
        if self._exclude_disconnect_mac is not None:
            raw = self._exclude_disconnect_mac()
            excluded = raw.strip().upper() if raw else None

        disconnected: list[str] = []
        prefix = f"{self._adapter_path}/dev_"
        try:
            root_intro = await self._bus.introspect(BLUEZ_SERVICE, "/")
            root_obj = self._bus.get_proxy_object(BLUEZ_SERVICE, "/", root_intro)
            om = root_obj.get_interface(DBUS_OM_IFACE)
            managed = await om.call_get_managed_objects()
        except Exception as exc:
            log.warning("Could not enumerate BlueZ devices for stale-client cleanup: %s", exc)
            return disconnected

        for obj_path, ifaces in managed.items():
            if not str(obj_path).startswith(prefix):
                continue
            dev_props = ifaces.get(DEVICE_IFACE)
            if not dev_props:
                continue
            connected_var = dev_props.get("Connected")
            connected = bool(connected_var.value if hasattr(connected_var, "value") else connected_var)
            if not connected:
                continue
            addr_var = dev_props.get("Address")
            addr = str(addr_var.value if hasattr(addr_var, "value") else (addr_var or "")).strip().upper()
            name_var = dev_props.get("Name") or dev_props.get("Alias")
            name = str(name_var.value if hasattr(name_var, "value") else (name_var or "")).strip()
            if excluded and addr == excluded:
                continue
            if name.upper().startswith("BOOKOO"):
                continue
            try:
                dev_intro = await self._bus.introspect(BLUEZ_SERVICE, obj_path)
                dev_obj = self._bus.get_proxy_object(BLUEZ_SERVICE, obj_path, dev_intro)
                dev_iface = dev_obj.get_interface(DEVICE_IFACE)
                await dev_iface.call_disconnect()
                disconnected.append(f"{addr} ({name})" if name else (addr or str(obj_path)))
            except Exception as exc:
                log.warning("Failed to disconnect stale central %s: %s", addr or obj_path, exc)
        return disconnected

    async def _refresh_advertisement_after_disconnect(self) -> None:
        """Forces BlueZ/CYW43436 to re-enable HCI LE advertising right after a central disconnects."""
        await asyncio.sleep(0.2)
        if not self._running or self._session.subscribed or self._adv_mgr is None:
            return
        if not self._session.should_advertise():
            return
        try:
            async with self._adv_lock:
                if not self._running or self._session.subscribed or not self._session.should_advertise():
                    return
                await self._unregister_advertisement_locked()
                await asyncio.sleep(0.1)
                await self._register_advertisement_locked()
        except Exception as exc:
            log.warning("Failed to refresh BLE advertising after disconnect: %s", exc)

    async def _send_unsolicited_info_delayed(self) -> None:
        await asyncio.sleep(0.15)
        frame = self._session.unsolicited_info_if_needed()
        if frame and self._notify_char:
            self._priority_tx_until = max(self._priority_tx_until, time.monotonic() + PRIORITY_TX_HOLD_SEC)
            if self._session.ble_debug:
                log.info("BLE TX 1E4D INFO [%dB]: %s", len(frame), frame.hex(" ").upper())
            self._notify_char.send_notification(frame, priority=True)

    def push_status_update(self) -> bool:
        """Pushes a priority MSG_STATUS (0x08) update (e.g. live BOOKOO battery %) to a paired Linea Mini."""
        frame = self._session.build_status_notification_if_paired()
        if not frame or self._notify_char is None:
            return False
        self._enqueue_priority_frames([frame])
        return True

    def _enqueue_priority_frames(self, frames: list[bytes]) -> None:
        if not frames or self._notify_char is None:
            return
        now = time.monotonic()
        hold = PRIORITY_TX_HOLD_SEC + PRIORITY_FRAME_GAP_SEC * max(0, len(frames) - 1)
        self._priority_tx_until = max(self._priority_tx_until, now + hold)
        if self._priority_tx_task is None or self._priority_tx_task.done():
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                for frame in frames:
                    if self._session.ble_debug:
                        log.info("BLE TX 1E4D [%dB]: %s", len(frame), frame.hex(" ").upper())
                    self._notify_char.send_notification(frame, priority=True)
                return
            if self._running:
                self._priority_tx_task = asyncio.create_task(self._priority_tx_loop(), name="lm-priority-tx")
        for frame in frames:
            if self._priority_tx_queue.full():
                try:
                    self._priority_tx_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            self._priority_tx_queue.put_nowait(frame)

    async def _priority_tx_loop(self) -> None:
        """Emits priority 1E4D responses (STATUS, ACK, post-tare 0.00g) paced so BlueZ never coalesces them."""
        while self._running:
            frame = await self._priority_tx_queue.get()
            if not self._session.subscribed or self._notify_char is None:
                continue
            self._priority_tx_until = max(
                self._priority_tx_until,
                time.monotonic() + PRIORITY_TX_HOLD_SEC,
            )
            if self._session.ble_debug:
                log.info("BLE TX 1E4D [%dB]: %s", len(frame), frame.hex(" ").upper())
            sent = self._notify_char.send_notification(frame, priority=True)
            retries = 0
            while not sent and retries < PRIORITY_EAGAIN_RETRIES and self._running and self._session.subscribed:
                retries += 1
                await asyncio.sleep(PRIORITY_EAGAIN_BACKOFF_SEC)
                if self._notify_char is None:
                    break
                sent = self._notify_char.send_notification(frame, priority=True)
            if not self._priority_tx_queue.empty():
                await asyncio.sleep(PRIORITY_FRAME_GAP_SEC)

    def _track_rx_retries(self, payload: bytes) -> None:
        now = time.monotonic()
        if payload and payload == self._last_rx_payload and (now - self._last_rx_window_start) <= 4.0:
            self._last_rx_repeat_count += 1
            if self._last_rx_repeat_count in (3, 5):
                transport = self.notify_transport
                eagain = self._notify_char.notify_eagain_count if self._notify_char else 0
                log.warning(
                    "Linea Mini retried command [%s] %dx in %.1fs (1E4D transport=%s, eagain=%d) — notifications may be delayed",
                    payload.hex(" ").upper(),
                    self._last_rx_repeat_count,
                    now - self._last_rx_window_start,
                    transport,
                    eagain,
                )
        else:
            self._last_rx_payload = payload
            self._last_rx_repeat_count = 1
            self._last_rx_window_start = now

    async def _delayed_bookoo_relay(self, delay_sec: float, fn: Callable[..., Awaitable[Any]], *args: Any) -> None:
        if delay_sec > 0.0:
            await asyncio.sleep(delay_sec)
        await fn(*args)

    def _handle_write(self, payload: bytes) -> None:
        self._track_rx_retries(payload)
        actions = self._session.on_mini_write(payload)
        if self._session.paired and self._unidentified_watchdog_task and not self._unidentified_watchdog_task.done():
            self._unidentified_watchdog_task.cancel()
        if actions.notify_frames:
            self._enqueue_priority_frames(actions.notify_frames)
        relay_delay = BOOKOO_RELAY_DELAY_SEC if actions.notify_frames else 0.0
        if actions.send_bookoo_tare and self._on_bookoo_tare:
            asyncio.create_task(self._delayed_bookoo_relay(relay_delay, self._on_bookoo_tare))
        if actions.send_bookoo_timer is not None and self._on_bookoo_timer:
            asyncio.create_task(
                self._delayed_bookoo_relay(
                    relay_delay,
                    self._on_bookoo_timer,
                    actions.send_bookoo_timer,
                    actions.reset_before_start,
                )
            )

    def _should_yield_stream_to_priority(self, now: Optional[float] = None) -> bool:
        ts = time.monotonic() if now is None else now
        return ts < self._priority_tx_until or not self._priority_tx_queue.empty()

    async def _stream_loop(self) -> None:
        while self._running:
            if self._notify_char and not self._should_yield_stream_to_priority():
                for frame in self._session.next_stream_frames():
                    self._notify_char.send_notification(frame)
            await asyncio.sleep(self._session.effective_stream_interval_ms() / 1000.0)
