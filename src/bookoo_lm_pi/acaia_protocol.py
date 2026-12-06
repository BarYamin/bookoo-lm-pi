"""Acaia Lunar 2021 / La Marzocco Connected Scale BLE protocol (ISSC Transparent UART, 0xEF 0xDD)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Union

# Service 1: ISSC Air Patch (real Lunar 2021 / BM70)
AIR_PATCH_SERVICE_UUID = "49535343-c9d0-cc83-a44a-6fe238d06d33"
AIR_PATCH_CHAR_UUID = "49535343-aca3-481c-91ec-d85e28a60318"

# Service 2: ISSC Transparent UART
SERVICE_UUID = "49535343-fe7d-4ae5-8fa9-9fafd205e455"
CHAR_NOTIFY_UUID = "49535343-1e4d-4bd9-ba61-23c647249616"
CHAR_WRITE_UUID = "49535343-8841-43f4-a8d4-ecbe34729bb3"
CHAR_CONTROL_POINT_UUID = "49535343-4c8a-39b3-2f49-511cff073b7e"

# Service 3: Device Information Service (0x180A)
DIS_SERVICE_UUID = "0000180a-0000-1000-8000-00805f9b34fb"
DIS_MANUFACTURER_UUID = "00002a29-0000-1000-8000-00805f9b34fb"
DIS_MODEL_UUID = "00002a24-0000-1000-8000-00805f9b34fb"
DIS_SERIAL_UUID = "00002a25-0000-1000-8000-00805f9b34fb"
DIS_HARDWARE_UUID = "00002a27-0000-1000-8000-00805f9b34fb"
DIS_FIRMWARE_UUID = "00002a26-0000-1000-8000-00805f9b34fb"
DIS_SOFTWARE_UUID = "00002a28-0000-1000-8000-00805f9b34fb"
DIS_SYSTEM_ID_UUID = "00002a23-0000-1000-8000-00805f9b34fb"
DIS_REGULATORY_UUID = "00002a2a-0000-1000-8000-00805f9b34fb"

# Advertisement identity
DEFAULT_ADVERTISE_NAME = "LMZ-BOOKOO"
ACAIA_MANUFACTURER_ID = 0x4242
ACAIA_MANUFACTURER_DATA = b"01"  # 0x30, 0x31

HEADER1 = 0xEF
HEADER2 = 0xDD

MSG_SYSTEM = 0x00
MSG_TARE = 0x04
MSG_GET_SETTINGS = 0x06
MSG_INFO = 0x07
MSG_STATUS = 0x08
MSG_IDENTIFY = 0x0B
MSG_EVENT = 0x0C
MSG_TIMER = 0x0D
MSG_EXTENDED = 0x26

EVENT_WEIGHT = 0x05
EVENT_TIMER = 0x07
EVENT_ACK = 0x0B


class TimerAction(Enum):
    START = (0x00, "START")
    STOP = (0x20, "STOP")
    RESET = (0x40, "RESET")

    def __init__(self, ack_kind: int, label: str) -> None:
        self.ack_kind = ack_kind
        self.label = label


class LmExtendedKind(Enum):
    MODE_CONFIG = "LM_MODE_CONFIG"
    BREW_CONFIG = "LM_BREW_CONFIG"
    DISPLAY_CONFIG = "LM_DISPLAY_CONFIG"
    STOP_STREAM = "LM_STOP_STREAM"
    SAMPLE_RATE_CONFIG = "LM_SAMPLE_CONFIG"
    OTHER = "LM_EXT_OTHER"


@dataclass(frozen=True)
class CmdHeartbeat:
    pass


@dataclass(frozen=True)
class CmdIdentify:
    identity: str


@dataclass(frozen=True)
class CmdGetSettings:
    pass


@dataclass(frozen=True)
class CmdNotificationRequest:
    subscribe_weight: bool
    subscribe_battery: bool
    subscribe_timer: bool
    timer_interval_ticks: int
    subscribe_key: bool


@dataclass(frozen=True)
class CmdTare:
    pass


@dataclass(frozen=True)
class CmdTimer:
    action: TimerAction
    source: str
    reset_before_start: bool = False


@dataclass(frozen=True)
class CmdLmExtended:
    p0: int
    p1: int
    p2: int
    kind: LmExtendedKind


@dataclass(frozen=True)
class CmdChecksumError:
    msg_type: int
    raw: bytes


@dataclass(frozen=True)
class CmdUnknown:
    msg_type: int
    raw: bytes


IncomingCommand = Union[
    CmdHeartbeat,
    CmdIdentify,
    CmdGetSettings,
    CmdNotificationRequest,
    CmdTare,
    CmdTimer,
    CmdLmExtended,
    CmdChecksumError,
    CmdUnknown,
]


def _parse_mac_bytes(mac_address: str | None) -> bytes:
    if mac_address:
        parts = mac_address.strip().split(":")
        if len(parts) == 6:
            try:
                return bytes(int(p, 16) for p in parts)
            except ValueError:
                pass
    return bytes([0x34, 0x81, 0xF4, 0xB0, 0x0C, 0x00])


def build_system_id(mac_address: str | None) -> bytes:
    """IEEE EUI-64 System ID (0x2A23) matching real Acaia Lunar 2021."""
    b = _parse_mac_bytes(mac_address)
    return bytes([b[5], b[4], b[3], 0xFE, 0xFF, b[2], b[1], b[0]])


def build_serial_number(mac_address: str | None) -> str:
    """12-char uppercase hex Serial Number (0x2A25)."""
    return _parse_mac_bytes(mac_address).hex().upper()


def encode_frame(msg_type: int, payload: bytes) -> bytes:
    """Encodes [0xEF, 0xDD, msg_type, ...payload, cksum1, cksum2]."""
    cksum1 = sum(payload[0::2]) & 0xFF
    cksum2 = sum(payload[1::2]) & 0xFF
    return bytes([HEADER1, HEADER2, msg_type & 0xFF]) + payload + bytes([cksum1, cksum2])


def build_weight_event(weight_grams: float, stable: bool = True) -> bytes:
    """Encodes 13-byte EVENT_WEIGHT (0x05) frame at 0.01g resolution."""
    raw = round(abs(weight_grams) * 100.0)
    flags = (0x02 if weight_grams < -0.005 else 0x00) | (0x01 if stable else 0x00)
    body = bytes(
        [
            raw & 0xFF,
            (raw >> 8) & 0xFF,
            (raw >> 16) & 0xFF,
            (raw >> 24) & 0xFF,
            0x02,  # 10^2 -> 0.01g
            flags,
        ]
    )
    return encode_frame(MSG_EVENT, bytes([len(body) + 2, EVENT_WEIGHT]) + body)


def build_timer_event(elapsed_tenths: int) -> bytes:
    """Encodes 10-byte EVENT_TIMER (0x07) frame."""
    clamped = max(0, elapsed_tenths)
    minutes = (clamped // 600) % 60
    seconds = (clamped // 10) % 60
    tenths = clamped % 10
    return encode_frame(MSG_EVENT, bytes([0x05, EVENT_TIMER, minutes, seconds, tenths]))


def build_ack(kind: int) -> bytes:
    """Encodes EVENT_ACK (0x0B) reply for tare/timer/LM extended commands."""
    return encode_frame(MSG_EVENT, bytes([0x04, EVENT_ACK, 0x00, kind & 0xFF]))


def build_info_frame(major: int = 2, minor: int = 8, patch: int = 4) -> bytes:
    """Encodes 12-byte MSG_INFO (0x07) firmware frame emitted after CCCD subscribe."""
    return encode_frame(
        MSG_INFO,
        bytes([0x07, 0x00, 0x00, major & 0xFF, minor & 0xFF, patch & 0xFF, 0x00]),
    )


def build_gateway_status(battery_percent: int = 95, timer_running: bool = False) -> bytes:
    """Encodes 9-byte MSG_STATUS (0x08) settings frame for IDENTIFY / GET_SETTINGS."""
    batt = max(0, min(100, int(battery_percent))) & 0x7F
    if timer_running:
        batt |= 0x80
    return encode_frame(
        MSG_STATUS,
        bytes([0x09, batt, 0x02, 0x10, 0x01, 0x00, 0x01, 0x01, 0x00]),
    )


class AcaiaStreamDecoder:
    """Stateful byte-stream decoder for incoming Acaia/LM command frames."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def reset(self) -> None:
        self._buf.clear()

    def feed(self, data: bytes) -> list[IncomingCommand]:
        results: list[IncomingCommand] = []
        for byte in data:
            if len(self._buf) >= 128:
                self._buf.clear()
            self._buf.append(byte)

            if len(self._buf) == 1:
                if self._buf[0] != HEADER1:
                    self._buf.clear()
                continue

            if len(self._buf) == 2:
                if self._buf[1] != HEADER2:
                    if byte == HEADER1:
                        self._buf[:] = bytes([HEADER1])
                    else:
                        self._buf.clear()
                continue

            if len(self._buf) < 4:
                continue

            msg_type = self._buf[2]
            payload_len = self._expected_payload_len(msg_type, self._buf[3])
            if payload_len <= 0 or payload_len > 123:
                raw = bytes(self._buf)
                self._buf.clear()
                results.append(CmdUnknown(msg_type=msg_type, raw=raw))
                continue

            frame_len = payload_len + 5
            if len(self._buf) < frame_len:
                continue

            frame = bytes(self._buf[:frame_len])
            self._buf.clear()
            results.append(self._decode_frame(msg_type, frame, payload_len))

        return results

    @staticmethod
    def _expected_payload_len(msg_type: int, first_payload_byte: int) -> int:
        if msg_type == MSG_SYSTEM:
            return 2
        if msg_type == MSG_TARE:
            return 1
        if msg_type == MSG_GET_SETTINGS:
            return 16
        if msg_type == MSG_IDENTIFY:
            return 15
        if msg_type == MSG_EVENT:
            return first_payload_byte
        if msg_type == MSG_TIMER:
            return 2
        if msg_type == MSG_EXTENDED:
            return 3
        return -1

    def _decode_frame(self, msg_type: int, frame: bytes, payload_len: int) -> IncomingCommand:
        payload = frame[3 : 3 + payload_len]
        cksum1 = sum(payload[0::2]) & 0xFF
        cksum2 = sum(payload[1::2]) & 0xFF
        if frame[3 + payload_len] != cksum1 or frame[4 + payload_len] != cksum2:
            return CmdChecksumError(msg_type=msg_type, raw=frame)

        if msg_type == MSG_SYSTEM:
            return CmdHeartbeat()
        if msg_type == MSG_IDENTIFY:
            return CmdIdentify(identity=payload.decode("ascii", errors="replace"))
        if msg_type == MSG_GET_SETTINGS:
            return CmdGetSettings()
        if msg_type == MSG_TARE:
            return CmdTare()
        if msg_type == MSG_EVENT:
            return self._parse_notification_request(payload)
        if msg_type == MSG_TIMER:
            action_map = {
                0: TimerAction.START,
                1: TimerAction.RESET,
                2: TimerAction.STOP,
            }
            action = action_map.get(payload[1])
            if action is None:
                return CmdUnknown(msg_type=msg_type, raw=frame)
            return CmdTimer(action=action, source="0x0D")
        if msg_type == MSG_EXTENDED:
            p0, p1, p2 = payload[0], payload[1], payload[2]
            if p0 == 0 and p1 == 0 and p2 <= 2:
                action = (
                    TimerAction.START
                    if p2 == 0
                    else (TimerAction.STOP if p2 == 1 else TimerAction.RESET)
                )
                return CmdTimer(action=action, source="0x26/LM", reset_before_start=(p2 == 0))
            kind_map = {
                2: LmExtendedKind.MODE_CONFIG,
                4: LmExtendedKind.BREW_CONFIG,
                5: LmExtendedKind.DISPLAY_CONFIG,
                6: LmExtendedKind.STOP_STREAM,
                7: LmExtendedKind.SAMPLE_RATE_CONFIG,
            }
            return CmdLmExtended(
                p0=p0,
                p1=p1,
                p2=p2,
                kind=kind_map.get(p0, LmExtendedKind.OTHER),
            )
        return CmdUnknown(msg_type=msg_type, raw=frame)

    @staticmethod
    def _parse_notification_request(payload: bytes) -> CmdNotificationRequest:
        weight = False
        battery = False
        timer = False
        timer_interval = 5
        key = False

        i = 1
        while i + 1 < len(payload):
            kind = payload[i]
            arg = payload[i + 1]
            if kind == 0:
                weight = True
            elif kind == 1:
                battery = True
            elif kind == 2:
                timer = True
                if arg > 0:
                    timer_interval = arg
            elif kind == 3:
                key = True
            i += 2

        if not (weight or battery or timer or key):
            weight = True

        return CmdNotificationRequest(
            subscribe_weight=weight,
            subscribe_battery=battery,
            subscribe_timer=timer,
            timer_interval_ticks=timer_interval,
            subscribe_key=key,
        )
