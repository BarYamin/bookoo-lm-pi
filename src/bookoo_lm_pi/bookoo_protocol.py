"""Official BOOKOO Mini / Ultra BLE GATT protocol (0x0FFE / 0xFF11 notify / 0xFF12 write)."""

from __future__ import annotations

from dataclasses import dataclass

SERVICE_UUID = "00000ffe-0000-1000-8000-00805f9b34fb"
CHAR_NOTIFY_UUID = "0000ff11-0000-1000-8000-00805f9b34fb"
CHAR_WRITE_UUID = "0000ff12-0000-1000-8000-00805f9b34fb"

VALID_SIGNS = {ord("+"), ord("-"), ord(" "), 0}


@dataclass(frozen=True)
class BookooMeasurement:
    grams: float
    timer_ms: int
    battery_percent: int
    flow_gps: float | None
    standby_minutes: int | None = None
    buzzer_level: int | None = None
    flow_smoothing: bool | None = None


@dataclass(frozen=True)
class BookooModeInfo:
    """Decoded BOOKOO 0x03 0x0E mode info packet received on 0xFF12."""

    current_mode: int
    enabled_mask: int
    flow_submode: int | None = None
    ratio_submode: int | None = None
    raw_hex: str = ""


@dataclass(frozen=True)
class BookooFirmwareInfo:
    """Decoded BOOKOO 0x03 0x0C firmware version packet received on 0xFF12."""

    raw_u16: int
    high_byte: int
    low_byte: int
    raw_hex: str = ""


def xor_checksum(data: bytes, length: int | None = None) -> int:
    end = len(data) if length is None else length
    acc = 0
    for b in data[:end]:
        acc ^= b
    return acc & 0xFF


def _u24_be(data: bytes, offset: int) -> int:
    return (data[offset] << 16) | (data[offset + 1] << 8) | data[offset + 2]


def parse_measurement(data: bytes) -> BookooMeasurement | None:
    """Parses a single 20-byte BOOKOO 0x03 0x0B measurement packet."""
    if len(data) != 20:
        return None
    if data[0] != 3 or data[1] != 11:
        return None
    if xor_checksum(data, 19) != data[19]:
        return None
    if data[6] not in VALID_SIGNS:
        return None

    unit = data[5]
    battery = data[13]
    if unit > 2 or battery > 100:
        return None

    grams = _u24_be(data, 7) / 100.0
    if data[6] == ord("-"):
        grams = -grams

    timer_ms = _u24_be(data, 2)
    flow_gps: float | None = None
    if data[10] in VALID_SIGNS:
        raw_flow = ((data[11] << 8) | data[12]) / 100.0
        flow_gps = -raw_flow if data[10] == ord("-") else raw_flow

    standby_raw = (data[14] << 8) | data[15]
    if standby_raw == 0:
        standby_minutes: int | None = None
    elif 5 <= standby_raw <= 30:
        standby_minutes = standby_raw
    else:
        standby_minutes = max(1, round(standby_raw / 10))

    buzzer_level = data[16] if 0 <= data[16] <= 5 else None
    flow_smoothing = bool(data[17]) if data[17] in (0, 1) else None

    return BookooMeasurement(
        grams=grams,
        timer_ms=timer_ms,
        battery_percent=battery,
        flow_gps=flow_gps,
        standby_minutes=standby_minutes,
        buzzer_level=buzzer_level,
        flow_smoothing=flow_smoothing,
    )


