"""Read-only client for the Docker Engine API, and decoding of its log streams."""

from __future__ import annotations

import calendar
import contextlib
import email.utils
import http.client
import json
import re
import socket
import struct
import time
import urllib.parse
from collections.abc import Iterator
from typing import Any, NamedTuple

MAX_LINE = 64 * 1024
CONNECT_TIMEOUT = 10.0
RAW_STREAM = "application/vnd.docker.raw-stream"
MULTIPLEXED_STREAM = "application/vnd.docker.multiplexed-stream"

# CSI, OSC and two-character terminal escape sequences.
_ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_TIMESTAMP = re.compile(
    rb"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)(?: |$)"
)


class DockerError(Exception):
    """The Docker API could not be reached or refused a request."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class LogLine(NamedTuple):
    ts: int  # nanoseconds since the epoch
    stream: str  # "stdout" or "stderr"
    text: str


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("docker", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        family = getattr(socket, "AF_UNIX", None)
        if family is None:
            raise OSError("this platform has no Unix sockets; use --docker tcp://HOST:PORT")
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


class Stream:
    """An open streaming response. ``close`` may be called from another thread."""

    def __init__(
        self,
        connection: http.client.HTTPConnection,
        response: http.client.HTTPResponse,
        sock: socket.socket | None,
    ) -> None:
        self._connection = connection
        self._response = response
        # Passed separately: http.client forgets the socket when the response ends the connection.
        self._socket = sock
        self.content_type = response.headers.get_content_type()
        self.date = response.headers.get("Date")

    def set_timeout(self, seconds: float | None) -> None:
        if self._socket is not None:
            self._socket.settimeout(seconds)

    def chunks(self) -> Iterator[bytes]:
        """Yield data as it arrives, until the stream ends."""
        while True:
            try:
                data = self._response.read1(65536)
            except (OSError, ValueError, AttributeError, http.client.HTTPException) as error:
                # ValueError and AttributeError: closed by another thread during the read.
                raise DockerError(f"log stream interrupted: {error}") from error
            if not data:
                return
            yield data

    def close(self) -> None:
        if self._socket is not None:
            with contextlib.suppress(OSError):
                self._socket.shutdown(socket.SHUT_RDWR)
            self._socket.close()

    def __enter__(self) -> Stream:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
        self._response.close()
        self._connection.close()


class DockerClient:
    """Sends GET requests only."""

    def __init__(self, url: str) -> None:
        self.url = url
        self._prefix = ""
        parts = urllib.parse.urlsplit(url)
        self._unix_path: str | None = None
        self._host, self._port = "", 0
        if parts.scheme == "unix":
            self._unix_path = parts.netloc + parts.path
            if not self._unix_path:
                raise ValueError(f"no socket path in {url!r}")
        elif parts.scheme in ("tcp", "http"):
            try:
                port = parts.port
            except ValueError as error:
                raise ValueError(f"invalid port in {url!r}") from error
            if not parts.hostname:
                raise ValueError(f"no host in {url!r}")
            self._host, self._port = parts.hostname, port or 2375
        else:
            raise ValueError(
                f"unsupported Docker address {url!r}; use unix:///path or tcp://host:port"
            )

    def _request(self, path: str, query: dict[str, str] | None) -> Stream:
        connection: http.client.HTTPConnection
        if self._unix_path is not None:
            connection = _UnixConnection(self._unix_path, CONNECT_TIMEOUT)
        else:
            connection = http.client.HTTPConnection(self._host, self._port, timeout=CONNECT_TIMEOUT)
        target = self._prefix + path
        if query:
            target += "?" + urllib.parse.urlencode(query)
        try:
            connection.connect()
            if self._unix_path is None and connection.sock is not None:
                connection.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            sock = connection.sock
            connection.request("GET", target)
            response = connection.getresponse()
            if response.status >= 400:
                raise DockerError(_error_message(response), response.status)
        except (OSError, http.client.HTTPException) as error:
            connection.close()
            raise DockerError(f"cannot reach Docker at {self.url}: {error}") from error
        except DockerError:
            connection.close()
            raise
        return Stream(connection, response, sock)

    def _json(self, path: str, query: dict[str, str] | None = None) -> Any:
        with self._request(path, query) as stream:
            body = b"".join(stream.chunks())
        try:
            return json.loads(body)
        except ValueError as error:
            raise DockerError(f"invalid response from {path}") from error

    def connect(self) -> int:
        """Negotiate the API version. Returns the daemon's clock in whole seconds."""
        self._prefix = ""
        with self._request("/version", None) as stream:
            date = stream.date
            body = b"".join(stream.chunks())
        try:
            version = str(json.loads(body)["ApiVersion"])
        except (ValueError, KeyError, TypeError) as error:
            raise DockerError(f"{self.url} does not answer like a Docker API") from error
        self._prefix = f"/v{version}"
        try:
            return int(email.utils.parsedate_to_datetime(date or "").timestamp())
        except (TypeError, ValueError):
            return int(time.time())

    def containers(self) -> list[dict[str, Any]]:
        result = self._json("/containers/json", {"all": "1"})
        if not isinstance(result, list):
            raise DockerError("invalid container list")
        return result

    def inspect(self, container_id: str) -> dict[str, Any]:
        result = self._json(f"/containers/{urllib.parse.quote(container_id)}/json")
        if not isinstance(result, dict):
            raise DockerError("invalid container description")
        return result

    def logs(self, container_id: str, *, since: int, follow: bool) -> Stream:
        """Open the log stream from ``since`` (nanoseconds)."""
        stream = self._request(
            f"/containers/{urllib.parse.quote(container_id)}/logs",
            {
                "stdout": "1",
                "stderr": "1",
                "timestamps": "1",
                "follow": "1" if follow else "0",
                "since": format_since(since),
            },
        )
        stream.set_timeout(None)
        return stream

    def events(self, *, since: int | None, until: int | None = None) -> Stream:
        """Open the container event stream. ``since`` is in nanoseconds, ``until`` in seconds."""
        query = {"filters": json.dumps({"type": ["container"]})}
        if since is not None:
            query["since"] = format_since(since)
        if until is not None:
            query["until"] = str(until)
        stream = self._request("/events", query)
        stream.set_timeout(None)
        return stream


