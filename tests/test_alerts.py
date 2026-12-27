from __future__ import annotations

import json
import time

import pytest
from conftest import Receiver, wait_for

from logkeep import alerts
from logkeep.alerts import Alert, Notifier, Target, check_url, deliver

ALERT = Alert("new_error", "shop/web", "ERROR ✓ boom", container="shop-web-1", ts=10**18)


def no_sleep(_: float) -> None:
    pass


def test_retries_until_delivered(receiver: Receiver) -> None:
    receiver.answers = [503, 429]
    assert deliver(Target(webhook=receiver.url), ALERT, no_sleep) == []
    assert len(receiver.received) == 3


def test_gives_up_and_hides_the_address(receiver: Receiver) -> None:
    receiver.answers = [500] * 9
    failures = deliver(Target(webhook=receiver.url + "/secret-token"), ALERT, no_sleep)
    assert failures == ["127.0.0.1: HTTP 500"]
    assert len(receiver.received) == alerts.ATTEMPTS


@pytest.mark.parametrize("status", [404, 302])
def test_permanent_failures_are_not_retried(receiver: Receiver, status: int) -> None:
    receiver.answers = [status]
    assert deliver(Target(webhook=receiver.url), ALERT, no_sleep) == [f"127.0.0.1: HTTP {status}"]
    assert len(receiver.received) == 1


def test_unreachable_address(receiver: Receiver) -> None:
    receiver.server.shutdown()
    receiver.server.server_close()
    (failure,) = deliver(Target(ntfy=receiver.url), ALERT, no_sleep)
    assert failure.startswith("127.0.0.1: ")


def test_ntfy_token_and_encoding(receiver: Receiver) -> None:
    alert = Alert("new_error", "café", "ERROR ✓", ts=1)
    assert deliver(Target(ntfy=receiver.url + "/t", ntfy_token="tk"), alert, no_sleep) == []
    path, headers, body = receiver.received[0]
    assert (path, headers["Authorization"], headers["Title"]) == (
        "/t",
        "Bearer tk",
        "New error in caf?",
    )
    assert body.decode() == "ERROR ✓"


def test_rate_limit_ends_in_one_summary(
    receiver: Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(alerts, "RATE_LIMIT", 3)
    monkeypatch.setattr(alerts, "RATE_WINDOW", 1.0)
    notifier = Notifier(Target(webhook=receiver.url), lambda _: None)
    for i in range(10):
        notifier.send(Alert("new_error", "web" if i % 2 else "api", f"error {i}", ts=1))
    wait_for(lambda: len(receiver.received) == 4)
    time.sleep(0.3)
    notifier.close()
    bodies = [json.loads(body) for _, _, body in receiver.received]
    assert [body["type"] for body in bodies] == ["new_error"] * 3 + ["suppressed"]
    assert bodies[3]["count"] == 7
    assert bodies[3]["message"].splitlines() == ["web: 4", "api: 3"]


@pytest.mark.parametrize("url", ["ftp://x/y", "https://", "ntfy.sh/topic"])
def test_invalid_urls(url: str) -> None:
    with pytest.raises(ValueError):
        check_url(url)
