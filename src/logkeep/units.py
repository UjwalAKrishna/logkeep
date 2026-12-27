"""Parse and format sizes, durations and times."""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone

from logkeep.docker import parse_timestamp

SECOND = 10**9
_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*([kmgt]?)(i?)b?", re.IGNORECASE)
_DURATION = re.compile(r"(\d+(?:\.\d+)?)\s*([smhdw])", re.IGNORECASE)
_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86_400, "w": 604_800}


def parse_size(text: str) -> int:
    match = _SIZE.fullmatch(text.strip())
    if match is None:
        raise ValueError(f"invalid size {text!r}; use for example 500MB or 2GB")
    power = " kmgt".index(match[2].lower() or " ")
    return int(float(match[1]) * (1024 if match[3] else 1000) ** power)


def parse_duration(text: str) -> int:
    """Nanoseconds."""
    match = _DURATION.fullmatch(text.strip())
    if match is None or float(match[1]) == 0:
        raise ValueError(f"invalid duration {text!r}; use for example 30m, 12h or 7d")
    return int(float(match[1]) * _SECONDS[match[2].lower()] * SECOND)


def parse_time(text: str) -> int:
    """Nanoseconds of an age ("6h"), an ISO 8601 time or a number of nanoseconds."""
    text = text.strip()
    if text.isascii() and text.isdigit():
        if len(text) == 19:
            return int(text)
    elif _DURATION.fullmatch(text):
        return time.time_ns() - parse_duration(text)
    else:
        # Keeps nanoseconds, which datetime would cut.
        exact = parse_timestamp(text.encode("utf-8", "replace"))
        if exact is not None and exact[1] == len(text):
            return exact[0]
        try:
            parsed = datetime.fromisoformat(text)
            return int(parsed.timestamp()) * SECOND + parsed.microsecond * 1000
        except (ValueError, OverflowError, OSError):
            pass
    raise ValueError(f"invalid time {text!r}; use for example 6h or 2026-01-31T18:00:00Z")


def iso(ts: int) -> str:
    """RFC 3339 in UTC with all nine digits."""
    moment = datetime.fromtimestamp(ts // SECOND, timezone.utc)
    return f"{moment:%Y-%m-%dT%H:%M:%S}.{ts % SECOND:09d}Z"


def format_size(size: float) -> str:
    for unit in ("B", "kB", "MB", "GB"):
        if size < 1000:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.1f} TB"
