"""BlueZ D-Bus GATT Server and LE Advertisement emulating a La Marzocco Connected Scale."""

import asyncio
import logging
import socket
import time
from typing import Any, Awaitable, Callable, Optional

from dbus_fast import BusType, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.errors import DBusError
from dbus_fast.service import PropertyAccess, ServiceInterface, dbus_property, method

from . import acaia_protocol as acaia
from .state_machine import BridgeSession

log = logging.getLogger(__name__)

BLUEZ_SERVICE = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
GATT_MANAGER_IFACE = "org.bluez.GattManager1"
LE_ADV_MANAGER_IFACE = "org.bluez.LEAdvertisingManager1"
GATT_SERVICE_IFACE = "org.bluez.GattService1"
GATT_CHAR_IFACE = "org.bluez.GattCharacteristic1"
LE_ADV_IFACE = "org.bluez.LEAdvertisement1"
DBUS_OM_IFACE = "org.freedesktop.DBus.ObjectManager"
DBUS_PROP_IFACE = "org.freedesktop.DBus.Properties"

APP_ROOT_PATH = "/com/bookoolm/bridge"
ADV_PATH = "/com/bookoolm/bridge/advertisement0"
UNIDENTIFIED_SUBSCRIBE_TIMEOUT_SEC = 75.0
STANDBY_SHUTDOWN_DELAY_SEC = 5.0
SMART_STANDBY_DISCONNECT_GRACE_SEC = 5.0
PRIORITY_TX_HOLD_SEC = 0.25
PRIORITY_FRAME_GAP_SEC = 0.035
BOOKOO_RELAY_DELAY_SEC = 0.035
NOTIFY_SOCK_SNDBUF_BYTES = 4096
NOTIFY_PEER_CLOSE_DELAY_SEC = 0.5
PRIORITY_EAGAIN_RETRIES = 2
PRIORITY_EAGAIN_BACKOFF_SEC = 0.025
DEFAULT_ADV_TX_POWER_DBM = 0


class GattService(ServiceInterface):
    """Exported org.bluez.GattService1 object."""

    def __init__(self, path: str, uuid: str, primary: bool = True) -> None:
        super().__init__(GATT_SERVICE_IFACE)
        self.path = path
        self._uuid = uuid
        self._primary = primary
        self.characteristics: list["GattCharacteristic"] = []

    def add_characteristic(self, ch: "GattCharacteristic") -> "GattCharacteristic":
        self.characteristics.append(ch)
        return ch

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return self._uuid

    @dbus_property(access=PropertyAccess.READ)
    def Primary(self) -> "b":
        return self._primary

    def get_properties(self) -> dict:
        return {
            GATT_SERVICE_IFACE: {
                "UUID": Variant("s", self._uuid),
                "Primary": Variant("b", self._primary),
            }
        }


