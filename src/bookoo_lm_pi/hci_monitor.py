"""Passive Linux HCI event monitor for exact BLE disconnect reasons and link parameters."""

from __future__ import annotations

import asyncio
import logging
import socket
import struct
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

SOL_HCI = 0
HCI_FILTER = 2
HCI_EVENT_PKT = 0x04
HCI_EV_DISCONN_COMPLETE = 0x05
HCI_EV_LE_META = 0x3E
LE_SUBEV_CONN_COMPLETE = 0x01
LE_SUBEV_CONN_UPDATE_COMPLETE = 0x03
LE_SUBEV_ENHANCED_CONN_COMPLETE = 0x0A

MAX_HCI_DISCONNECT_HISTORY = 30

# Bluetooth Core Specification Vol 1, Part F — Controller Error Codes
HCI_REASON_NAMES: dict[int, str] = {
    0x00: "Success",
    0x02: "Unknown Connection Identifier",
    0x04: "Page Timeout",
    0x05: "Authentication Failure",
    0x06: "PIN or Key Missing",
    0x07: "Memory Capacity Exceeded",
    0x08: "Connection Timeout (Supervision Timeout)",
    0x09: "Connection Limit Exceeded",
    0x0B: "Connection Already Exists",
    0x0C: "Command Disallowed",
    0x0D: "Connection Rejected due to Limited Resources",
    0x0F: "Connection Rejected due to Unacceptable BD_ADDR",
    0x10: "Connection Accept Timeout Exceeded",
    0x13: "Remote User Terminated Connection",
    0x14: "Remote Device Terminated (Low Resources)",
    0x15: "Remote Device Terminated (Power Off)",
    0x16: "Connection Terminated by Local Host",
    0x1A: "Unsupported Remote Feature",
    0x1E: "Invalid LMP/LL Parameters",
    0x1F: "Unspecified Error",
    0x22: "LMP/LL Response Timeout",
    0x28: "Instant Passed",
    0x2A: "Different Transaction Collision",
    0x3B: "Unacceptable Connection Parameters",
    0x3C: "Advertising Timeout",
    0x3D: "Connection Terminated due to MIC Failure",
    0x3E: "Connection Failed to be Established",
    0x3F: "MAC Connection Failed",
    0x42: "Unknown Advertising Identifier",
    0x43: "Limit Reached",
    0x44: "Operation Cancelled by Host",
}


def hci_reason_label(code: int) -> str:
    """Returns a human-readable Bluetooth Core Spec name for an HCI status/reason byte."""
    return HCI_REASON_NAMES.get(code & 0xFF, f"Unknown HCI reason 0x{code & 0xFF:02X}")


def parse_adapter_index(adapter: str) -> int:
    """Extracts numeric HCI adapter index (e.g. 'hci0' -> 0)."""
    tail = (adapter or "hci0").strip().rsplit("hci", 1)[-1]
    return int(tail) if tail.isdigit() else 0


@dataclass
class HciLinkInfo:
    handle: int
    mac: str
    role: str
    interval_ms: float
    latency: int
    sup_timeout_ms: int
    connected_at: float


@dataclass(frozen=True)
class HciDisconnectEvent:
    timestamp_utc: str
    handle: int
    mac: Optional[str]
    peer_label: str
    role: Optional[str]
    reason_code: int
    reason_name: str
    status: int
    duration_s: Optional[float]
    interval_ms: Optional[float]
    sup_timeout_ms: Optional[int]
    monotonic_ts: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "handle": f"0x{self.handle:04X}",
            "mac": self.mac,
            "peer": self.peer_label,
            "role": self.role,
            "reason_code": f"0x{self.reason_code:02X}",
            "reason_name": self.reason_name,
            "status": self.status,
            "duration_s": round(self.duration_s, 1) if self.duration_s is not None else None,
            "interval_ms": round(self.interval_ms, 2) if self.interval_ms is not None else None,
            "sup_timeout_ms": self.sup_timeout_ms,
        }


