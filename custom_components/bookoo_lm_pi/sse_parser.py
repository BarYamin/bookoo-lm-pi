"""Pure-Python URL & Server-Sent Events helpers for BOOKOO LM Bridge."""

from __future__ import annotations

import json
from typing import Any


def normalize_base_url(raw: str) -> str:
    """Normalizes a user-entered host or URL into 'http(s)://host[:port]'."""
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return "http://bookoo-bridge.local"
    if not cleaned.startswith(("http://", "https://")):
        cleaned = f"http://{cleaned}"
    return cleaned


def parse_sse_data_line(raw_line: bytes | str) -> dict[str, Any] | None:
    """Parses a single SSE 'data: {...}' line into a status payload dict."""
    if isinstance(raw_line, bytes):
        line = raw_line.decode("utf-8", errors="replace").strip()
    else:
        line = raw_line.strip()

    if not line.startswith("data:"):
        return None
    payload_str = line[5:].strip()
    if not payload_str:
        return None
    try:
        parsed = json.loads(payload_str)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    if "bookoo" not in parsed or "mini" not in parsed:
        return None
    return parsed
