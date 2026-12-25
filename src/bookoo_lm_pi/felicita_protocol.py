"""Felicita Arc / Incline / Parallel BLE protocol (service 0xFFE0, one characteristic 0xFFE1).

Weight notifications on 0xFFE1 (verified with btmon on a Felicita Arc against the scale display):

    [0]=0x01 [1]=0x02 [2]=sign '+'/'-' [3..8]=6 ASCII digits in 0.01 g [9..10]=unit (" g")
    [15]=raw battery level

Commands are single ASCII bytes written to the same characteristic: T(are), R (timer start),
S (timer stop), C (timer reset). Layout and commands match the published implementations
(Beanconqueror, pyfelicita, ESP32Arduino-BLEScale).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Optional

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

SERVICE_UUID = "0000ffe0-0000-1000-8000-00805f9b34fb"
CHAR_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"

CMD_TARE = b"T"
CMD_TIMER_START = b"R"
CMD_TIMER_STOP = b"S"
CMD_TIMER_RESET = b"C"

# Raw battery byte range that matched the official Felicita app (Apollo2 issue #14).
BATTERY_RAW_EMPTY = 136
BATTERY_RAW_FULL = 159  # a fully charged Felicita Arc reports 159-160; 160 clamps to 100

FLOW_WINDOW_SEC = 0.8
FLOW_MIN_SAMPLES = 3
FLOW_RESET_JUMP_G = 5.0


@dataclass(frozen=True)
class FelicitaReading:
    grams: float
    unit: Optional[str]
    battery_percent: Optional[int]


def battery_percent_from_raw(raw: int) -> int:
    span = BATTERY_RAW_FULL - BATTERY_RAW_EMPTY
    pct = round((raw - BATTERY_RAW_EMPTY) * 100 / span)
    return max(0, min(100, pct))


def parse_frame(data: bytes) -> Optional[FelicitaReading]:
    """Decodes one FFE1 notification; None if it is not a weight frame."""
    if len(data) < 9 or data[0] != 0x01 or data[1] != 0x02 or data[2] not in (0x2B, 0x2D):
        return None
    digits = data[3:9]
    if not all(0x30 <= b <= 0x39 for b in digits):
        return None
    centigrams = int(digits.decode("ascii"))
    grams = (-centigrams if data[2] == 0x2D else centigrams) / 100.0
    unit: Optional[str] = None
    if len(data) >= 11:
        unit = bytes(data[9:11]).decode("ascii", errors="replace").strip().lower() or None
    battery: Optional[int] = None
    if len(data) >= 16:
        battery = battery_percent_from_raw(data[15])
    return FelicitaReading(grams=grams, unit=unit, battery_percent=battery)


class FlowEstimator:
    """Flow in g/s as the least-squares slope over the last FLOW_WINDOW_SEC (Felicita sends no flow)."""

    def __init__(self) -> None:
        self._samples: deque[tuple[float, float]] = deque()

    def reset(self) -> None:
        self._samples.clear()

    def feed(self, now: float, grams: float) -> float:
        if self._samples and abs(grams - self._samples[-1][1]) > FLOW_RESET_JUMP_G:
            self._samples.clear()  # cup placed/removed or tare: not a flow
        self._samples.append((now, grams))
        while self._samples and now - self._samples[0][0] > FLOW_WINDOW_SEC:
            self._samples.popleft()
        n = len(self._samples)
        if n < FLOW_MIN_SAMPLES:
            return 0.0
        mean_t = sum(t for t, _ in self._samples) / n
        mean_g = sum(g for _, g in self._samples) / n
        var_t = sum((t - mean_t) ** 2 for t, _ in self._samples)
        if var_t <= 0.0:
            return 0.0
        cov = sum((t - mean_t) * (g - mean_g) for t, g in self._samples)
        return cov / var_t


def is_felicita_advertisement(
    device: BLEDevice,
    adv: AdvertisementData,
    bound_mac: Optional[str] = None,
) -> bool:
    """True for the bound MAC, or (unbound) any device whose name contains FELICITA."""
    name = (adv.local_name or device.name or "").strip().upper()
    if name.startswith(("LMZ-", "LUNAR-", "ACAIA")):
        return False  # never bind to a virtual Acaia scale, including this bridge itself
    addr = (device.address or "").upper()
    if bound_mac:
        return addr == bound_mac.upper()
    return "FELICITA" in name
