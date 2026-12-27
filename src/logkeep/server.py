"""HTTP server: JSON API, live tail and the web UI."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import socketserver
import threading
import time
import urllib.parse
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any

from logkeep import __version__, errors
from logkeep.collector import Hub
from logkeep.store import MAX_SEQ, Cursor, Line, Query, Store, StoreError
from logkeep.units import SECOND, iso, parse_time
from logkeep.views import Names, error_view, event_view, line_view, service_views

MAX_LIMIT = 1000
MAX_TAILS = 64
HEARTBEAT = 15.0
TAIL_BATCH = 500
PRIVATE_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".home.arpa")

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self';"
        " connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class BadRequest(Exception):
    """The request parameters are not valid."""


def host_allowed(header: str | None, allowed: frozenset[str]) -> bool:
    """Refuse public domain names, so that a web page cannot reach logkeep by DNS rebinding.

    An address, a name without dots and names reserved for private networks cannot be pointed at
    this server by someone else's DNS records.
    """
    if not header:
        return False
    match = re.fullmatch(r"\[([0-9A-Fa-f:.]+)\](?::\d+)?|([^:\[\]]+)(?::\d+)?", header.strip())
    if match is None:
        return False
    host = (match[1] or match[2]).lower().rstrip(".")
    if host in allowed or "." not in host or host.endswith(PRIVATE_SUFFIXES):
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class App:
    """What the request handlers need."""

    def __init__(
        self,
        store: Store,
        hub: Hub,
        *,
        docker: Callable[[], str],
        alerts: bool,
        allowed_hosts: frozenset[str] = frozenset(),
    ) -> None:
        self.store = store
        self.hub = hub
        self.docker = docker
        self.alerts = alerts
        self.allowed_hosts = allowed_hosts
        self.names = Names(store)
        self.stopping = threading.Event()
        self.tails = threading.BoundedSemaphore(MAX_TAILS)
        package = resources.files("logkeep") / "web"
        self.static = {
            path: ((package / name).read_bytes(), kind) for path, (name, kind) in STATIC.items()
        }


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows this option would let a second server take over the same port.
    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")

    def __init__(self, address: tuple[str, int], app: App) -> None:
        self.app = app
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, Handler)

    def server_bind(self) -> None:
        # HTTPServer looks up the host's full name here, which can block for many seconds and
        # whose result is not used.
        socketserver.TCPServer.server_bind(self)
        self.server_name = str(self.server_address[0])
        self.server_port = self.server_address[1]

    def shutdown(self) -> None:
        self.app.stopping.set()
        super().shutdown()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Clients that disconnect are not worth a traceback."""


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"
    server_version = f"logkeep/{__version__}"
    sys_version = ""
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:
        """No access log: logkeep's own output should stay readable."""

    # -------------------------------------------------------------- responses

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value: Any, status: int = 200) -> None:
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        self._send(status, body.encode("utf-8", "replace"), "application/json; charset=utf-8")

    def do_GET(self) -> None:
        if not host_allowed(self.headers.get("Host"), self.server.app.allowed_hosts):
            self._json(
                {"error": "this host name is not allowed; add it with --allow-host"}, status=421
            )
            return
        url = urllib.parse.urlsplit(self.path)
        static = self.server.app.static.get(url.path)
        if static is not None:
            self._send(200, *static)
            return
        route = ROUTES.get(url.path)
        if route is None:
            self._json({"error": "not found"}, status=404)
            return
        try:
            self._params = urllib.parse.parse_qs(url.query, max_num_fields=500)
            route(self)
        except (BadRequest, ValueError) as error:
            self._json({"error": str(error)}, status=400)
        except StoreError as error:
            self._json({"error": str(error)}, status=503)

    # -------------------------------------------------------------- parameters

    def _param(self, name: str) -> str | None:
        values = self._params.get(name)
        return values[-1] if values else None

    def _services(self) -> list[int] | None:
        """Service ids from repeated ``service`` parameters, which are ids or labels."""
        wanted = self._params.get("service")
        if not wanted:
            return None
        by_label = {service.label: service.id for service in self.server.app.store.services()}
        ids = []
        for value in wanted:
            if value in by_label:
                ids.append(by_label[value])
            elif value.isascii() and value.isdigit() and len(value) < 19:
                ids.append(int(value))
            else:
                raise BadRequest(f"unknown service {value!r}")
        return ids

    def _limit(self, default: int) -> int:
        value = self._param("limit")
        if value is None:
            return default
        if not (value.isascii() and value.isdigit()) or not 1 <= int(value[:9]) <= MAX_LIMIT:
            raise BadRequest(f"limit must be between 1 and {MAX_LIMIT}")
        return int(value)

    def _time(self, name: str, default: int) -> int:
        value = self._param(name)
        return default if value is None else parse_time(value)

    def _level(self) -> str:
        level = self._param("level") or ""
        if level not in ("", "error", "warn"):
            raise BadRequest("level must be error or warn")
        return level

    def _query(self) -> Query | None:
        text = (self._param("q") or "").strip()
        return Query(text) if text else None

    # -------------------------------------------------------------- routes

    def _health(self) -> None:
        self._json({"status": "ok"})

    def _status(self) -> None:
        app = self.server.app
        self._json(
            {
                "version": __version__,
                "docker": app.docker(),
                "size": app.store.size(),
                "max_size": app.store.max_size,
                "retention_seconds": app.store.retention // SECOND,
                "alerts": app.alerts,
            }
        )

    def _service_list(self) -> None:
        store = self.server.app.store
        self._json({"services": service_views(store.services(), store.containers())})

    def _logs(self) -> None:
        app = self.server.app
        before, after = self._param("before"), self._param("after")
        page = app.store.lines(
            service_ids=self._services(),
            query=self._query(),
            level=self._level(),
            since=self._time("since", 0),
            until=self._time("until", MAX_SEQ),
            before=Cursor.parse(before) if before else None,
            after=Cursor.parse(after) if after else None,
            limit=self._limit(200),
        )
        self._json(
            {
                "lines": [line_view(line, app.names) for line in page.lines],
                "next": str(page.next) if page.next else None,
            }
        )

    def _events(self) -> None:
        app = self.server.app
        events = app.store.events(
            service_ids=self._services(),
            since=self._time("since", 0),
            until=self._time("until", MAX_SEQ),
            limit=self._limit(500),
        )
        self._json({"events": [event_view(event, app.names) for event in events]})

    def _errors(self) -> None:
        app = self.server.app
        groups = app.store.error_groups(service_ids=self._services(), limit=self._limit(100))
        self._json({"errors": [error_view(group, app.names) for group in groups]})

    def _volume(self) -> None:
        until = self._time("until", time.time_ns())
        since = self._time("since", until - 86_400 * SECOND)
        step = self._param("step") or "300"
        if not (step.isascii() and step.isdigit()) or not 300 <= int(step[:9]) <= 604_800:
            raise BadRequest("step must be between 300 and 604800 seconds")
        bars = self.server.app.store.volume(
            service_ids=self._services(), since=since, until=until, step=int(step) * SECOND
        )
        self._json(
            {
                "bars": [
                    {"time": iso(bar.start), "lines": bar.lines, "errors": bar.errors}
                    for bar in bars
                ]
            }
        )

    # -------------------------------------------------------------- live tail

    def _tail(self) -> None:
        app = self.server.app
        services = self._services()
        wanted = None if services is None else set(services)
        query, level = self._query(), self._level()
        resume = self.headers.get("Last-Event-ID", "")
        if not app.tails.acquire(blocking=False):
            self._json({"error": "too many live tails"}, status=503)
            return
        subscription = app.hub.subscribe()
        try:
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            for name, value in HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()

            def matches(line: Line) -> bool:
                return (
                    (wanted is None or line.service_id in wanted)
                    and (query is None or query(line.text))
                    and (not level or errors.level(line.text) == level)
                )

            sent = 0
            if resume.isascii() and resume.isdigit() and len(resume) < 19:
                missed = app.store.lines_after_seq(int(resume), Hub.CAPACITY)
                sent = missed[-1].seq if missed else int(resume)
                self._send_lines([line for line in missed if matches(line)], sent)
            # Backfilled history belongs in the log view, not in a live tail.
            oldest = time.time_ns() - 60 * SECOND
            while not app.stopping.is_set():
                items, dropped = subscription.get(HEARTBEAT)
                if dropped:
                    self._message("dropped", {"count": dropped})
                lines = [item for item in items if isinstance(item, Line) and item.seq > sent]
                if lines:
                    sent = lines[-1].seq
                    self._send_lines(
                        [line for line in lines if line.ts >= oldest and matches(line)], sent
                    )
                for item in items:
                    if not isinstance(item, Line) and (wanted is None or item.service_id in wanted):
                        self._message("marker", event_view(item, app.names))
                if not items:
                    self.wfile.write(b": waiting\n\n")
                    self.wfile.flush()
        except (OSError, StoreError):
            pass  # the client went away, or the store was closed during shutdown
        finally:
            subscription.close()
            app.tails.release()

    def _send_lines(self, lines: list[Line], last_seq: int) -> None:
        names = self.server.app.names
        for start in range(0, len(lines), TAIL_BATCH):
            part = lines[start : start + TAIL_BATCH]
            done = start + TAIL_BATCH >= len(lines)
            self._message(
                "lines",
                [line_view(line, names) for line in part],
                last_seq if done else part[-1].seq,
            )

    def _message(self, event: str, value: Any, message_id: int | None = None) -> None:
        head = f"event: {event}\n" + (f"id: {message_id}\n" if message_id is not None else "")
        data = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        self.wfile.write(f"{head}data: {data}\n\n".encode("utf-8", "replace"))
        self.wfile.flush()


ROUTES: dict[str, Callable[[Handler], None]] = {
    "/api/health": Handler._health,
    "/api/status": Handler._status,
    "/api/services": Handler._service_list,
    "/api/logs": Handler._logs,
    "/api/events": Handler._events,
    "/api/errors": Handler._errors,
    "/api/volume": Handler._volume,
    "/api/tail": Handler._tail,
}
