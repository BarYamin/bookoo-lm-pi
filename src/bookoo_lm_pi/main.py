"""Daemon entrypoint for the Raspberry Pi BOOKOO <-> Linea Mini BLE bridge."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
from pathlib import Path

from . import acaia_protocol as acaia
from .bluez_gatt import LineaMiniBluezServer
from .bookoo_client import BookooBleClient
from .state_machine import BridgeSession

log = logging.getLogger("bookoo_lm_pi")


async def run_daemon(
    advertise_name: str,
    adapter: str,
    bookoo_mac: str | None,
    state_file: Path,
) -> None:
    session = BridgeSession()
    bookoo_client = BookooBleClient(
        session=session,
        adapter=adapter,
        pinned_mac=bookoo_mac,
        state_file=state_file,
    )
    lm_server = LineaMiniBluezServer(
        session=session,
        advertise_name=advertise_name,
        adapter=adapter,
        on_bookoo_tare=bookoo_client.send_tare,
        on_bookoo_timer=bookoo_client.send_timer,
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
    log.info("BOOKOO <-> Linea Mini bridge running (adapter=%s, name=%s)", adapter, advertise_name)

    try:
        await stop_event.wait()
    finally:
        log.info("Shutting down bridge...")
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
        help="Path to persist auto-bound BOOKOO MAC",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=os.environ.get("LOG_LEVEL", "INFO").upper() == "DEBUG",
        help="Enable debug logging",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    asyncio.run(
        run_daemon(
            advertise_name=args.name,
            adapter=args.adapter,
            bookoo_mac=args.bookoo_mac,
            state_file=Path(args.state_file),
        )
    )


if __name__ == "__main__":
    cli()
