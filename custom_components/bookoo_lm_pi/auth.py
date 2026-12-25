"""Replay-proof Bookoo-HMAC client authentication for the BOOKOO LM Bridge integration."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from typing import Any

import aiohttp

from .const import AUTH_CHALLENGE_PATH, HTTP_TIMEOUT_SECONDS

HMAC_SCHEME = "Bookoo-HMAC"


def derive_master_key(password: str, salt_hex: str, iterations: int) -> bytes:
    """Derives the 32-byte PBKDF2-HMAC-SHA256 master key locally (never sends password)."""
    return hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt_hex),
        int(iterations),
    )


def build_bookoo_hmac_header(
    master_key: bytes,
    method: str,
    raw_path: str,
    body: bytes = b"",
    *,
    ts: int | None = None,
    nonce: str | None = None,
) -> str:
    """Computes an ``Authorization: Bookoo-HMAC`` header for a single HTTP request."""
    req_ts = int(time.time()) if ts is None else int(ts)
    req_nonce = secrets.token_hex(16) if nonce is None else nonce
    body_hash = hashlib.sha256(body or b"").hexdigest()
    canonical = f"{method.upper()}\n{raw_path}\n{req_ts}\n{req_nonce}\n{body_hash}".encode("utf-8")
    sig = hmac.new(master_key, canonical, hashlib.sha256).hexdigest()
    return f"{HMAC_SCHEME} ts={req_ts}, nonce={req_nonce}, sig={sig}"


class BookooHmacClient:
    """Caches PBKDF2 master key + server clock offset and signs each request with a fresh nonce."""

    def __init__(self, base_url: str, password: str | None = None) -> None:
        self._base_url = base_url.rstrip("/")
        self._password = (password or "").strip() or None
        self._salt_hex: str | None = None
        self._iterations: int = 0
        self._master_key: bytes | None = None
        self._clock_offset: int = 0
        self._challenge_fetched: bool = False
        self._lock = asyncio.Lock()

    @property
    def has_password(self) -> bool:
        return self._password is not None

    @property
    def has_key(self) -> bool:
        return self._master_key is not None

    def invalidate(self) -> None:
        self._salt_hex = None
        self._iterations = 0
        self._master_key = None
        self._challenge_fetched = False

    async def async_ensure_key(
        self,
        session: aiohttp.ClientSession,
        *,
        force_refresh: bool = False,
    ) -> bool:
        """Fetches /api/auth/challenge and derives the cached master key when lock is enabled."""
        if not self._password:
            return False
        if not force_refresh and self._challenge_fetched and self._master_key is not None:
            return True

        async with self._lock:
            if not force_refresh and self._challenge_fetched and self._master_key is not None:
                return True
            url = f"{self._base_url}{AUTH_CHALLENGE_PATH}"
            timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
            async with session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    self._master_key = None
                    self._challenge_fetched = True
                    return False
                data: Any = await resp.json()
            if not isinstance(data, dict):
                self._master_key = None
                self._challenge_fetched = True
                return False

            server_time = data.get("server_time")
            if isinstance(server_time, (int, float)):
                self._clock_offset = int(round(float(server_time) - time.time()))

            if not data.get("enabled"):
                self._salt_hex = None
                self._iterations = 0
                self._master_key = None
                self._challenge_fetched = True
                return False

            salt_hex = str(data.get("salt") or "").strip().lower()
            iterations = int(data.get("iterations") or 0)
            if len(salt_hex) < 16 or iterations < 10_000:
                self._master_key = None
                self._challenge_fetched = True
                return False

            if self._master_key is None or salt_hex != self._salt_hex or iterations != self._iterations:
                self._master_key = await asyncio.to_thread(
                    derive_master_key, self._password, salt_hex, iterations
                )
                self._salt_hex = salt_hex
                self._iterations = iterations
            self._challenge_fetched = True
            return True

    def build_headers(
        self,
        method: str,
        raw_path: str,
        body: bytes = b"",
    ) -> dict[str, str]:
        """Returns a fresh per-request signed Authorization header dict (or empty if unlocked)."""
        if self._master_key is None:
            return {}
        ts = int(time.time()) + self._clock_offset
        return {
            "Authorization": build_bookoo_hmac_header(
                self._master_key,
                method,
                raw_path,
                body,
                ts=ts,
            )
        }
