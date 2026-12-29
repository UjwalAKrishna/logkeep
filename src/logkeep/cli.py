"""Command line interface."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from logkeep import __version__, errors
from logkeep.alerts import Alert, Notifier, Target, check_url, deliver
from logkeep.collector import Collector, Hub
from logkeep.docker import DockerClient
from logkeep.server import App, Server
from logkeep.store import MAX_SEQ, Cursor, Event, Line, Query, Service, Store, StoreError
from logkeep.units import SECOND, format_size, iso, parse_duration, parse_size, parse_time
from logkeep.views import Names, error_view, event_view, line_view, service_views

FOLLOW_INTERVAL = 0.5
FOLLOW_OVERLAP = 2 * SECOND  # lines of different containers can arrive slightly out of order
COLORS = {"error": "31", "warn": "33", "marker": "36", "dim": "2"}


class CliError(Exception):
    """A problem to report to the user, with exit code 2."""


def _parser(env: Mapping[str, str]) -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--data",
        metavar="DIR",
        type=Path,
        default=Path(env.get("LOGKEEP_DATA") or Path.home() / ".logkeep"),
        help="data directory (LOGKEEP_DATA, default ~/.logkeep)",
    )
    alerts = argparse.ArgumentParser(add_help=False)
    alerts.add_argument(
        "--webhook",
        metavar="URL",
        default=env.get("LOGKEEP_WEBHOOK_URL") or None,
        help="POST a JSON message when a new error appears (LOGKEEP_WEBHOOK_URL)",
    )
    alerts.add_argument(
        "--ntfy",
        metavar="URL",
        default=env.get("LOGKEEP_NTFY_URL") or None,
        help="ntfy topic address, for example https://ntfy.sh/my-topic (LOGKEEP_NTFY_URL)",
    )
    output = argparse.ArgumentParser(add_help=False)
    output.add_argument("--json", action="store_true", help="print one JSON object per line")
    count = argparse.ArgumentParser(add_help=False)
    count.add_argument("-n", "--limit", type=_positive, default=100, help="default 100")
    window = argparse.ArgumentParser(add_help=False)
    window.add_argument("--since", metavar="T", type=_time, default=0, help="6h, 7d or ISO time")
    window.add_argument("--until", metavar="T", type=_time, default=MAX_SEQ, help="like --since")
    scope = argparse.ArgumentParser(add_help=False)
    scope.add_argument("--service", metavar="S", help="project/service, or a unique service name")

    parser = argparse.ArgumentParser(
        prog="logkeep",
        description="Docker logs that survive redeploys. Without a command, logkeep runs 'serve'.",
    )
    parser.add_argument("--version", action="version", version=f"logkeep {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    serve = commands.add_parser(
        "serve", parents=[common, alerts], help="collect logs and serve the web UI"
    )
    serve.add_argument("--host", default=env.get("LOGKEEP_HOST") or "127.0.0.1")
    serve.add_argument("--port", type=_port, default=env.get("LOGKEEP_PORT") or "8377")
    serve.add_argument(
        "--docker",
        metavar="ADDRESS",
        default=env.get("DOCKER_HOST") or "unix:///var/run/docker.sock",
        help="unix:///path or tcp://host:port (DOCKER_HOST)",
    )
    serve.add_argument(
        "--max-size",
        metavar="SIZE",
        type=_size,
        default=env.get("LOGKEEP_MAX_SIZE") or "2GB",
        help="hard cap for the database (LOGKEEP_MAX_SIZE, default 2GB)",
    )
    serve.add_argument(
        "--retention",
        metavar="AGE",
        type=_duration,
        default=env.get("LOGKEEP_RETENTION") or "30d",
        help="delete lines older than this (LOGKEEP_RETENTION, default 30d)",
    )
    serve.add_argument(
        "--allow-host",
        metavar="NAME",
        action="append",
        default=[name for name in (env.get("LOGKEEP_ALLOWED_HOSTS") or "").split(",") if name],
        help="public host name the UI is reached by; repeatable (LOGKEEP_ALLOWED_HOSTS)",
    )

    commands.add_parser("services", parents=[common, output], help="list stored services")
    logs = commands.add_parser(
        "logs", parents=[common, count, window, output], help="print the log of a service"
    )
    logs.add_argument("service", metavar="SERVICE")
    logs.add_argument("-f", "--follow", action="store_true", help="keep printing new lines")
    search = commands.add_parser(
        "search", parents=[common, scope, count, window, output], help="search all logs"
    )
    search.add_argument("query", metavar="QUERY", help='words, "exact text", -excluded')
    commands.add_parser(
        "events", parents=[common, scope, count, output], help="deploys, restarts, OOM kills, exits"
    )
    commands.add_parser(
        "errors", parents=[common, scope, count, output], help="distinct errors, newest first"
    )
    commands.add_parser("test-alert", parents=[alerts], help="send a test alert")
    return parser


def _wrap(convert: Any) -> Any:
    def parse(text: str) -> Any:
        try:
            return convert(text)
        except ValueError as error:
            raise argparse.ArgumentTypeError(str(error)) from error

    return parse


_time = _wrap(parse_time)
_size = _wrap(parse_size)
_duration = _wrap(parse_duration)


def _positive(text: str) -> int:
    if not (text.isascii() and text.isdigit()) or int(text) < 1:
        raise argparse.ArgumentTypeError(f"not a positive number: {text!r}")
    return int(text)


def _port(text: str) -> int:
    if not (text.isascii() and text.isdigit()) or int(text) > 65535:
        raise argparse.ArgumentTypeError(f"not a port: {text!r}")
    return int(text)


# ---------------------------------------------------------------------------- output


class Printer:
    def __init__(self, env: Mapping[str, str], as_json: bool) -> None:
        self.as_json = as_json
        self._color = not env.get("NO_COLOR") and (
            bool(env.get("FORCE_COLOR")) or sys.stdout.isatty()
        )

    def paint(self, style: str, text: str) -> str:
        code = COLORS.get(style)
        return f"\x1b[{code}m{text}\x1b[0m" if self._color and code and text else text

    def json(self, value: Mapping[str, Any]) -> None:
        print(json.dumps(value, ensure_ascii=False))

    def line(self, line: Line, names: Names, *, with_service: bool) -> None:
        if self.as_json:
            self.json({"type": "line", **line_view(line, names)})
            return
        stamp = self.paint("dim", _short(line.ts))
        service = f"{names.service(line.service_id)}  " if with_service else ""
        print(f"{stamp}  {service}{self.paint(errors.level(line.text), line.text)}")

    def event(self, event: Event, names: Names, *, with_service: bool) -> None:
        if self.as_json:
            self.json({"type": "event", **event_view(event, names)})
            return
        service = f"{names.service(event.service_id)}  " if with_service else ""
        text = f"--- {describe(event)} ---"
        style = "error" if event.kind == "oom" or event.exit_code else "marker"
        print(f"{self.paint('dim', _short(event.ts))}  {service}{self.paint(style, text)}")


def describe(event: Event) -> str:
    if event.kind == "deploy":
        if event.previous_image and event.previous_image != event.image:
            return f"deploy {event.container}: {event.previous_image} -> {event.image}"
        return f"deploy {event.container}: {event.image}, same image"
    if event.kind == "exit":
        code = "unknown" if event.exit_code is None else event.exit_code
        return f"exit {event.container}: code {code}"
    if event.kind == "oom":
        return f"out of memory {event.container}"
    return f"{event.kind} {event.container}: {event.image}"


def _short(ts: int) -> str:
    return iso(ts)[:23].replace("T", " ")


def _merge(lines: Iterable[Line], events: Iterable[Event]) -> list[Line | Event]:
    return sorted([*events, *lines], key=lambda item: item.ts)


# ---------------------------------------------------------------------------- commands


def _find_service(store: Store, name: str) -> Service:
    services = store.services()
    found = [s for s in services if s.label == name] or [s for s in services if s.name == name]
    if len(found) == 1:
        return found[0]
    if found:
        raise CliError(f"{name!r} is ambiguous: {', '.join(s.label for s in found)}")
    known = ", ".join(s.label for s in services[:20]) or "none yet"
    raise CliError(f"unknown service {name!r}; stored services: {known}")


def _serve(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    def report(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    target = _target(args, env)
    client = DockerClient(args.docker)
    store = Store(args.data, max_size=args.max_size, retention=args.retention)
    try:
        hub = Hub()
        notifier = Notifier(target, report)
        collector = Collector(client, store, notifier, hub, report)
        app = App(
            store,
            hub,
            docker=lambda: collector.status,
            alerts=bool(target),
            allowed_hosts=frozenset(name.strip().lower() for name in args.allow_host),
        )
        try:
            server = Server((args.host, args.port), app)
        except OSError as error:
            raise CliError(f"cannot listen on {args.host}:{args.port}: {error}") from error
        stop = threading.Event()
        for name in ("SIGINT", "SIGTERM"):
            signal.signal(getattr(signal, name), lambda *_: stop.set())
        threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
        host = f"[{args.host}]" if ":" in args.host else args.host
        report(f"logkeep {__version__} on http://{host}:{server.server_address[1]}")
        report(
            f"storing in {store.path}, at most {format_size(args.max_size)},"
            f" {args.retention / 86_400e9:g} days"
        )
        collector.start()
        while not stop.wait(0.5):  # a wait without timeout cannot be interrupted on Windows
            pass
        report("stopping")
        collector.stop()
        server.shutdown()
        server.server_close()
        notifier.close()
    finally:
        store.close()
    return 0


def _services_command(args: argparse.Namespace, store: Store, out: Printer) -> int:
    views = service_views(store.services(), store.containers())
    if out.as_json:
        for view in views:
            out.json(view)
        return 0 if views else 1
    rows = [("SERVICE", "STATE", "CONTAINERS", "LAST LINE (UTC)")]
    for view in views:
        last = str(view["last_time"] or "-")[:19].replace("T", " ")
        rows.append((view["service"], view["state"], str(len(view["containers"])), last))
    _table(rows)
    return 0 if views else 1


def _table(rows: Sequence[Sequence[str]]) -> None:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        cells = (cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        print("  ".join(cells).rstrip())


def _collect(
    store: Store, limit: int, since: int, until: int, **filters: Any
) -> tuple[list[Line], bool]:
    """The latest ``limit`` lines, oldest first, and whether older ones were left out."""
    lines: list[Line] = []
    before: Cursor | None = None
    while len(lines) < limit:
        page = store.lines(
            since=since,
            until=until,
            before=before,
            limit=min(limit - len(lines), 1000),
            **filters,
        )
        lines = page.lines + lines
        if page.next is None:
            return lines, False
        before = page.next
    return lines, True


def _logs_command(args: argparse.Namespace, store: Store, out: Printer) -> int:
    service = _find_service(store, args.service)
    scope = [service.id]
    names = Names(store)
    lines, cut = _collect(store, args.limit, args.since, args.until, service_ids=scope)
    # Markers from before the first printed line would suggest that nothing was logged after them.
    since = lines[0].ts if cut else args.since
    events = store.events(service_ids=scope, since=since, until=args.until)
    for item in _merge(lines, events):
        _print(out, item, names)
    if not args.follow:
        return 0 if lines or events else 1
    shown = {line.seq for line in lines}
    start = lines[-1].ts if lines else time.time_ns()
    last_event = max((event.id for event in events), default=0)
    for item in _follow(store, scope, start, shown, last_event):
        _print(out, item, names)
        sys.stdout.flush()
    return 0


def _print(out: Printer, item: Line | Event, names: Names) -> None:
    if isinstance(item, Line):
        out.line(item, names, with_service=False)
    else:
        out.event(item, names, with_service=False)


def _follow(
    store: Store, scope: list[int], start: int, shown: set[int], last_event: int
) -> Iterator[Line | Event]:
    """New lines and markers, forever. ``start`` is the time of the last line printed."""
    floor = start
    while True:
        after: Cursor | None = Cursor(max(floor - FOLLOW_OVERLAP, 0), 0)
        recent: dict[int, int] = {}  # sequence number: time
        lines = []
        while after is not None:
            page = store.lines(service_ids=scope, after=after, limit=1000)
            recent.update((line.seq, line.ts) for line in page.lines)
            lines += [line for line in page.lines if line.seq not in shown and line.ts >= start]
            after = page.next
        since = max(floor - FOLLOW_OVERLAP, 0)
        events = [e for e in store.events(service_ids=scope, since=since) if e.id > last_event]
        yield from _merge(lines, events)
        floor = max([floor, *recent.values()])
        shown = set(recent)
        last_event = max([last_event, *(event.id for event in events)])
        time.sleep(FOLLOW_INTERVAL)


def _search_command(args: argparse.Namespace, store: Store, out: Printer) -> int:
    scope = [_find_service(store, args.service).id] if args.service else None
    if not args.query.strip():
        raise CliError("the search text is empty")
    names = Names(store)
    lines, cut = _collect(
        store, args.limit, args.since, args.until, service_ids=scope, query=Query(args.query)
    )
    for line in lines:
        out.line(line, names, with_service=scope is None)
    if cut and not out.as_json:
        print(f"showing the latest {len(lines)} matches; raise --limit for more", file=sys.stderr)
    return 0 if lines else 1


def _events_command(args: argparse.Namespace, store: Store, out: Printer) -> int:
    scope = [_find_service(store, args.service).id] if args.service else None
    names = Names(store)
    events = store.events(service_ids=scope, limit=args.limit)
    for event in events:
        out.event(event, names, with_service=scope is None)
    return 0 if events else 1


def _errors_command(args: argparse.Namespace, store: Store, out: Printer) -> int:
    scope = [_find_service(store, args.service).id] if args.service else None
    names = Names(store)
    groups = store.error_groups(service_ids=scope, limit=args.limit)
    if out.as_json:
        for group in groups:
            out.json(error_view(group, names))
    elif groups:
        rows = [("FIRST SEEN (UTC)", "LAST SEEN (UTC)", "COUNT", "SERVICE", "ERROR")]
        for group in groups:
            sample = re.sub(r"\s+", " ", group.sample)
            rows.append(
                (
                    _short(group.first_ts)[:19],
                    _short(group.last_ts)[:19],
                    str(group.lines),
                    names.service(group.service_id),
                    sample if len(sample) <= 100 else sample[:97] + "...",
                )
            )
        _table(rows)
    return 0 if groups else 1


def _target(args: argparse.Namespace, env: Mapping[str, str]) -> Target:
    return Target(
        webhook=check_url(args.webhook) if args.webhook else None,
        ntfy=check_url(args.ntfy) if args.ntfy else None,
        ntfy_token=env.get("LOGKEEP_NTFY_TOKEN") or None,
    )


def _test_alert(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    target = _target(args, env)
    if not target:
        raise CliError("no address configured; pass --webhook or --ntfy")
    alert = Alert("test", "logkeep", "This is a test message from logkeep.", ts=time.time_ns())
    failures = deliver(target, alert)
    if failures:
        raise CliError("not delivered to " + "; ".join(failures))
    print("test alert delivered")
    return 0


def _run(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    if args.command == "serve":
        return _serve(args, env)
    if args.command == "test-alert":
        return _test_alert(args, env)
    out = Printer(env, args.json)
    store = Store(args.data, retention=MAX_SEQ, read_only=True)
    command = {
        "services": _services_command,
        "logs": _logs_command,
        "search": _search_command,
        "events": _events_command,
        "errors": _errors_command,
    }[args.command]
    return command(args, store, out)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or (
        arguments[0].startswith("-") and arguments[0] not in ("-h", "--help", "--version")
    ):
        arguments.insert(0, "serve")
    for stream in (sys.stdout, sys.stderr):
        # Log lines can hold characters the console cannot show.
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    try:
        args = _parser(os.environ).parse_args(arguments)
        code = _run(args, os.environ)
        sys.stdout.flush()
        return code
    except (CliError, StoreError, ValueError) as error:
        print(f"logkeep: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        # The reader, for example `head`, has seen enough.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
