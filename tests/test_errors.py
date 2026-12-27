from __future__ import annotations

import pytest

from logkeep.errors import fingerprint, level


@pytest.mark.parametrize(
    "text",
    [
        "2026-01-02 03:04:05,123 ERROR app.db: connection lost",
        "ERROR:  relation \"users\" does not exist",
        "2026-01-02 03:04:05.123 UTC [77] FATAL:  password authentication failed",
        "2026/01/02 03:04:05 [error] 29#29: *1 connect() failed",
        '{"level":"error","msg":"boom"}',
        '{"level":50,"time":1,"msg":"boom"}',
        '{"severity":"CRITICAL","message":"boom"}',
        'time="2026-01-02T03:04:05Z" level=error msg="boom"',
        "ValueError: bad input",
        "sqlalchemy.exc.OperationalError: (psycopg2) gone",
        "java.lang.NullPointerException: x",
        "Caused by: java.io.IOException: closed",
        "TypeError: Cannot read properties of undefined",
        "Error: Cannot find module 'x'",
        "panic: runtime error: index out of range",
        "Uncaught Exception",
        "Traceback (most recent call last):",
    ],
)  # fmt: skip
def test_error_lines(text: str) -> None:
    assert level(text) == "error"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "INFO finished with 0 errors",
        "GET /errors 200",
        "INFO retrying after ERROR from upstream",
        '{"level":"info","msg":"ERROR rate is 0"}',
        '{"level":30,"msg":"error handled"}',
        'level=info msg="ERROR count 0"',
        "listening on port 80",
        "ErrorBoundary mounted",
        "loaded error pages from /etc/nginx",
        "{not json ERRORS",
    ],
)
def test_other_lines(text: str) -> None:
    assert level(text) == ""


def test_warnings() -> None:
    assert level("WARNING: low disk") == "warn"
    assert level('{"level":40,"msg":"slow"}') == "warn"


def key(text: str) -> str:
    found = fingerprint(text)
    assert found is not None
    return found[0]


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("2026-01-02 03:04:05 ERROR job 17 failed", "2026-02-03 13:14:15 ERROR job 99 failed"),
        ("ERROR user a@b.co not found", "ERROR user long.name@example.com not found"),
        (
            "ERROR order 5f0c1f9e-7c5b-4a51-9d0e-2f8f0a1b2c3d",
            "ERROR order 00000000-1111-2222-3333-444444444444",
        ),
        ("ERROR at 0xdeadbeef", "ERROR at 0x1"),
        ('{"level":"error","msg":"boom","id":1}', '{"level":"error","msg":"boom","id":"x"}'),
        ("ERROR from 10.0.0.1:5432", "ERROR from 192.168.10.20:1"),
    ],
)
def test_details_do_not_make_a_new_error(one: str, two: str) -> None:
    assert key(one) == key(two)


def test_different_errors_stay_apart() -> None:
    assert key('ERROR relation "users" missing') != key('ERROR relation "orders" missing')
    assert key('{"level":"error","msg":"a"}') != key('{"level":"error","msg":"b"}')


def test_traceback_header_identifies_nothing() -> None:
    assert fingerprint("Traceback (most recent call last):") is None
