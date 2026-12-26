"""BlueZ D-Bus GATT/LE-Advertisement interfaces and La Marzocco Lunar schema builders."""

import asyncio
import logging
import socket
import time
from typing import Any, Awaitable, Callable, Optional

from dbus_fast import Variant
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
NOTIFY_SOCK_SNDBUF_BYTES = 4096
NOTIFY_PEER_CLOSE_DELAY_SEC = 0.5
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
