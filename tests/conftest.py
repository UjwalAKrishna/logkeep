from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fake_docker import FakeDocker

from logkeep import collector as collector_module
from logkeep.alerts import Notifier, Target
from logkeep.collector import Collector, Hub
from logkeep.docker import DockerClient
from logkeep.server import App, Server
from logkeep.store import DAY, Store


def free_port() -> int:
    """A free port from the range reserved for this project's local servers."""
    for port in range(18200, 18300):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port between 18200 and 18299")


def wait_for(condition: Callable[[], Any], timeout: float = 15.0) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        assert time.monotonic() < deadline, f"timed out: {condition}"
        time.sleep(0.02)


class Instance:
    """logkeep running in this process against a fake Docker daemon."""

    def __init__(self, url: str, directory: Path, target: Target | None = None, **options: Any):
        self.reports: list[str] = []
        self.store = Store(directory, retention=options.pop("retention", 30 * DAY), **options)
        self.hub = Hub()
        self.notifier = Notifier(target or Target(), self.reports.append)
        self.collector = Collector(
            DockerClient(url), self.store, self.notifier, self.hub, self.reports.append
        )
        app = App(self.store, self.hub, docker=lambda: self.collector.status, alerts=bool(target))
        self.port = free_port()
        self.server = Server(("127.0.0.1", self.port), app)
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.collector.start()

    def stop(self) -> None:
        self.collector.stop()
        self.server.shutdown()
        self.server.server_close()
        self.notifier.close()
        self.store.close()

    def get(self, path: str, headers: dict[str, str] | None = None) -> tuple[int, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request("GET", path, headers=headers or {})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def texts(self, service: str | None = None) -> list[str]:
        ids = [s.id for s in self.store.services() if service in (None, s.label)]
        return [line.text for line in self.store.lines(service_ids=ids, limit=100_000).lines]

    def kinds(self, service: str) -> list[str]:
        ids = [s.id for s in self.store.services() if s.label == service]
        return [event.kind for event in self.store.events(service_ids=ids)]


@pytest.fixture
def docker() -> Iterator[FakeDocker]:
    fake = FakeDocker(("127.0.0.1", free_port()))
    yield fake
    fake.stop()


@pytest.fixture
def launch(
    docker: FakeDocker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., Instance]]:
    monkeypatch.setattr(collector_module, "RECONNECT_MAX", 0.2)
    running: list[Instance] = []

    def start(target: Target | None = None, **options: Any) -> Instance:
        instance = Instance(docker.url, tmp_path / "data", target, **options)
        running.append(instance)
        return instance

    yield start
    for instance in running:
        instance.stop()


class Receiver:
    """Records what is posted to it. ``answers`` are the next status codes, then 200."""

    def __init__(self) -> None:
        self.received: list[tuple[str, dict[str, str], bytes]] = []
        self.answers: list[int] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.received.append((self.path, dict(self.headers), body))
                self.send_response(outer.answers.pop(0) if outer.answers else 200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", free_port()), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    value = Receiver()
    yield value
    value.server.shutdown()
    value.server.server_close()
