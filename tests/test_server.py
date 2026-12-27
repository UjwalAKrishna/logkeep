from __future__ import annotations

import http.client
import json
import re
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from conftest import Instance, wait_for
from fake_docker import FakeDocker

from logkeep import server as server_module
from logkeep.server import host_allowed

Launch = Callable[..., Instance]


@pytest.fixture
def app(docker: FakeDocker, launch: Launch) -> Instance:
    web = docker.run("shop-web-1", project="shop", service="web")
    db = docker.run("shop-db-1", project="shop", service="db", image="postgres:17")
    for i in range(25):
        docker.log(web, f"GET /items/{i} 200")
        docker.log(db, f"ERROR deadlock {i}" if i % 5 == 0 else f"LOG checkpoint {i}")
    instance = launch()
    wait_for(lambda: len(instance.texts()) == 50 and instance.collector.status == "connected")
    return instance


def test_status_and_services(app: Instance) -> None:
    status, body = app.get("/api/status")
    assert status == 200
    assert body["docker"] == "connected"
    assert 0 < body["size"] < body["max_size"]
    services = app.get("/api/services")[1]["services"]
    assert [(s["service"], s["state"]) for s in services] == [
        ("shop/db", "running"),
        ("shop/web", "running"),
    ]
    assert services[0]["containers"][0]["image"] == "postgres:17"


def test_paging_and_filters(app: Instance) -> None:
    texts: list[str] = []
    cursor = ""
    while True:
        status, page = app.get(f"/api/logs?service=shop/web&limit=10{cursor}")
        assert status == 200
        texts = [line["text"] for line in page["lines"]] + texts
        if page["next"] is None:
            break
        cursor = f"&before={page['next']}"
    assert texts == [f"GET /items/{i} 200" for i in range(25)]
    _, page = app.get("/api/logs?q=deadlock&level=error")
    assert [line["text"] for line in page["lines"]] == [
        f"ERROR deadlock {i}" for i in range(0, 25, 5)
    ]
    assert {line["level"] for line in page["lines"]} == {"error"}
    _, both = app.get("/api/logs?service=shop/web&service=shop/db&limit=1000")
    assert len(both["lines"]) == 50
    first = both["lines"][0]
    _, after = app.get(f"/api/logs?after={first['cursor']}&limit=1000")
    assert after["lines"] == both["lines"][1:]


def test_events_errors_and_volume(app: Instance) -> None:
    events = app.get("/api/events?service=shop/db")[1]["events"]
    assert [(e["kind"], e["image"]) for e in events] == [("start", "postgres:17")]
    (group,) = app.get("/api/errors")[1]["errors"]
    assert (group["service"], group["count"], group["sample"]) == ("shop/db", 5, "ERROR deadlock 0")
    bars = app.get("/api/volume")[1]["bars"]
    assert (sum(b["lines"] for b in bars), sum(b["errors"] for b in bars)) == (50, 5)


@pytest.mark.parametrize(
    "path",
    [
        "/api/logs?limit=0",
        "/api/logs?limit=1001",
        "/api/logs?limit=x",
        "/api/logs?before=nope",
        "/api/logs?since=yesterday",
        "/api/logs?level=loud",
        "/api/logs?service=unknown/one",
        "/api/volume?step=1",
        "/api/tail?service=unknown/one",
    ],
)
def test_bad_parameters(app: Instance, path: str) -> None:
    status, body = app.get(path)
    assert status == 400
    assert body["error"]


def test_not_found_and_other_methods(app: Instance) -> None:
    assert app.get("/api/nothing")[0] == 404
    assert app.get("/../../etc/passwd")[0] == 404
    connection = http.client.HTTPConnection("127.0.0.1", app.port)
    connection.request("POST", "/api/logs", b"{}")
    assert connection.getresponse().status == 501
    connection.close()


def test_ui_files(app: Instance) -> None:
    for path, kind in {
        "/": "text/html",
        "/app.js": "text/javascript",
        "/styles.css": "text/css",
        "/icon.svg": "image/svg+xml",
    }.items():
        connection = http.client.HTTPConnection("127.0.0.1", app.port)
        connection.request("GET", path)
        response = connection.getresponse()
        assert response.status == 200
        assert response.headers.get_content_type() == kind
        assert "script-src 'self'" in response.headers["Content-Security-Policy"]
        assert response.read()
        connection.close()


