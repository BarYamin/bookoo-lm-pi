"""Official BOOKOO Mini / Ultra BLE GATT protocol (0x0FFE / 0xFF11 notify / 0xFF12 write)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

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
    """Decoded BOOKOO 0x03 0x0C firmware version packet received on 0xFF11/0xFF12."""

    raw_u16: int
    high_byte: int
    low_byte: int
    version: str = ""
    capability_flag: int = 0
    extra_ascii: str = ""
    raw_hex: str = ""

    @property
    def major(self) -> int:
        return (self.raw_u16 // 100) % 10

    @property
    def model_family(self) -> str:
        if self.major == 1:
            return "mini"
        if self.major >= 3:
            return "ultra"
        return "unknown"

    @property
    def is_ultra_modern(self) -> bool:
        return self.model_family == "ultra" and self.raw_u16 >= 320

    @property
    def touch_guard(self) -> bool | None:
        """BOOKOO Mini >= V1.5.1 reports touch_guard (0/1) in byte 18 of 03 0C."""
        if self.model_family == "mini" and self.raw_u16 >= 151 and self.capability_flag in (0, 1):
            return bool(self.capability_flag)
        return None


@dataclass(frozen=True)
class BookooUltraFeatureInfo:
    """Decoded BOOKOO Ultra 0x03 0x10 feature-info packet received on 0xFF11/0xFF12."""

    body_color_code: int | None = None
    weight_limit_code: int | None = None
    auto_stop_timing: int | None = None
    auto_stop_ratio: int | None = None
    raw_hex: str = ""


def mode_label(mode: int | None, model: str | None = None, flow_submode: int | None = None) -> str | None:
    """Human-readable label for a BOOKOO operating mode ID."""
    if mode is None:
        return None
    if mode == 0:
        return "Weight"
    if mode == 1:
        if model == "ultra" and flow_submode == 1:
            return "Timing (Manual)"
        if model == "ultra" and flow_submode == 2:
            return "Timing (Auto)"
        return "Timing"
    if mode == 2:
        return "Ratio" if model == "ultra" else "Auto"
    if mode == 3:
        return "Auto"
    return f"Mode {mode}"


@dataclass(frozen=True)
class BookooSnPart:
    """Decoded BOOKOO 0x03 0x23 (prefix) or 0x03 0x24 (suffix) 12-byte production SN packet."""

    is_prefix: bool
    text: str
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

    def __init__(self, on_non_weight_frame: Callable[[bytes], None] | None = None) -> None:
        self._buf = bytearray()
        self._on_non_weight_frame = on_non_weight_frame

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
            if frame[1] != 11:
                if self._on_non_weight_frame is not None:
                    self._on_non_weight_frame(frame)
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
    """Parses a BOOKOO 0x03 0x0C firmware-version reply packet from 0xFF11/0xFF12 notifications."""
    if len(data) < 5:
        return None
    if data[0] != 0x03 or data[1] != 0x0C:
        return None
    if xor_checksum(data, len(data) - 1) != data[-1]:
        return None
    hi, lo = data[2], data[3]
    raw_u16 = (hi << 8) | lo
    version = f"{(raw_u16 // 100) % 10}.{(raw_u16 // 10) % 10}.{raw_u16 % 10}"
    capability_flag = data[18] if len(data) >= 20 else 0
    extra_ascii = ""
    if len(data) >= 20:
        extra_bytes = bytes(b for b in data[4:18] if 32 <= b < 127)
        extra_ascii = extra_bytes.decode("ascii", errors="ignore").strip()
    return BookooFirmwareInfo(
        raw_u16=raw_u16,
        high_byte=hi,
        low_byte=lo,
        version=version,
        capability_flag=capability_flag,
        extra_ascii=extra_ascii,
        raw_hex=data.hex(" ").upper(),
    )


def parse_ultra_feature_info(data: bytes) -> BookooUltraFeatureInfo | None:
    """Parses a 20-byte BOOKOO Ultra 0x03 0x10 feature-info packet."""
    if len(data) < 20:
        return None
    if data[0] != 0x03 or data[1] != 0x10:
        return None
    if xor_checksum(data, len(data) - 1) != data[-1]:
        return None
    return BookooUltraFeatureInfo(
        body_color_code=data[2] if data[2] in (1, 2) else None,
        weight_limit_code=data[3] if data[3] in (1, 2) else None,
        auto_stop_timing=data[4] if data[4] in (0, 1, 2) else None,
        auto_stop_ratio=data[5] if data[5] in (0, 1, 2) else None,
        raw_hex=data.hex(" ").upper(),
    )


def parse_production_sn_part(data: bytes) -> BookooSnPart | None:
    """Parses a 12-byte BOOKOO 0x03 0x23 (prefix) or 0x03 0x24 (suffix) production SN packet."""
    if len(data) != 12:
        return None
    if data[0] != 0x03 or data[1] not in (0x23, 0x24):
        return None
    if xor_checksum(data, 11) != data[11]:
        return None
    payload = data[2:11]
    if not all(32 <= b < 127 for b in payload):
        return None
    return BookooSnPart(
        is_prefix=data[1] == 0x23,
        text=payload.decode("ascii").strip(),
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


def cmd_get_production_sn_prefix() -> bytes:
    """Request production SN prefix (0x23 -> scale replies 12-byte 03 23 on 0xFF12)."""
    return _command(0x23)


def cmd_get_production_sn_suffix() -> bytes:
    """Request production SN suffix (0x24 -> scale replies 12-byte 03 24 on 0xFF12)."""
    return _command(0x24)


def cmd_get_ultra_feature_info() -> bytes:
    """Request BOOKOO Ultra feature info (0x14 -> scale replies 20-byte 03 10 on 0xFF12)."""
    return _command(0x14)


def cmd_set_ultra_body_color(code: int) -> bytes:
    """Set BOOKOO Ultra body color (0x12: 1 or 2)."""
    return _command(0x12, 1 if int(code) == 1 else 2, 0x00)


def cmd_set_ultra_weight_limit(code: int) -> bytes:
    """Set BOOKOO Ultra weight limit (0x13: 1 or 2)."""
    return _command(0x13, 1 if int(code) == 1 else 2, 0x00)


def cmd_set_auto_stop_legacy(condition: int) -> bytes:
    """Set auto-stop condition for Ultra <= V3.1.2 (0x0B: 0=flow stop, 1=cup removed)."""
    return _command(0x0B, max(0, min(1, int(condition))), 0x00)


def cmd_set_auto_stop_modern(target_mode: int, condition: int) -> bytes:
    """Set auto-stop condition for Ultra >= V4.0.0 (0x0B: mode 1=timing/2=ratio, cond 0..2)."""
    return _command(0x0B, 1 if int(target_mode) == 1 else 2, max(0, min(2, int(condition))))


def cmd_set_touch_guard(enabled: bool) -> bytes:
    """Set BOOKOO Mini >= V1.5.1 touch guard (0x10: 0=off, 1=on; guards short-hold mode/power)."""
    return _command(0x10, 0x01 if enabled else 0x00, 0x00)


def cmd_get_fast_startup() -> bytes:
    """Query BOOKOO Mini >= V1.5.1 power-on press mode (0x27 FF -> replies 20-byte 03 27 <0|1>)."""
    return _command(0x27, 0xFF, 0x00)


def cmd_set_fast_startup(enabled: bool) -> bytes:
    """Set BOOKOO Mini >= V1.5.1 power-on press mode (0x27: 0=long press, 1=short press)."""
    return _command(0x27, 0x01 if enabled else 0x00, 0x00)


def parse_fast_startup(data: bytes) -> bool | None:
    """Parses a 20-byte BOOKOO 0x03 0x27 fast_startup reply (False=long press, True=short press)."""
    if len(data) < 4:
        return None
    if data[0] != 0x03 or data[1] != 0x27:
        return None
    if xor_checksum(data, len(data) - 1) != data[-1]:
        return None
    val = data[2]
    if val not in (0, 1):
        return None
    return bool(val)
