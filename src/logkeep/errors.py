"""Decide whether a line reports an error, and group errors that differ only in details."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

SAMPLE_LENGTH = 500

_ERROR_LEVELS = {
    "error", "err", "fatal", "critical", "crit", "panic", "severe", "emerg", "emergency", "alert",
}  # fmt: skip
_WARN_LEVELS = {"warn", "warning"}
_LEVEL_KEYS = ("level", "severity", "lvl", "loglevel", "levelname", "log.level")
_MESSAGE_KEYS = ("msg", "message", "error", "err", "event", "exception")

_LOGFMT = re.compile(r"""(?:^|\s)(?:level|lvl|severity)=["']?([A-Za-z]+)""")
# A level word near the start of the line, as most loggers print it.
_LEVEL_WORD = re.compile(
    r"\b(ERROR|FATAL|CRITICAL|CRIT|PANIC|SEVERE|EMERG|ALERT|WARN|WARNING|INFO|DEBUG|TRACE|NOTICE|LOG)\b"
    r"|\[(error|crit|alert|emerg|fatal|warn|warning|info|debug|notice)\]"
)
_HEAD = 120
# Uncaught exceptions and messages that carry no level: "ValueError: x", "java.io.IOException: x",
# "panic: x", "error: x".
_EXCEPTION = re.compile(
    r"^(?:Caused by: |Uncaught |Unhandled |Exception in thread \"[^\"]*\" )?"
    r"(?:[A-Za-z_$][\w$]*[.:]{1,2})*(?:[A-Z][\w$]*)?(?:Error|Exception)\b(?=:|$|\s\[)"
    r"|^(?:panic|fatal|fatal error|error|npm error|npm ERR!)(?::|\s)\s*\S"
    r"|^(?:Uncaught|Unhandled)\s",
)
_TRACEBACK = re.compile(r"^Traceback \(most recent call last\):?$")

_NOISE = [
    (re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?"), "<time>"),
    (re.compile(r"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b"), "<id>"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "<email>"),
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "<hex>"),
    (re.compile(r"\b(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,}\b"), "<hex>"),
    (re.compile(r"\d+"), "<n>"),
]


def _json_object(text: str) -> dict[str, Any] | None:
    start = text.find("{", 0, 64)
    if start < 0 or not text.rstrip().endswith("}"):
        return None
    try:
        value = json.loads(text[start:])
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _rank(word: str) -> str:
    word = word.lower()
    if word in _ERROR_LEVELS:
        return "error"
    return "warn" if word in _WARN_LEVELS else ""


def _json_level(record: dict[str, Any]) -> str | None:
    for key in _LEVEL_KEYS:
        value = record.get(key)
        if isinstance(value, str):
            return _rank(value)
        # pino and bunyan: 40 is warn, 50 is error, 60 is fatal.
        if isinstance(value, int) and not isinstance(value, bool) and value >= 10:
            return "error" if value >= 50 else "warn" if value >= 40 else ""
    return None


def level(text: str) -> str:
    """Return "error", "warn" or "" for one log line."""
    if "{" in text[:64]:
        record = _json_object(text)
        if record is not None:
            found = _json_level(record)
            if found is not None:
                return found
    match = _LOGFMT.search(text)
    if match:
        return _rank(match[1])
    match = _LEVEL_WORD.search(text, 0, _HEAD)
    if match:
        return _rank(match[1] or match[2])
    if _EXCEPTION.match(text) or _TRACEBACK.match(text):
        return "error"
    return ""


def fingerprint(text: str) -> tuple[str, str] | None:
    """Return (group key, sample) for an error line, or None when it cannot identify an error."""
    if _TRACEBACK.match(text):
        return None  # the line that names the exception follows
    message = text
    record = _json_object(text) if "{" in text[:64] else None
    if record is not None:
        for key in _MESSAGE_KEYS:
            value = record.get(key)
            if isinstance(value, dict):
                value = value.get("message")
            if isinstance(value, str) and value:
                message = value
                break
    message = message[:SAMPLE_LENGTH]
    for pattern, replacement in _NOISE:
        message = pattern.sub(replacement, message)
    key = hashlib.sha256(message.strip().encode("utf-8", "replace")).hexdigest()[:16]
    return key, text[:SAMPLE_LENGTH]