class HciDisconnectMonitor:
    """Listens passively to kernel HCI events to log exact BLE disconnect reason codes."""

    def __init__(
        self,
        adapter: str = "hci0",
        bookoo_mac_getter: Optional[Callable[[], Optional[str]]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._adapter = adapter
        self._adapter_index = parse_adapter_index(adapter)
        self._bookoo_mac_getter = bookoo_mac_getter
        self._clock = clock
        self._sock: Optional[socket.socket] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._links: dict[int, HciLinkInfo] = {}
        self._history: deque[HciDisconnectEvent] = deque(maxlen=MAX_HCI_DISCONNECT_HISTORY)
        self._last_by_mac: dict[str, HciDisconnectEvent] = {}

    @property
    def active(self) -> bool:
        return self._sock is not None

    def _peer_label(self, mac: Optional[str], role: Optional[str]) -> str:
        if mac and self._bookoo_mac_getter is not None:
            bound = (self._bookoo_mac_getter() or "").strip().upper()
            if bound and mac.upper() == bound:
                return "BOOKOO"
        if role == "peripheral":
            return "Linea Mini / BLE Central"
        if role == "central":
            return "BLE Peripheral"
        return "BLE Peer"

    def start(self) -> bool:
        """Opens a passive non-blocking AF_BLUETOOTH/BTPROTO_HCI socket if permitted."""
        if self._sock is not None:
            return True
        af_bt = getattr(socket, "AF_BLUETOOTH", None)
        proto_hci = getattr(socket, "BTPROTO_HCI", None)
        if af_bt is None or proto_hci is None:
            log.debug("HCI disconnect monitor unavailable (no AF_BLUETOOTH support)")
            return False
        try:
            sock = socket.socket(af_bt, socket.SOCK_RAW, proto_hci)
            type_mask = 1 << HCI_EVENT_PKT
            ev_lo = 1 << HCI_EV_DISCONN_COMPLETE
            ev_hi = 1 << (HCI_EV_LE_META - 32)
            hci_filter = struct.pack("<IIIHH", type_mask, ev_lo, ev_hi, 0, 0)
            sock.setsockopt(SOL_HCI, HCI_FILTER, hci_filter)
            sock.bind((self._adapter_index,))
            sock.setblocking(False)
            loop = asyncio.get_running_loop()
            loop.add_reader(sock.fileno(), self._on_readable)
            self._sock = sock
            self._loop = loop
            log.info("HCI BLE disconnect monitor active on %s", self._adapter)
            return True
        except Exception as exc:
            log.info("HCI BLE disconnect monitor unavailable on %s (%s)", self._adapter, exc)
            try:
                sock.close()  # type: ignore[possibly-undefined]
            except Exception:
                pass
            return False

    def stop(self) -> None:
        if self._sock is not None:
            try:
                if self._loop is not None:
                    self._loop.remove_reader(self._sock.fileno())
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
            self._loop = None

    def _on_readable(self) -> None:
        if self._sock is None:
            return
        try:
            while True:
                pkt = self._sock.recv(512)
                if not pkt:
                    break
                self.feed_packet(pkt)
        except BlockingIOError:
            pass
        except OSError as exc:
            log.debug("HCI monitor socket read ended: %s", exc)
            self.stop()

    def feed_packet(self, pkt: bytes) -> Optional[HciDisconnectEvent]:
        """Parses a single raw HCI event packet (indicator byte + header + payload)."""
        if len(pkt) < 3 or pkt[0] != HCI_EVENT_PKT:
            return None
        event_code = pkt[1]
        if event_code == HCI_EV_LE_META and len(pkt) >= 4:
            subevent = pkt[3]
            if subevent == LE_SUBEV_CONN_COMPLETE and len(pkt) >= 22:
                self._handle_le_conn_complete(
                    status=pkt[4],
                    handle=struct.unpack_from("<H", pkt, 5)[0] & 0x0FFF,
                    role_byte=pkt[7],
                    mac=":".join(f"{b:02X}" for b in reversed(pkt[9:15])),
                    interval_ms=struct.unpack_from("<H", pkt, 15)[0] * 1.25,
                    latency=struct.unpack_from("<H", pkt, 17)[0],
                    sup_timeout_ms=struct.unpack_from("<H", pkt, 19)[0] * 10,
                )
            elif subevent == LE_SUBEV_ENHANCED_CONN_COMPLETE and len(pkt) >= 34:
                self._handle_le_conn_complete(
                    status=pkt[4],
                    handle=struct.unpack_from("<H", pkt, 5)[0] & 0x0FFF,
                    role_byte=pkt[7],
                    mac=":".join(f"{b:02X}" for b in reversed(pkt[9:15])),
                    interval_ms=struct.unpack_from("<H", pkt, 27)[0] * 1.25,
                    latency=struct.unpack_from("<H", pkt, 29)[0],
                    sup_timeout_ms=struct.unpack_from("<H", pkt, 31)[0] * 10,
                )
            elif subevent == LE_SUBEV_CONN_UPDATE_COMPLETE and len(pkt) >= 13 and pkt[4] == 0:
                handle = struct.unpack_from("<H", pkt, 5)[0] & 0x0FFF
                link = self._links.get(handle)
                if link is not None:
                    link.interval_ms = struct.unpack_from("<H", pkt, 7)[0] * 1.25
                    link.latency = struct.unpack_from("<H", pkt, 9)[0]
                    link.sup_timeout_ms = struct.unpack_from("<H", pkt, 11)[0] * 10
            return None

        if event_code == HCI_EV_DISCONN_COMPLETE and len(pkt) >= 7:
            status = pkt[3]
            handle = struct.unpack_from("<H", pkt, 4)[0] & 0x0FFF
            reason = pkt[6]
            return self._handle_disconnect_complete(status=status, handle=handle, reason=reason)
        return None

    def _handle_le_conn_complete(
        self,
        *,
        status: int,
        handle: int,
        role_byte: int,
        mac: str,
        interval_ms: float,
        latency: int,
        sup_timeout_ms: int,
    ) -> None:
        role = "central" if role_byte == 0 else "peripheral"
        peer_label = self._peer_label(mac, role)
        if status != 0:
            log.warning(
                "HCI BLE CONNECT FAILED: %s (%s, role=%s) status=0x%02X (%s)",
                peer_label,
                mac,
                role,
                status,
                hci_reason_label(status),
            )
            return
        self._links[handle] = HciLinkInfo(
            handle=handle,
            mac=mac,
            role=role,
            interval_ms=interval_ms,
            latency=latency,
            sup_timeout_ms=sup_timeout_ms,
            connected_at=self._clock(),
        )
        log.info(
            "HCI BLE CONNECTED: %s (%s, role=%s, handle=0x%04X, interval=%.2fms, latency=%d, sup_timeout=%dms)",
            peer_label,
            mac,
            role,
            handle,
            interval_ms,
            latency,
            sup_timeout_ms,
        )

    def _handle_disconnect_complete(self, *, status: int, handle: int, reason: int) -> HciDisconnectEvent:
        now = self._clock()
        link = self._links.pop(handle, None)
        mac = link.mac if link is not None else None
        role = link.role if link is not None else None
        peer_label = self._peer_label(mac, role)
        duration_s = max(0.0, now - link.connected_at) if link is not None else None
        interval_ms = link.interval_ms if link is not None else None
        sup_timeout_ms = link.sup_timeout_ms if link is not None else None
        reason_name = hci_reason_label(reason)
        evt = HciDisconnectEvent(
            timestamp_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            handle=handle,
            mac=mac,
            peer_label=peer_label,
            role=role,
            reason_code=reason,
            reason_name=reason_name,
            status=status,
            duration_s=duration_s,
            interval_ms=interval_ms,
            sup_timeout_ms=sup_timeout_ms,
            monotonic_ts=now,
        )
        self._history.append(evt)
        if mac:
            self._last_by_mac[mac.upper()] = evt
        extra = ""
        if duration_s is not None:
            extra = f" after {duration_s:.1f}s (interval={interval_ms:.2f}ms, sup_timeout={sup_timeout_ms}ms)"
        log.warning(
            "HCI BLE DISCONNECT: %s (%s, role=%s, handle=0x%04X) reason=0x%02X (%s)%s",
            peer_label,
            mac or "unknown",
            role or "?",
            handle,
            reason,
            reason_name,
            extra,
        )
        return evt

    def recent_disconnect_for(self, mac: str, max_age_sec: float = 5.0) -> Optional[HciDisconnectEvent]:
        """Returns the most recent HCI disconnect event for `mac` if within `max_age_sec`."""
        evt = self._last_by_mac.get((mac or "").strip().upper())
        if evt is None:
            return None
        if 0.0 <= (self._clock() - evt.monotonic_ts) <= max_age_sec:
            return evt
        return None

    def recent_events(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self._history]