class GattCharacteristic(ServiceInterface):
    """Exported org.bluez.GattCharacteristic1 object."""

    def __init__(
        self,
        path: str,
        service_path: str,
        uuid: str,
        flags: list,
        read_cb: Optional[Callable[[], bytes]] = None,
        write_cb: Optional[Callable[[bytes], None]] = None,
        start_notify_cb: Optional[Callable[[], None]] = None,
        stop_notify_cb: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(GATT_CHAR_IFACE)
        self.path = path
        self._service_path = service_path
        self._uuid = uuid
        self._flags = list(flags)
        self._value = b""
        self._notifying = False
        self._read_cb = read_cb
        self._write_cb = write_cb
        self._start_notify_cb = start_notify_cb
        self._stop_notify_cb = stop_notify_cb

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return self._uuid

    @dbus_property(access=PropertyAccess.READ)
    def Service(self) -> "o":
        return self._service_path

    @dbus_property(access=PropertyAccess.READ)
    def Flags(self) -> "as":
        return self._flags

    @dbus_property(access=PropertyAccess.READ)
    def Value(self) -> "ay":
        return self._value

    @dbus_property(access=PropertyAccess.READ)
    def Notifying(self) -> "b":
        return self._notifying

    @method()
    def ReadValue(self, options: "a{sv}") -> "ay":
        return self.read_value(options)

    def read_value(self, options: dict) -> bytes:
        offset = 0
        if "offset" in options:
            offset = int(options["offset"].value)
        raw = self._read_cb() if self._read_cb else self._value
        return raw[offset:] if offset < len(raw) else b""

    @method()
    def WriteValue(self, value: "ay", options: "a{sv}") -> "":
        self.write_value(value, options)

    def write_value(self, value: bytes, options: dict) -> None:
        payload = bytes(value)
        self._value = payload
        if self._write_cb:
            self._write_cb(payload)

    @method()
    def StartNotify(self) -> "":
        self.start_notify()

    def start_notify(self) -> None:
        if self._notifying:
            return
        self._notifying = True
        if self._start_notify_cb:
            self._start_notify_cb()

    @method()
    def StopNotify(self) -> "":
        self.stop_notify()

    def stop_notify(self) -> None:
        if not self._notifying:
            return
        self._notifying = False
        if self._stop_notify_cb:
            self._stop_notify_cb()

    def send_notification(self, data: bytes, *, priority: bool = False) -> bool:
        if not self._notifying:
            return False
        self._value = data
        try:
            self.emit_properties_changed({"Value": data})
            return True
        except Exception as exc:
            log.debug("Notification emit skipped: %s", exc)
            return False

    @property
    def notify_transport(self) -> str:
        return "dbus-prop" if self._notifying else "idle"

    @property
    def notify_eagain_count(self) -> int:
        return 0

    def close_notify_channel(self) -> None:
        return None

    def get_properties(self) -> dict:
        return {
            GATT_CHAR_IFACE: {
                "Service": Variant("o", self._service_path),
                "UUID": Variant("s", self._uuid),
                "Flags": Variant("as", self._flags),
                "Notifying": Variant("b", self._notifying),
            }
        }


class NotifyGattCharacteristic(GattCharacteristic):
    """GATT characteristic supporting BlueZ AcquireNotify (direct SOCK_SEQPACKET fd) with StartNotify fallback."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._notify_sock: Optional[socket.socket] = None
        self._notify_reader_fd: Optional[int] = None
        self._notify_mtu: int = 23
        self._eagain_count: int = 0
        self._last_eagain_log: float = 0.0
        self._pending_peer_socks: set[socket.socket] = set()

    @property
    def notify_transport(self) -> str:
        if self._notify_sock is not None:
            return "direct-fd"
        return "dbus-prop" if self._notifying else "idle"

    @property
    def notify_eagain_count(self) -> int:
        return self._eagain_count

    @dbus_property(access=PropertyAccess.READ)
    def NotifyAcquired(self) -> "b":
        return self._notify_sock is not None

    @method()
    def AcquireNotify(self, options: "a{sv}") -> "hq":
        return self.acquire_notify(options)

    def acquire_notify(self, options: dict) -> list[int]:
        raw_mtu = options.get("mtu") if isinstance(options, dict) else None
        try:
            mtu_val = int(raw_mtu.value if hasattr(raw_mtu, "value") else (raw_mtu or 23))
        except (TypeError, ValueError):
            mtu_val = 23
        mtu = max(23, min(517, mtu_val))

        if self._notify_sock is not None or self._notifying:
            self._release_notify_sock(notify_stop=True)

        local_sock, peer_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        local_sock.setblocking(False)
        peer_sock.setblocking(False)
        try:
            local_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, NOTIFY_SOCK_SNDBUF_BYTES)
        except OSError:
            pass

        self._notify_sock = local_sock
        self._notify_mtu = mtu
        self._notifying = True
        self._eagain_count = 0
        self._pending_peer_socks.add(peer_sock)

        try:
            loop = asyncio.get_running_loop()
            fd_num = local_sock.fileno()
            loop.add_reader(fd_num, self._on_notify_sock_readable)
            self._notify_reader_fd = fd_num
            loop.call_later(NOTIFY_PEER_CLOSE_DELAY_SEC, self._close_peer_sock, peer_sock)
        except RuntimeError:
            pass

        log.info("BLE 1E4D AcquireNotify granted (MTU=%d, direct SOCK_SEQPACKET fd)", mtu)
        if self._start_notify_cb:
            self._start_notify_cb()
        return [peer_sock.fileno(), mtu]

    def _close_peer_sock(self, peer_sock: socket.socket) -> None:
        self._pending_peer_socks.discard(peer_sock)
        try:
            peer_sock.close()
        except OSError:
            pass

    def _on_notify_sock_readable(self) -> None:
        sock = self._notify_sock
        if sock is None:
            return
        try:
            data = sock.recv(1)
            if not data:
                self._release_notify_sock(notify_stop=True)
        except BlockingIOError:
            return
        except OSError:
            self._release_notify_sock(notify_stop=True)

    def _release_notify_sock(self, *, notify_stop: bool) -> None:
        if self._notify_reader_fd is not None:
            try:
                asyncio.get_running_loop().remove_reader(self._notify_reader_fd)
            except (RuntimeError, ValueError, OSError):
                pass
            self._notify_reader_fd = None
        sock = self._notify_sock
        self._notify_sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        was_notifying = self._notifying
        self._notifying = False
        if notify_stop and was_notifying and self._stop_notify_cb:
            self._stop_notify_cb()

    def close_notify_channel(self) -> None:
        self._release_notify_sock(notify_stop=False)
        for sock in list(self._pending_peer_socks):
            self._close_peer_sock(sock)

    def start_notify(self) -> None:
        if self._notify_sock is not None:
            raise DBusError("org.bluez.Error.NotPermitted", "Notify already acquired")
        super().start_notify()

    def stop_notify(self) -> None:
        if self._notify_sock is not None:
            self._release_notify_sock(notify_stop=True)
            return
        super().stop_notify()

    def send_notification(self, data: bytes, *, priority: bool = False) -> bool:
        if not self._notifying:
            return False
        sock = self._notify_sock
        if sock is not None:
            self._value = data
            try:
                sock.send(data)
                return True
            except BlockingIOError:
                self._eagain_count += 1
                now = time.monotonic()
                if priority or (now - self._last_eagain_log) >= 2.0:
                    self._last_eagain_log = now
                    log.warning(
                        "BLE 1E4D direct socket full (EAGAIN #%d, priority=%s) — dropping stale frame",
                        self._eagain_count,
                        priority,
                    )
                return False
            except OSError as exc:
                log.info("BLE 1E4D direct notify socket closed by BlueZ: %s", exc)
                self._release_notify_sock(notify_stop=True)
                return False
        return super().send_notification(data, priority=priority)

    def get_properties(self) -> dict:
        props = super().get_properties()
        props[GATT_CHAR_IFACE]["NotifyAcquired"] = Variant("b", self._notify_sock is not None)
        return props


class GattApplication(ServiceInterface):
    """Exported org.freedesktop.DBus.ObjectManager root for BlueZ GattManager1."""

    def __init__(self, path: str = APP_ROOT_PATH) -> None:
        super().__init__(DBUS_OM_IFACE)
        self.path = path
        self.services: list[GattService] = []

    def add_service(self, svc: GattService) -> GattService:
        self.services.append(svc)
        return svc

    @method()
    def GetManagedObjects(self) -> "a{oa{sa{sv}}}":
        return self.get_managed_objects()

    def get_managed_objects(self) -> dict:
        managed = {}
        for svc in self.services:
            managed[svc.path] = svc.get_properties()
            for ch in svc.characteristics:
                managed[ch.path] = ch.get_properties()
        return managed


class LmzAdvertisement(ServiceInterface):
    """Exported org.bluez.LEAdvertisement1 broadcasting LMZ-BOOKOO + Mfg 0x4242 '01'."""

    def __init__(
        self,
        local_name: str = acaia.DEFAULT_ADVERTISE_NAME,
        include_service_uuid: bool = True,
        on_released: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(LE_ADV_IFACE)
        self._local_name = local_name[:20]
        self._include_service_uuid = include_service_uuid
        self._on_released = on_released

    @dbus_property(access=PropertyAccess.READ)
    def Type(self) -> "s":
        return "peripheral"

    @dbus_property(access=PropertyAccess.READ)
    def LocalName(self) -> "s":
        return self._local_name

    @dbus_property(access=PropertyAccess.READ)
    def ServiceUUIDs(self) -> "as":
        return [acaia.SERVICE_UUID] if self._include_service_uuid else []

    @dbus_property(access=PropertyAccess.READ)
    def ManufacturerData(self) -> "a{qv}":
        return {
            acaia.ACAIA_MANUFACTURER_ID: Variant("ay", acaia.ACAIA_MANUFACTURER_DATA),
        }

    @dbus_property(access=PropertyAccess.READ)
    def Discoverable(self) -> "b":
        return True

    @method()
    def Release(self) -> "":
        log.warning("BlueZ released LE advertisement '%s'", self._local_name)
        if self._on_released:
            self._on_released()


class FastLmzAdvertisement(LmzAdvertisement):
    """LEAdvertisement1 with 100-150 ms fast advertising interval (matches real Lunar 2021)."""

    @dbus_property(access=PropertyAccess.READ)
    def MinInterval(self) -> "u":
        return 100

    @dbus_property(access=PropertyAccess.READ)
    def MaxInterval(self) -> "u":
        return 150


def build_lmz_adv_payloads(local_name: str) -> tuple[bytes, bytes]:
    """Builds real La Marzocco Connected Scale / Lunar 2021 ADV_IND + SCAN_RSP bytes.

    Primary ADV_IND (max 28 B so kernel TX Power 0x0A fits within the 31 B BLE limit):
      - Flags 0x06 (LE General Discoverable + BR/EDR Not Supported) [3 B]
      - Complete Local Name (0x09), capped to 17 UTF-8 bytes        [<= 19 B]
      - Manufacturer Specific Data 0x4242 '01' (0xFF)               [6 B]
    Scan Response SCAN_RSP (18 B):
      - Complete 128-bit Service UUID 49535343-fe7d-4ae5-8fa9-9fafd205e455 (LE)
    """
    clean_name = (local_name.strip() or acaia.DEFAULT_ADVERTISE_NAME).encode("utf-8")[:17]
    # Avoid splitting a multi-byte UTF-8 character at the 17-byte boundary
    while clean_name:
        try:
            clean_name.decode("utf-8")
            break
        except UnicodeDecodeError:
            clean_name = clean_name[:-1]
    if not clean_name:
        clean_name = acaia.DEFAULT_ADVERTISE_NAME.encode("utf-8")

    mfg_id = acaia.ACAIA_MANUFACTURER_ID.to_bytes(2, "little")
    mfg_body = mfg_id + acaia.ACAIA_MANUFACTURER_DATA
    adv_ind = (
        bytes([0x02, 0x01, 0x06])
        + bytes([len(clean_name) + 1, 0x09])
        + clean_name
        + bytes([len(mfg_body) + 1, 0xFF])
        + mfg_body
    )

    svc_le = bytes.fromhex(acaia.SERVICE_UUID.replace("-", ""))[::-1]
    scan_rsp = bytes([len(svc_le) + 1, 0x07]) + svc_le
    return adv_ind, scan_rsp


def build_hci_set_adv_data_cmd(
    adapter_idx: str,
    adv_bytes: bytes,
    tx_power_dbm: int = DEFAULT_ADV_TX_POWER_DBM,
) -> Optional[list[str]]:
    """Builds an `hcitool cmd` HCI LE Set Advertising Data command with explicit TX Power (0x0A).

    Linux MGMT (`btmgmt -p`) stamps Broadcom's hardware TX Power (+12 dBm on Pi Zero 2 W),
    whereas a real Acaia Lunar / LM Connected Scale advertises ~0 dBm. Issuing raw
    HCI_LE_Set_Advertising_Data (OGF 0x08, OCF 0x0008) immediately after MGMT registration
    sets TX Power to `tx_power_dbm` (signed int8) while preserving MGMT's 100-150 ms schedule.
    """
    tx_clamped = max(-127, min(20, int(tx_power_dbm)))
    tx_elem = bytes([0x02, 0x0A, tx_clamped & 0xFF])
    if len(adv_bytes) >= 3 and adv_bytes[:2] == b"\x02\x01":
        payload = adv_bytes[:3] + tx_elem + adv_bytes[3:]
    else:
        payload = adv_bytes + tx_elem
    if len(payload) > 31:
        return None
    padded = payload + bytes(31 - len(payload))
    return [
        "hcitool",
        "-i",
        f"hci{adapter_idx}",
        "cmd",
        "0x08",
        "0x0008",
        f"0x{len(payload):02x}",
        *[f"0x{b:02x}" for b in padded],
    ]


def _short_uuid(uuid: str) -> str:
    lower = uuid.lower()
    if lower.startswith("49535343-") and len(lower) >= 13:
        return lower[9:13].upper()
    return lower[4:8].upper() if len(lower) >= 8 else lower.upper()


def build_lunar_gatt_app(
    session: BridgeSession,
    adapter_mac: Optional[str],
    on_write_bytes: Callable[[bytes], None],
    on_start_notify: Callable[[], None],
    on_stop_notify: Callable[[], None],
) -> tuple[GattApplication, GattCharacteristic]:
    """Builds the 3-service real Acaia Lunar 2021 / LM Connected Scale GATT hierarchy."""
    app = GattApplication(APP_ROOT_PATH)

    def _wrap_read(uuid: str, supplier: Callable[[], bytes]) -> Callable[[], bytes]:
        short = _short_uuid(uuid)

        def _reader() -> bytes:
            val = supplier()
            if session.ble_debug:
                log.info("BLE READ %s -> [%dB]: %s", short, len(val), val.hex(" ").upper())
            return val

        return _reader

    def _wrap_main_write(uuid: str) -> Callable[[bytes], None]:
        short = _short_uuid(uuid)

        def _writer(payload: bytes) -> None:
            if session.ble_debug:
                log.info("BLE RX %s [%dB]: %s", short, len(payload), payload.hex(" ").upper())
            on_write_bytes(payload)

        return _writer

    def _aux_write(uuid: str) -> Callable[[bytes], None]:
        short = _short_uuid(uuid)

        def _writer(payload: bytes) -> None:
            log.info("BLE RX AUX %s [%dB]: %s", short, len(payload), payload.hex(" ").upper())

        return _writer

    def _aux_sub(uuid: str, state: str) -> Callable[[], None]:
        short = _short_uuid(uuid)

        def _cb() -> None:
            if session.ble_debug:
                log.info("BLE AUX %s %s", short, state)

        return _cb

    # 1) ISSC Air Patch Service
    air_svc = app.add_service(GattService(f"{APP_ROOT_PATH}/service0", acaia.AIR_PATCH_SERVICE_UUID))
    air_svc.add_characteristic(
        GattCharacteristic(
            path=f"{APP_ROOT_PATH}/service0/char0",
            service_path=air_svc.path,
            uuid=acaia.AIR_PATCH_CHAR_UUID,
            flags=["write", "notify"],
            write_cb=_aux_write(acaia.AIR_PATCH_CHAR_UUID),
            start_notify_cb=_aux_sub(acaia.AIR_PATCH_CHAR_UUID, "SUB"),
            stop_notify_cb=_aux_sub(acaia.AIR_PATCH_CHAR_UUID, "UNSUB"),
        )
    )

    # 2) ISSC Transparent UART Service (1E4D notify/read/write, 8841 write, 4C8A control point)
    uart_svc = app.add_service(GattService(f"{APP_ROOT_PATH}/service1", acaia.SERVICE_UUID))
    notify_char = uart_svc.add_characteristic(
        NotifyGattCharacteristic(
            path=f"{APP_ROOT_PATH}/service1/char0",
            service_path=uart_svc.path,
            uuid=acaia.CHAR_NOTIFY_UUID,
            flags=["notify", "read", "write"],
            read_cb=_wrap_read(
                acaia.CHAR_NOTIFY_UUID,
                lambda: acaia.build_weight_event(session.weight_grams, session.is_stable),
            ),
            write_cb=_wrap_main_write(acaia.CHAR_NOTIFY_UUID),
            start_notify_cb=on_start_notify,
            stop_notify_cb=on_stop_notify,
        )
    )
    uart_svc.add_characteristic(
        GattCharacteristic(
            path=f"{APP_ROOT_PATH}/service1/char1",
            service_path=uart_svc.path,
            uuid=acaia.CHAR_WRITE_UUID,
            flags=["write", "write-without-response"],
            write_cb=_wrap_main_write(acaia.CHAR_WRITE_UUID),
        )
    )
    uart_svc.add_characteristic(
        GattCharacteristic(
            path=f"{APP_ROOT_PATH}/service1/char2",
            service_path=uart_svc.path,
            uuid=acaia.CHAR_CONTROL_POINT_UUID,
            flags=["write", "write-without-response", "notify"],
            write_cb=_aux_write(acaia.CHAR_CONTROL_POINT_UUID),
            start_notify_cb=_aux_sub(acaia.CHAR_CONTROL_POINT_UUID, "SUB"),
            stop_notify_cb=_aux_sub(acaia.CHAR_CONTROL_POINT_UUID, "UNSUB"),
        )
    )

    # 3) Device Information Service (0x180A, 8 characteristics matching real Lunar 2021)
    dis_svc = app.add_service(GattService(f"{APP_ROOT_PATH}/service2", acaia.DIS_SERVICE_UUID))
    dis_values = [
        (acaia.DIS_MANUFACTURER_UUID, b"acaia"),
        (acaia.DIS_MODEL_UUID, b"LUNAR"),
        (acaia.DIS_SERIAL_UUID, acaia.build_serial_number(adapter_mac).encode("utf-8")),
        (acaia.DIS_HARDWARE_UUID, b"1.0"),
        (acaia.DIS_FIRMWARE_UUID, b"1.0.016"),
        (acaia.DIS_SOFTWARE_UUID, b"1.0.016"),
        (acaia.DIS_SYSTEM_ID_UUID, acaia.build_system_id(adapter_mac)),
        (acaia.DIS_REGULATORY_UUID, bytes([0x00, 0x00])),
    ]
    for idx, (uuid, val) in enumerate(dis_values):
        dis_svc.add_characteristic(
            GattCharacteristic(
                path=f"{APP_ROOT_PATH}/service2/char{idx}",
                service_path=dis_svc.path,
                uuid=uuid,
                flags=["read"],
                read_cb=_wrap_read(uuid, lambda v=val: v),
            )
        )

    return app, notify_char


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
