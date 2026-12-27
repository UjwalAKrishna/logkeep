"""A Docker Engine API server for tests and the demo, with scripted containers.

It covers what logkeep uses: version, container list, inspect, logs (multiplexed and TTY, since,
follow) and events (since, until). Bodies are chunked and streams stay open as with the real
daemon. Messages are split at 16 KB like the json-file driver does.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import socketserver
import struct
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

SECOND = 10**9
PART = 16 * 1024
NEVER = "0001-01-01T00:00:00Z"


def stamp(ns: int) -> str:
    seconds = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ns // SECOND))
    return f"{seconds}.{ns % SECOND:09d}Z"


@dataclass
class FakeContainer:
    id: str
    name: str
    image: str
    image_id: str
    labels: dict[str, str]
    tty: bool
    created: int
    state: str = "created"
    started: int = 0
    finished: int = 0
    exit_code: int = 0
    oom: bool = False
    restarts: int = 0
    log: list[tuple[int, str, bytes]] = field(default_factory=list)
    log_error: str | None = None


class FakeDocker:
    def __init__(self, address: Any = ("127.0.0.1", 0)) -> None:
        self.changed = threading.Condition()
        self.containers: dict[str, FakeContainer] = {}
        self.events: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str]] = []
        self.generation = 0  # goes up when all connections are cut
        self._ids = itertools.count(1)
        self._last = 0
        self._address = address
        self._server: socketserver.BaseServer | None = None
        self.serve()

    # -------------------------------------------------------------- server

    def serve(self) -> None:
        if isinstance(self._address, str):
            server: Any = _UnixServer(self._address, _Handler)
        else:
            server = _TcpServer(self._address, _Handler)
            self._address = server.server_address  # the same port after a restart
        server.docker = self
        self._server = server
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()

    def stop(self) -> None:
        """Like stopping the daemon: open streams end, new connections are refused."""
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        with self.changed:
            self.generation += 1
            self.changed.notify_all()

    @property
    def url(self) -> str:
        if isinstance(self._address, str):
            return f"unix://{self._address}"
        return f"tcp://127.0.0.1:{self._address[1]}"

    # -------------------------------------------------------------- script

    def now(self) -> int:
        """The time, never the same twice. The clock of Windows moves in steps."""
        with self.changed:
            self._last = max(time.time_ns(), self._last + 1000)
            return self._last

    def _emit(self, container: FakeContainer, action: str, ts: int, **attributes: str) -> None:
        self.events.append(
            {
                "Type": "container",
                "Action": action,
                "Actor": {
                    "ID": container.id,
                    "Attributes": {"name": container.name, "image": container.image, **attributes},
                },
                "time": ts // SECOND,
                "timeNano": ts,
            }
        )
        self.changed.notify_all()

    def create(
        self,
        name: str,
        *,
        project: str = "",
        service: str = "",
        number: str = "1",
        image: str = "app:1",
        labels: dict[str, str] | None = None,
        tty: bool = False,
        at: int | None = None,
    ) -> FakeContainer:
        at = at or self.now()
        all_labels = dict(labels or {})
        if project:
            all_labels |= {
                "com.docker.compose.project": project,
                "com.docker.compose.service": service,
                "com.docker.compose.container-number": number,
            }
        docker_id = hashlib.sha256(f"container {next(self._ids)}".encode()).hexdigest()
        image_id = "sha256:" + hashlib.sha256(image.encode()).hexdigest()
        container = FakeContainer(docker_id, name, image, image_id, all_labels, tty, at)
        with self.changed:
            self.containers[docker_id] = container
            self._emit(container, "create", at)
        return container

    def start(self, container: FakeContainer, at: int | None = None) -> None:
        with self.changed:
            container.restarts += container.started > 0
            container.started = at or self.now()
            container.state = "running"
            container.oom = False
            self._emit(container, "start", container.started)

    def run(self, name: str, **options: Any) -> FakeContainer:
        container = self.create(name, **options)
        self.start(container, options.get("at"))
        return container

    def log(
        self, container: FakeContainer, text: str, *, stream: str = "stdout", at: int | None = None
    ) -> int:
        at = at or self.now()
        data = text.encode("utf-8", "surrogateescape") + b"\n"
        with self.changed:
            if container.log and at <= container.log[-1][0]:
                at = container.log[-1][0] + 1
            for index, start in enumerate(range(0, len(data), PART)):
                container.log.append((at + index, stream, data[start : start + PART]))
            self.changed.notify_all()
        return at

    def die(
        self, container: FakeContainer, code: int = 0, *, oom: bool = False, at: int | None = None
    ) -> None:
        with self.changed:
            at = at or self.now()
            if oom:
                self._emit(container, "oom", at - 1)
            container.state = "exited"
            container.finished = at
            container.exit_code = code
            container.oom = oom
            self._emit(container, "die", at, exitCode=str(code))

    def remove(self, container: FakeContainer) -> None:
        with self.changed:
            del self.containers[container.id]
            self._emit(container, "destroy", self.now())

    def drop_streams(self) -> None:
        with self.changed:
            self.generation += 1
            self.changed.notify_all()


class _TcpServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)  # without a slow name lookup

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass


if hasattr(socketserver, "UnixStreamServer"):

    class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

        def handle_error(self, request: Any, client_address: Any) -> None:
            pass

else:
    _UnixServer = None  # type: ignore[assignment, misc]


def _parse(value: str) -> int:
    seconds, _, rest = value.partition(".")
    return int(seconds) * SECOND + int(rest.ljust(9, "0") or 0)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_: object) -> None:
        pass

    def address_string(self) -> str:
        return "client"

    def _json(self, value: Any, status: int = 200) -> None:
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _start_stream(self, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()

    def _chunk(self, data: bytes) -> None:
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("do_"):
            return self._route
        raise AttributeError(name)

    def _route(self) -> None:
        docker: FakeDocker = self.server.docker  # type: ignore[attr-defined]
        docker.requests.append((self.command, self.path))
        url = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        path = url.path
        if self.command != "GET":
            self._json({"message": "read-only"}, 405)
            return
        if path == "/version":
            self._json({"ApiVersion": "1.51", "Version": "28.3.0"})
            return
        if not path.startswith("/v1.51/"):
            self._json({"message": "client version is too old"}, 400)
            return
        parts = path.split("/")[2:]
        if parts == ["events"]:
            self._events(docker, query)
        elif parts == ["containers", "json"]:
            with docker.changed:
                self._json(
                    [{"Id": c.id, "Names": ["/" + c.name]} for c in docker.containers.values()]
                )
        elif len(parts) == 3 and parts[0] == "containers":
            container = docker.containers.get(parts[1])
            if container is None:
                self._json({"message": f"No such container: {parts[1]}"}, 404)
            elif parts[2] == "json":
                self._inspect(container)
            elif parts[2] == "logs":
                self._logs(docker, container, query)
        else:
            self._json({"message": "page not found"}, 404)

    def _inspect(self, c: FakeContainer) -> None:
        self._json(
            {
                "Id": c.id,
                "Name": "/" + c.name,
                "Created": stamp(c.created),
                "Image": c.image_id,
                "RestartCount": c.restarts,
                "Config": {"Image": c.image, "Labels": c.labels, "Tty": c.tty},
                "State": {
                    "Status": c.state,
                    "Running": c.state == "running",
                    "OOMKilled": c.oom,
                    "ExitCode": c.exit_code,
                    "StartedAt": stamp(c.started) if c.started else NEVER,
                    "FinishedAt": stamp(c.finished) if c.finished else NEVER,
                },
            }
        )

    def _events(self, docker: FakeDocker, query: dict[str, str]) -> None:
        now = time.time_ns()
        since = _parse(query["since"]) if "since" in query else now
        until = _parse(query["until"]) if "until" in query else None
        generation = docker.generation
        self._start_stream("application/json")
        position = 0
        while True:
            with docker.changed:
                events = docker.events[position:]
                position = len(docker.events)
                if not events and until is None and generation == docker.generation:
                    docker.changed.wait(1)
                    continue
            for event in events:
                if event["timeNano"] >= since and (until is None or event["timeNano"] <= until):
                    self._chunk(json.dumps(event).encode() + b"\n")
            if until is not None or generation != docker.generation:
                break
        self.wfile.write(b"0\r\n\r\n")

    def _logs(self, docker: FakeDocker, c: FakeContainer, query: dict[str, str]) -> None:
        if c.log_error:
            self._json({"message": c.log_error}, 501)
            return
        since = _parse(query.get("since", "0"))
        follow = query.get("follow") == "1"
        generation = docker.generation
        kind = "raw" if c.tty else "multiplexed"
        self._start_stream(f"application/vnd.docker.{kind}-stream")
        position = 0
        run = c.started
        while True:
            with docker.changed:
                entries = c.log[position:]
                position = len(c.log)
                live = c.state == "running" and c.started == run
                cut = generation != docker.generation
                if not entries and follow and live and not cut:
                    docker.changed.wait(1)
                    continue
            data = b"".join(self._entry(c, *entry) for entry in entries if entry[0] >= since)
            if data and not cut:
                # An odd split point, so that frames arrive in pieces.
                middle = len(data) // 3
                for part in (data[:middle], data[middle:]):
                    if part:
                        self._chunk(part)
            if cut or not follow or not live:
                break
        self.wfile.write(b"0\r\n\r\n")

    @staticmethod
    def _entry(c: FakeContainer, ts: int, stream: str, data: bytes) -> bytes:
        payload = stamp(ts).encode() + b" " + data
        if c.tty:
            return payload.replace(b"\n", b"\r\n")
        return struct.pack(">BxxxI", 2 if stream == "stderr" else 1, len(payload)) + payload
