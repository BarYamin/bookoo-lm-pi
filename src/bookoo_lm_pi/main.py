"""Daemon entrypoint for the Raspberry Pi BOOKOO <-> Linea Mini BLE bridge + Web Portal."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
from pathlib import Path
from typing import Any

from . import acaia_protocol as acaia
from .bluez_gatt import LineaMiniBluezServer
from .bookoo_client import BookooBleClient
from .state_machine import BridgeSession
from .web_server import LogRingBuffer, PortalCallbacks, WebPortalServer

log = logging.getLogger("bookoo_lm_pi")


def _load_persisted_name(state_file: Path) -> str | None:
    if not state_file.exists():
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        name = str(data.get("advertise_name") or "").strip()[:20]
        return name or None
    except Exception:
        return None


def _save_persisted_name(state_file: Path, advertise_name: str) -> None:
    try:
        existing: dict[str, Any] = {}
        if state_file.exists():
            existing = json.loads(state_file.read_text(encoding="utf-8"))
        existing["advertise_name"] = advertise_name
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    except Exception as exc:
        log.debug("Could not persist advertise_name to %s: %s", state_file, exc)


async def run_daemon(
    advertise_name: str,
    adapter: str,
    bookoo_mac: str | None,
    state_file: Path,
    web_port: int,
    log_buffer: LogRingBuffer,
) -> None:
    effective_name = _load_persisted_name(state_file) or advertise_name
    session = BridgeSession()
    bookoo_client = BookooBleClient(
        session=session,
        adapter=adapter,
        pinned_mac=bookoo_mac,
        state_file=state_file,
    )

    async def _relay_tare() -> None:
        await bookoo_client.send_tare()

    lm_server = LineaMiniBluezServer(
        session=session,
        advertise_name=effective_name,
        adapter=adapter,
        on_bookoo_tare=_relay_tare,
        on_bookoo_timer=bookoo_client.send_timer,
    )

    def _get_status() -> dict[str, Any]:
        return {
            "bookoo": {
                "connected": bookoo_client.is_connected,
                "fresh": session.is_weight_fresh(),
                "grams": round(session.weight_grams, 2),
                "flow_gps": round(session.flow_gps, 2),
                "battery": session.battery_percent,
                "bound_mac": bookoo_client.bound_mac,
                "bound_name": bookoo_client.bound_name,
                "scanning": bookoo_client.is_scanning,
            },
            "mini": {
                "advertising": lm_server.is_advertising and not session.subscribed,
                "connected": session.subscribed,
                "lm_bbw": session.lm_gateway_mode,
                "streaming": session.subscribed and session.streaming_enabled,
                "stream_hz": int(1000 // max(1, session.stream_interval_ms)),
                "advertise_name": lm_server.advertise_name,
                "static_mac": lm_server.adapter_mac,
                "timer_s": round(session.timer_elapsed_sec(), 1),
                "timer_running": session.timer_running,
            },
            "logs": log_buffer.snapshot(),
        }

    async def _set_name(raw_name: str) -> str:
        updated = await lm_server.set_advertise_name(raw_name)
        _save_persisted_name(state_file, updated)
        return updated

    web_server = WebPortalServer(
        callbacks=PortalCallbacks(
            get_status=_get_status,
            scan_bookoo=bookoo_client.scan_nearby,
            bind_bookoo=bookoo_client.bind_scale,
            forget_bookoo=bookoo_client.forget_scale,
            tare_bookoo=bookoo_client.send_tare,
            set_advertise_name=_set_name,
            clear_logs=log_buffer.clear,
        ),
        port=web_port,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await lm_server.start()
    bookoo_client.start()
    await web_server.start()
    log.info("BOOKOO <-> Linea Mini bridge running (adapter=%s, name=%s)", adapter, lm_server.advertise_name)

    try:
        await stop_event.wait()
    finally:
        log.info("Shutting down bridge...")
        await web_server.stop()
        await bookoo_client.stop()
        await lm_server.stop()


def cli() -> None:
    parser = argparse.ArgumentParser(
        description="Headless Raspberry Pi BLE bridge between BOOKOO scale and La Marzocco Linea Mini."
    )
    parser.add_argument(
        "--name",
        default=os.environ.get("ADVERTISE_NAME", acaia.DEFAULT_ADVERTISE_NAME),
        help="BLE local name to advertise (default: LMZ-BOOKOO)",
    )
    parser.add_argument(
        "--adapter",
        default=os.environ.get("ADAPTER", "hci0"),
        help="BlueZ HCI adapter name (default: hci0)",
    )
    parser.add_argument(
        "--bookoo-mac",
        default=os.environ.get("BOOKOO_MAC") or None,
        help="Optional BOOKOO MAC address to pin (auto-binds first BOOKOO if omitted)",
    )
    parser.add_argument(
        "--state-file",
        default=os.environ.get("STATE_FILE", "/var/lib/bookoo-lm-pi/state.json"),
        help="Path to persist auto-bound BOOKOO MAC and portal settings",
    )
    parser.add_argument(
        "--web-port",
        type=int,
        default=int(os.environ.get("WEB_PORT", "80")),
        help="HTTP Web Portal port (default: 80; 0 to disable)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=os.environ.get("LOG_LEVEL", "INFO").upper() == "DEBUG",
        help="Enable debug logging",
    )
    args = parser.parse_args()

    log_buffer = LogRingBuffer(capacity=120)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger().addHandler(log_buffer)

    asyncio.run(
        run_daemon(
            advertise_name=args.name,
            adapter=args.adapter,
            bookoo_mac=args.bookoo_mac,
            state_file=Path(args.state_file),
            web_port=args.web_port,
            log_buffer=log_buffer,
        )
    )


if __name__ == "__main__":
    cli()