def test_ui_loads_nothing_from_elsewhere() -> None:
    web = Path(server_module.__file__).parent / "web"
    for file in web.iterdir():
        found = re.findall(r"https?://[^\s\"'<>)]+", file.read_text(encoding="utf-8"))
        assert set(found) <= {"http://www.w3.org/2000/svg"}, file.name


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("localhost:8377", True),
        ("127.0.0.1:8377", True),
        ("192.168.1.5", True),
        ("[::1]:8377", True),
        ("nas", True),
        ("logkeep.lan:80", True),
        ("logs.example.com", True),
        ("LOGS.example.com:443", True),
        ("evil.example", False),
        ("evil.example:8377", False),
        ("127.0.0.1.evil.example", False),
        ("localhost.evil.example", False),
        ("", False),
        ("a b", True),
        ("[evil.example]", False),
    ],
)
def test_host_check(host: str, expected: bool) -> None:
    assert host_allowed(host, frozenset({"logs.example.com"})) is expected


def test_foreign_host_is_refused(app: Instance) -> None:
    status, body = app.get("/api/logs", {"Host": "rebind.example:80"})
    assert status == 421
    assert "--allow-host" in body["error"]


# ---------------------------------------------------------------------------- live tail


class Tail:
    def __init__(self, response: http.client.HTTPResponse) -> None:
        self._response = response

    def next(self) -> tuple[str, str, Any]:
        """(event, id, data) of the next message."""
        fields: dict[str, str] = {}
        while True:
            line = self._response.readline().decode().rstrip("\n")
            if line:
                name, _, value = line.partition(": ")
                fields[name] = value
            elif "data" in fields:
                return fields.get("event", ""), fields.get("id", ""), json.loads(fields["data"])
            else:
                fields = {}


@contextmanager
def tail(app: Instance, headers: dict[str, str] | None = None, **query: str) -> Iterator[Tail]:
    connection = http.client.HTTPConnection("127.0.0.1", app.port, timeout=10)
    path = "/api/tail?" + urllib.parse.urlencode(query)
    before = len(app.hub._subscribers)
    connection.request("GET", path, headers=headers or {})
    response = connection.getresponse()
    assert response.status == 200
    wait_for(lambda: len(app.hub._subscribers) > before)
    try:
        yield Tail(response)
    finally:
        response.close()
        connection.close()


def test_live_tail(app: Instance, docker: FakeDocker) -> None:
    web = next(c for c in docker.containers.values() if c.name == "shop-web-1")
    with tail(app, service="shop/web", q="checkout") as stream:
        docker.log(web, "GET /other")
        docker.log(web, "POST /checkout 1")
        event, last_id, lines = stream.next()
        assert event == "lines"
        assert [line["text"] for line in lines] == ["POST /checkout 1"]
        docker.die(web, 1)
        event, _, marker = stream.next()
        assert (event, marker["kind"], marker["exit_code"]) == ("marker", "exit", 1)
    docker.start(web)
    docker.log(web, "POST /checkout 2")
    wait_for(lambda: app.texts("shop/web")[-1] == "POST /checkout 2")
    # A browser that reconnects names the last message it saw.
    with tail(app, {"Last-Event-ID": last_id}, service="shop/web", q="checkout") as stream:
        docker.log(web, "POST /checkout 3")
        assert [line["text"] for line in stream.next()[2]] == ["POST /checkout 2"]
        assert [line["text"] for line in stream.next()[2]] == ["POST /checkout 3"]


def test_live_tail_leaves_out_backfilled_lines(app: Instance, docker: FakeDocker) -> None:
    import time

    with tail(app) as stream:
        late = docker.create("late")
        docker.log(late, "yesterday", at=time.time_ns() - 86_400 * 10**9)
        docker.log(late, "now")
        docker.start(late)
        texts = []
        while "now" not in texts:
            event, _, data = stream.next()
            texts += [line["text"] for line in data] if event == "lines" else []
        assert texts == ["now"]
    wait_for(lambda: app.texts("late") == ["yesterday", "now"])


def test_number_of_tails_is_limited(app: Instance, monkeypatch: pytest.MonkeyPatch) -> None:
    held = 0
    while app.server.app.tails.acquire(blocking=False):
        held += 1
    assert held == server_module.MAX_TAILS
    assert app.get("/api/tail")[0] == 503


def test_slow_tail_loses_lines_instead_of_blocking(app: Instance) -> None:
    subscription = app.hub.subscribe()
    lines = app.store.lines(limit=50).lines
    for _ in range(app.hub.CAPACITY // 50 + 2):
        app.hub.publish(lines)
    items, dropped = subscription.get(0)
    assert (len(items), dropped) == (app.hub.CAPACITY, 100)
    assert subscription.get(0) == ([], 0)
    subscription.close()
