from __future__ import annotations

import time

import pytest

from logkeep.units import SECOND, format_size, iso, parse_duration, parse_size, parse_time


def test_sizes() -> None:
    assert parse_size("2GB") == 2 * 10**9
    assert parse_size("500m") == 500 * 10**6
    assert parse_size("1.5GiB") == 3 * 2**29
    assert parse_size("20000000") == 20_000_000
    assert format_size(1_500_000) == "1.5 MB"


@pytest.mark.parametrize("text", ["", "GB", "-1GB", "2 parsecs"])
def test_invalid_sizes(text: str) -> None:
    with pytest.raises(ValueError):
        parse_size(text)


def test_times() -> None:
    assert parse_duration("7d") == 7 * 86_400 * SECOND
    assert abs(parse_time("1h") - (time.time_ns() - 3600 * SECOND)) < SECOND
    exact = "2026-01-02T03:04:05.123456789Z"
    assert iso(parse_time(exact)) == exact
    assert parse_time("2026-01-02T03:04:05+00:00") == parse_time("2026-01-02T03:04:05Z")
    assert parse_time("1767323045000000006") == 1767323045000000006


@pytest.mark.parametrize("text", ["", "yesterday", "12", "0d", "2026-99-99"])
def test_invalid_times(text: str) -> None:
    with pytest.raises(ValueError):
        parse_time(text)
