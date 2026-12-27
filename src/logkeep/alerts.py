"""Send one message the first time an error is seen, to a webhook and/or an ntfy topic."""

from __future__ import annotations

import collections
import json
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from logkeep import __version__

ATTEMPTS = 3
RETRY_DELAY = 2.0
TIMEOUT = 10
RATE_LIMIT = 10
RATE_WINDOW = 300.0
NEW_ERROR = "New error in "


@dataclass(frozen=True)
class Alert:
    kind: str  # "new_error", "suppressed" or "test"
    service: str
    text: str
    container: str = ""
    ts: int = 0
    fingerprint: str = ""
    count: int = 1

    @property
    def title(self) -> str:
        if self.kind == "new_error":
            return NEW_ERROR + self.service
        if self.kind == "suppressed":
            return f"{self.count} more new errors"
        return "logkeep test alert"


class AlertError(Exception):
    """An alert could not be delivered."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirected POST would silently become a GET without the message."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def check_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"not an http or https address: {url!r}")
    return url


@dataclass(frozen=True)
class Target:
    webhook: str | None = None
    ntfy: str | None = None
    ntfy_token: str | None = None

    def __bool__(self) -> bool:
        return bool(self.webhook or self.ntfy)

    def requests(self, alert: Alert) -> list[urllib.request.Request]:
        result = []
        agent = {"User-Agent": f"logkeep/{__version__}"}
        if self.webhook:
            time_text = datetime.fromtimestamp(alert.ts / 1e9, timezone.utc).isoformat()
            summary = f"{alert.title}: {alert.text}"
            body = {
                "version": 1,
                "type": alert.kind,
                "service": alert.service,
                "container": alert.container,
                "time": time_text,
                "message": alert.text,
                "fingerprint": alert.fingerprint,
                "count": alert.count,
                # Slack and Mattermost show `text`, Discord shows `content`.
                "text": summary,
                "content": summary,
            }
            result.append(
                urllib.request.Request(
                    self.webhook,
                    json.dumps(body).encode(),
                    {**agent, "Content-Type": "application/json"},
                )
            )
        if self.ntfy:
            headers = {
                **agent,
                "Content-Type": "text/plain; charset=utf-8",
                "Title": alert.title.encode("ascii", "replace").decode(),
                "Priority": "default" if alert.kind == "test" else "high",
            }
            if self.ntfy_token:
                headers["Authorization"] = f"Bearer {self.ntfy_token}"
            result.append(
                urllib.request.Request(self.ntfy, alert.text.encode("utf-8", "replace"), headers)
            )
        return result


def _describe(request: urllib.request.Request) -> str:
    # Webhook paths and ntfy topics work like passwords, so only the host is named.
    return urllib.parse.urlsplit(request.full_url).hostname or "the alert address"


def deliver(
    target: Target, alert: Alert, sleep: Callable[[float], object] = time.sleep
) -> list[str]:
    """Send to every address. Returns one description per address that failed."""
    failures = []
    for request in target.requests(alert):
        problem = ""
        for attempt in range(ATTEMPTS):
            if attempt:
                sleep(RETRY_DELAY * 2 ** (attempt - 1))
            try:
                with _opener.open(request, timeout=TIMEOUT):
                    problem = ""
                    break
            except urllib.error.HTTPError as error:
                problem = f"HTTP {error.code}"
                error.close()
                if error.code < 500 and error.code != 429:
                    break
            except (OSError, ValueError) as error:
                problem = str(getattr(error, "reason", error))
        if problem:
            failures.append(f"{_describe(request)}: {problem}")
    return failures


class Notifier:
    """Delivers alerts on its own thread, at most RATE_LIMIT per RATE_WINDOW."""

    def __init__(self, target: Target, report: Callable[[str], None]) -> None:
        self._target = target
        self._report = report
        self._queue: queue.Queue[Alert | None] = queue.Queue(maxsize=1000)
        self._sent: collections.deque[float] = collections.deque()
        self._suppressed: collections.Counter[str] = collections.Counter()
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name="alerts", daemon=True)
        self._thread.start()

    def send(self, alert: Alert) -> None:
        if not self._target:
            return
        try:
            self._queue.put_nowait(alert)
        except queue.Full:
            self._report("alert queue is full; an alert was dropped")

    def close(self) -> None:
        self._stopping.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            return
        self._thread.join(TIMEOUT)

    def _run(self) -> None:
        while True:
            now = time.monotonic()
            while self._sent and now - self._sent[0] >= RATE_WINDOW:
                self._sent.popleft()
            wait = None
            if self._suppressed:
                if len(self._sent) < RATE_LIMIT:
                    self._summarise()
                    continue
                wait = self._sent[0] + RATE_WINDOW - now
            try:
                alert = self._queue.get(timeout=wait)
            except queue.Empty:
                continue
            if alert is None:
                return
            if len(self._sent) >= RATE_LIMIT:
                self._suppressed[alert.service] += 1
            else:
                self._deliver(alert)

    def _summarise(self) -> None:
        count = self._suppressed.total()
        parts = [f"{service}: {n}" for service, n in self._suppressed.most_common(20)]
        services = ", ".join(self._suppressed)[:200]
        self._suppressed.clear()
        self._deliver(
            Alert("suppressed", services, "\n".join(parts), ts=time.time_ns(), count=count)
        )

    def _deliver(self, alert: Alert) -> None:
        self._sent.append(time.monotonic())
        for failure in deliver(self._target, alert, self._stopping.wait):
            self._report(f"alert not delivered to {failure}")
