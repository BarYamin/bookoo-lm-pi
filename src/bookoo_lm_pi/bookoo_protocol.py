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

    return BookooMeasurement(
        grams=grams,
        timer_ms=timer_ms,
        battery_percent=battery,
        flow_gps=flow_gps,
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


def _command(opcode: int) -> bytes:
    head = bytes([0x03, 0x0A, opcode & 0xFF, 0x00, 0x00])
    return head + bytes([xor_checksum(head)])


def cmd_tare() -> bytes:
    return _command(0x01)


def cmd_timer_start() -> bytes:
    return _command(0x04)


def cmd_timer_stop() -> bytes:
    return _command(0x05)


def cmd_timer_reset() -> bytes:
    return _command(0x06)


def cmd_tare_and_start() -> bytes:
    return _command(0x07)