class BookooStreamParser:
    """Stateful byte-stream reassembler for 20-byte BOOKOO frames."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def reset(self) -> None:
        self._buf.clear()

    def feed(self, data: bytes) -> list[BookooMeasurement]:
        out: list[BookooMeasurement] = []
        for b in data:
            if not self._buf and b != 3:
                continue
            self._buf.append(b)
            if len(self._buf) < 20:
                continue
            frame = bytes(self._buf[:20])
            self._buf.clear()
            if xor_checksum(frame, 19) != frame[19]:
                continue
            # Ignore BOOKOO Ultra auxiliary packets (15 = powder, 13 = auto-mode)
            if frame[1] in (13, 15):
                continue
            m = parse_measurement(frame)
            if m is not None:
                out.append(m)
        return out


def parse_mode_info(data: bytes) -> BookooModeInfo | None:
    """Parses a BOOKOO 0x03 0x0E mode-info reply packet from 0xFF12 notifications."""
    if len(data) < 6:
        return None
    if data[0] != 0x03 or data[1] != 0x0E:
        return None
    if xor_checksum(data, len(data) - 1) != data[-1]:
        return None
    flow_submode = data[4] if len(data) >= 7 and data[4] in (1, 2) else None
    ratio_submode = data[5] if len(data) >= 7 and data[5] in (1, 2) else None
    return BookooModeInfo(
        current_mode=data[2],
        enabled_mask=data[3],
        flow_submode=flow_submode,
        ratio_submode=ratio_submode,
        raw_hex=data.hex(" ").upper(),
    )


def parse_firmware_version(data: bytes) -> BookooFirmwareInfo | None:
    """Parses a BOOKOO 0x03 0x0C firmware-version reply packet from 0xFF12 notifications."""
    if len(data) < 5:
        return None
    if data[0] != 0x03 or data[1] != 0x0C:
        return None
    if xor_checksum(data, len(data) - 1) != data[-1]:
        return None
    hi, lo = data[2], data[3]
    return BookooFirmwareInfo(
        raw_u16=(hi << 8) | lo,
        high_byte=hi,
        low_byte=lo,
        raw_hex=data.hex(" ").upper(),
    )


def _command(opcode: int, data2: int = 0x00, data3: int = 0x00) -> bytes:
    head = bytes([0x03, 0x0A, opcode & 0xFF, data2 & 0xFF, data3 & 0xFF])
    return head + bytes([xor_checksum(head)])


def cmd_tare() -> bytes:
    return _command(0x01)


def cmd_beep_level(level: int) -> bytes:
    """Adjust beep volume: 0 = mute, 1..5 = volume gear."""
    clamped = max(0, min(5, int(level)))
    return _command(0x02, 0x00, clamped)


def cmd_auto_off_minutes(minutes: int) -> bytes:
    """Adjust auto-standby shutdown duration: 5..30 minutes."""
    clamped = max(5, min(30, int(minutes)))
    return _command(0x03, 0x00, clamped)


def cmd_timer_start() -> bytes:
    return _command(0x04)


def cmd_timer_stop() -> bytes:
    return _command(0x05)


def cmd_timer_reset() -> bytes:
    return _command(0x06)


def cmd_tare_and_start() -> bytes:
    return _command(0x07)


def cmd_flow_smoothing(enabled: bool) -> bytes:
    """Enable/disable internal flow rate smoothing (BYTE4: 00=off, 01=on)."""
    return _command(0x08, 0x01 if enabled else 0x00, 0x00)


def cmd_shutdown() -> bytes:
    """Request scale sleep/power-off (BOOKOO Mini v1.4.3+ command 0x15)."""
    return _command(0x15)


def cmd_shutdown_legacy() -> bytes:
    """Request scale sleep/power-off (BOOKOO Mini v1.4.2 command 0x11)."""
    return _command(0x11)


def cmd_reset_standby_countdown() -> bytes:
    """Reset auto-shutdown countdown without changing configured duration (v1.4.3+ 0x25)."""
    return _command(0x25)


def cmd_reset_standby_countdown_legacy() -> bytes:
    """Reset auto-shutdown countdown (v1.4.2 0x12)."""
    return _command(0x12)


def cmd_get_firmware_version() -> bytes:
    """Request scale firmware version (0x0A -> scale replies 03 0C on 0xFF12)."""
    return _command(0x0A)


def cmd_switch_mode(mode: int, submode: int = 0x00) -> bytes:
    """Switch scale operating mode (0x0C: Mini uses submode=0, Ultra uses submode 0/1/2)."""
    return _command(0x0C, max(0, min(255, int(mode))), max(0, min(255, int(submode))))


def cmd_set_mode_visibility(arg1: int, arg2: int = 0x00) -> bytes:
    """Enable/disable scale modes (0x0E: mode/visibility or enabledMask)."""
    return _command(0x0E, max(0, min(255, int(arg1))), max(0, min(255, int(arg2))))


def cmd_get_mode_config() -> bytes:
    """Request current mode & enabled-modes mask (0x0F -> scale replies 03 0E on 0xFF12)."""
    return _command(0x0F)