def _error_message(response: http.client.HTTPResponse) -> str:
    try:
        body = response.read(65536)
        message = json.loads(body).get("message")
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        message = None
    return str(message) if message else f"HTTP {response.status} {response.reason}"


def format_since(ns: int) -> str:
    ns = max(ns, 0)
    return f"{ns // 10**9}.{ns % 10**9:09d}"


def json_objects(chunks: Iterator[bytes]) -> Iterator[dict[str, Any]]:
    """Decode the newline-separated JSON objects of the event stream."""
    buffer = b""
    for chunk in chunks:
        buffer += chunk
        *lines, buffer = buffer.split(b"\n")
        for line in lines:
            if line.strip():
                yield _event(line)
    if buffer.strip():
        yield _event(buffer)


def _event(line: bytes) -> dict[str, Any]:
    try:
        value = json.loads(line)
    except ValueError as error:
        raise DockerError("invalid event from Docker") from error
    if not isinstance(value, dict):
        raise DockerError("invalid event from Docker")
    return value


def parse_timestamp(data: bytes) -> tuple[int, int] | None:
    """Parse a leading RFC 3339 timestamp. Returns (nanoseconds, bytes consumed)."""
    match = _TIMESTAMP.match(data)
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(match[i]) for i in range(1, 7))
    if not (1970 <= year <= 2200 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    seconds = calendar.timegm((year, month, day, hour, minute, second))
    zone = match[8]
    if zone != b"Z":
        offset = int(zone[1:3]) * 3600 + int(zone[4:6]) * 60
        seconds += -offset if zone[:1] == b"+" else offset
    return seconds * 10**9 + int((match[7] or b"").ljust(9, b"0")), match.end()


def clean(data: bytes, cut: int = 0) -> str:
    """Bytes of one log line as display text."""
    text = data.decode("utf-8", "replace")
    if "\x1b" in text:
        text = _ESCAPES.sub("", text)
    text = _CONTROL.sub("", text)
    return f"{text} [{cut} bytes cut]" if cut else text


class _Pending:
    """One message being assembled from frames."""

    __slots__ = ("cut", "parts", "size", "ts")

    def __init__(self, ts: int) -> None:
        self.ts = ts
        self.parts: list[bytes] = []
        self.size = 0
        self.cut = 0

    def add(self, data: bytes) -> None:
        keep = data[: max(MAX_LINE - self.size, 0)]
        self.cut += len(data) - len(keep)
        if keep:
            self.parts.append(keep)
            self.size += len(keep)

    def line(self, stream: str) -> LogLine:
        return LogLine(self.ts, stream, clean(b"".join(self.parts), self.cut))


class LogDecoder:
    """Turns the bytes of a ``logs?timestamps=1`` response into lines.

    Without a TTY the response is a sequence of frames: an 8-byte header (stream number, payload
    length) and one message. Docker splits messages at 16 KB; every part has its own timestamp and
    only the last one ends with a newline. With a TTY the response is plain text.
    """

    def __init__(self, *, multiplexed: bool) -> None:
        self._multiplexed = multiplexed
        self._buffer = bytearray()
        self._pending: dict[str, _Pending] = {}

    def feed(self, data: bytes) -> list[LogLine]:
        self._buffer += data
        return self._frames() if self._multiplexed else self._raw()

    def _frames(self) -> list[LogLine]:
        lines: list[LogLine] = []
        offset = 0
        while len(self._buffer) - offset >= 8:
            kind, length = struct.unpack_from(">B3xI", self._buffer, offset)
            if kind > 3:
                raise DockerError("log stream is not in the expected format")
            if len(self._buffer) - offset - 8 < length:
                break
            payload = bytes(self._buffer[offset + 8 : offset + 8 + length])
            offset += 8 + length
            lines += self._message("stderr" if kind == 2 else "stdout", payload)
        del self._buffer[:offset]
        return lines

    def _message(self, stream: str, payload: bytes) -> list[LogLine]:
        lines: list[LogLine] = []
        # Drivers send one message per frame, but nothing in the protocol guarantees it.
        for piece in payload.splitlines(keepends=True) if b"\n" in payload[:-1] else [payload]:
            stamp = parse_timestamp(piece)
            pending = self._pending.get(stream)
            if pending is None:
                pending = _Pending(stamp[0] if stamp else time.time_ns())
                self._pending[stream] = pending
            pending.add((piece[stamp[1] :] if stamp else piece).rstrip(b"\r\n"))
            if piece.endswith(b"\n"):
                lines.append(self._pending.pop(stream).line(stream))
        return lines

    def _raw(self) -> list[LogLine]:
        *complete, rest = bytes(self._buffer).split(b"\n")
        self._buffer = bytearray(rest)
        lines = []
        for data in complete:
            stamp = parse_timestamp(data)
            pending = _Pending(stamp[0] if stamp else time.time_ns())
            pending.add((data[stamp[1] :] if stamp else data).rstrip(b"\r"))
            lines.append(pending.line("stdout"))
        return lines

    def finish(self) -> list[LogLine]:
        """Lines without a final newline, once the stream has ended."""
        lines = [pending.line(stream) for stream, pending in self._pending.items()]
        self._pending.clear()
        if not self._multiplexed and self._buffer:
            self._buffer += b"\n"
            lines += self._raw()
        return lines
