"""Shared test helpers for bookoo-lm-pi unit tests."""

from __future__ import annotations

from bookoo_lm_pi import bookoo_protocol as bookoo


def make_bookoo_frame(
    grams_centi: int,
    negative: bool = False,
    timer_ms: int = 12345,
    flow_centi: int = 185,
    battery: int = 88,
    packet_type: int = 11,
) -> bytes:
    frame = bytearray(20)
    frame[0] = 3
    frame[1] = packet_type
    frame[2] = (timer_ms >> 16) & 0xFF
    frame[3] = (timer_ms >> 8) & 0xFF
    frame[4] = timer_ms & 0xFF
    frame[5] = 0
    frame[6] = ord("-") if negative else ord("+")
    frame[7] = (grams_centi >> 16) & 0xFF
    frame[8] = (grams_centi >> 8) & 0xFF
    frame[9] = grams_centi & 0xFF
    frame[10] = ord("+")
    frame[11] = (flow_centi >> 8) & 0xFF
    frame[12] = flow_centi & 0xFF
    frame[13] = battery
    frame[19] = bookoo.xor_checksum(bytes(frame), 19)
    return bytes(frame)
