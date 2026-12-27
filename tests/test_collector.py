from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import Instance, Receiver, wait_for
from fake_docker import FakeDocker

from logkeep.alerts import Target
from logkeep.docker import DockerClient
from logkeep.store import DAY, SECOND

Launch = Callable[..., Instance]
MINUTE = 60 * SECOND


def test_backfill_on_first_start(docker: FakeDocker, launch: Launch) -> None:
    now = time.time_ns()
    web = docker.run("shop-web-1", project="shop", service="web", at=now - DAY)
    old = [docker.log(web, f"line {i}", at=now - DAY + i * SECOND) for i in range(2500)]
    crashed = docker.run("worker", at=now - 2 * DAY)
    docker.log(crashed, "goodbye", stream="stderr", at=now - 2 * DAY + SECOND)
    docker.die(crashed, 3, at=now - 2 * DAY + 2 * SECOND)
    ancient = docker.run("ancient", at=now - 90 * DAY)
    docker.log(ancient, "beyond retention", at=now - 90 * DAY + 1)

    app = launch()
    wait_for(lambda: len(app.texts("shop/web")) == 2500 and app.texts("worker"))
    assert app.texts("shop/web") == [f"line {i}" for i in range(2500)]
    page = app.store.lines(limit=2500)
    assert [line.ts for line in page.lines] == old
    assert app.kinds("shop/web") == ["start"]
    assert app.kinds("worker") == ["start", "exit"]
    exit_event = app.store.events()[1]
    assert (exit_event.kind, exit_event.exit_code) == ("exit", 3)
    assert app.texts("ancient") == []

    docker.log(web, "live line")
    wait_for(lambda: app.texts("shop/web")[-1] == "live line")


def test_history_continues_across_a_recreated_container(docker: FakeDocker, launch: Launch) -> None:
    app = launch()
    wait_for(lambda: app.collector.status == "connected")
    first = docker.run("shop-web-1", project="shop", service="web", image="web:1.4.1")
    docker.log(first, "from the old container")
    wait_for(lambda: app.texts("shop/web"))
    # Compose creates the new container under a temporary name, then stops the old one.
    second = docker.create("abc_shop-web-1", project="shop", service="web", image="web:1.4.2")
    docker.die(first, 143)
    docker.remove(first)
    second.name = "shop-web-1"
    docker.start(second)
    docker.log(second, "from the new container")

    wait_for(lambda: len(app.texts("shop/web")) == 2)
    assert app.texts("shop/web") == ["from the old container", "from the new container"]
    wait_for(lambda: app.kinds("shop/web") == ["start", "exit", "deploy"])
    deploy = app.store.events()[-1]
    assert (deploy.previous_image, deploy.image) == ("web:1.4.1", "web:1.4.2")
    states = {c.docker_id: c.state for c in app.store.containers()}
    assert states == {first.id: "removed", second.id: "running"}
    assert {c.name for c in app.store.containers()} == {"shop-web-1"}


def test_same_tag_with_a_new_image_names_the_old_id(docker: FakeDocker, launch: Launch) -> None:
    app = launch()
    wait_for(lambda: app.collector.status == "connected")
    first = docker.run("web", image="web:latest")
    wait_for(lambda: app.kinds("web") == ["start"])
    docker.die(first)
    docker.remove(first)
    second = docker.create("web", image="web:latest")
    second.image_id = "sha256:" + "ab" * 32
    docker.start(second)
    wait_for(lambda: app.kinds("web")[-1] == "deploy")
    previous = app.store.events()[-1].previous_image
    assert previous == f"web:latest ({first.image_id[7:19]})"


def test_replicas_and_one_off_runs_are_not_deploys(docker: FakeDocker, launch: Launch) -> None:
    app = launch()
    wait_for(lambda: app.collector.status == "connected")
    docker.run("shop-web-1", project="shop", service="web")
    docker.run("shop-web-2", project="shop", service="web", number="2")
    one_off = {"com.docker.compose.oneoff": "True"}
    docker.run("shop-web-run-1", project="shop", service="web", labels=one_off)
    wait_for(lambda: len(app.kinds("shop/web")) == 3)
    assert app.kinds("shop/web") == ["start"] * 3


def test_restart_and_oom(docker: FakeDocker, launch: Launch) -> None:
    app = launch()
    wait_for(lambda: app.collector.status == "connected")
    worker = docker.run("worker")
    for round_ in range(3):  # a crash loop faster than one second
        docker.log(worker, f"run {round_}")
        docker.die(worker, 137, oom=True)
        docker.start(worker)
    docker.log(worker, "run 3")
    wait_for(lambda: len(app.texts("worker")) == 4)
    assert app.texts("worker") == ["run 0", "run 1", "run 2", "run 3"]
    wait_for(lambda: len(app.kinds("worker")) == 10)
    assert app.kinds("worker") == ["start"] + ["oom", "exit", "restart"] * 3


def test_daemon_restart(docker: FakeDocker, launch: Launch) -> None:
    app = launch()
    web = docker.run("web")
    docker.log(web, "before")
    wait_for(lambda: app.texts("web") == ["before"])
    docker.stop()
    wait_for(lambda: "cannot reach Docker" in app.collector.status)
    status, body = app.get("/api/status")
    assert status == 200 and "cannot reach Docker" in body["docker"]
    docker.log(web, "while the API was away")
    docker.serve()
    wait_for(lambda: app.collector.status == "connected")
    docker.log(web, "after")
    wait_for(lambda: len(app.texts("web")) == 3)
    assert app.texts("web") == ["before", "while the API was away", "after"]
    assert app.kinds("web") == ["start"]


def test_logkeep_restart_neither_loses_nor_repeats(docker: FakeDocker, launch: Launch) -> None:
    app = launch()
    web = docker.run("shop-web-1", project="shop", service="web")
    for i in range(1200):
        docker.log(web, f"line {i % 3}")  # many identical texts
    wait_for(lambda: len(app.texts("shop/web")) == 1200)
    app.stop()
    docker.log(web, "logged while logkeep was down")
    docker.die(web, 1)
    docker.start(web)
    docker.log(web, "after the crash")
    again = launch()
    docker.log(web, "live again")
    wait_for(lambda: "live again" in again.texts("shop/web"))
    texts = again.texts("shop/web")
    assert len(texts) == 1203
    assert texts[1200:] == ["logged while logkeep was down", "after the crash", "live again"]
    # The daemon still knew the events from the time in between.
    assert again.kinds("shop/web") == ["start", "exit", "restart"]


def test_events_after_a_session_without_any(docker: FakeDocker, launch: Launch) -> None:
    web = docker.run("web", at=time.time_ns() - 60 * MINUTE)
    app = launch()
    wait_for(lambda: app.collector.status == "connected")
    app.stop()
    docker.die(web, 1)
    docker.start(web)
    again = launch()
    wait_for(lambda: again.collector.status == "connected")
    assert again.kinds("web") == ["start", "exit", "restart"]


def test_markers_are_inferred_when_the_daemon_forgot_the_events(
    docker: FakeDocker, launch: Launch
) -> None:
    app = launch()
    old = docker.run("shop-web-1", project="shop", service="web", image="web:1")
    docker.log(old, "old")
    wait_for(lambda: app.texts() == ["old"])
    app.stop()
    docker.die(old)
    docker.remove(old)
    docker.run("shop-web-1", project="shop", service="web", image="web:2")
    docker.events.clear()
    again = launch()
    wait_for(lambda: again.kinds("shop/web") == ["start", "deploy"])
    assert {c.docker_id: c.state for c in again.store.containers()}[old.id] == "removed"


def test_dropped_streams_are_resumed(docker: FakeDocker, launch: Launch) -> None:
    app = launch()
    web = docker.run("web")
    for i in range(30):
        docker.log(web, f"line {i}")
        if i % 10 == 9:
            docker.drop_streams()
    wait_for(lambda: len(app.texts("web")) >= 30)
    time.sleep(0.5)
    assert app.texts("web") == [f"line {i}" for i in range(30)]


def test_terminal_long_and_binary_output(docker: FakeDocker, launch: Launch) -> None:
    app = launch()
    tty = docker.run("tty", tty=True)
    docker.log(tty, "\x1b[1;31mERROR\x1b[0m in colour")
    plain = docker.run("plain")
    docker.log(plain, "x" * 40_000)
    docker.log(plain, "caf\udcff", stream="stderr")
    wait_for(lambda: len(app.texts("plain")) == 2 and app.texts("tty"))
    assert app.texts("tty") == ["ERROR in colour"]
    assert app.texts("plain") == ["x" * 40_000, "caf\ufffd"]


def test_unreadable_log_driver_is_shown(docker: FakeDocker, launch: Launch) -> None:
    message = "configured logging driver does not support reading"
    container = docker.create("quiet")
    container.log_error = message
    docker.start(container)
    app = launch()
    wait_for(lambda: app.store.containers() and app.store.containers()[0].problem)
    assert app.store.containers()[0].problem == message
    time.sleep(0.6)
    assert sum(message in report for report in app.reports) == 1, "reported once, not per retry"
    container.log_error = None
    docker.log(container, "readable now")
    wait_for(lambda: app.texts("quiet") == ["readable now"])
    docker.die(container)
    wait_for(lambda: app.store.containers()[0].problem is None)


def test_ignored_containers(docker: FakeDocker, launch: Launch) -> None:
    app = launch()
    secret = docker.run("secret", labels={"logkeep.ignore": "true"})
    docker.log(secret, "hidden")
    web = docker.run("web")
    docker.log(web, "shown")
    wait_for(lambda: app.texts() == ["shown"])
    assert [s.name for s in app.store.services()] == ["web"]


def test_only_get_requests_are_sent(docker: FakeDocker, launch: Launch) -> None:
    app = launch()
    wait_for(lambda: app.collector.status == "connected")
    web = docker.run("web")
    docker.log(web, "x")
    docker.die(web)
    docker.start(web)
    wait_for(lambda: app.kinds("web") == ["start", "exit", "restart"])
    app.stop()
    assert len(docker.requests) > 5
    assert {method for method, _ in docker.requests} == {"GET"}


def test_new_error_alerts(docker: FakeDocker, launch: Launch, receiver: Receiver) -> None:
    web = docker.run("shop-web-1", project="shop", service="web", at=time.time_ns() - 60 * MINUTE)
    docker.log(web, "ERROR known failure 1", at=time.time_ns() - 30 * MINUTE)
    app = launch(Target(webhook=receiver.url + "/hook", ntfy=receiver.url + "/topic"))
    wait_for(lambda: app.texts() == ["ERROR known failure 1"])
    docker.log(web, "ERROR known failure 2")
    docker.log(web, "Traceback (most recent call last):", stream="stderr")
    docker.log(web, "ValueError: bad id 17", stream="stderr")
    docker.log(web, "ValueError: bad id 18", stream="stderr")
    wait_for(lambda: len(receiver.received) == 2)
    time.sleep(0.4)
    assert len(receiver.received) == 2, "one message per address for one new error"
    by_path = {path: (headers, body) for path, headers, body in receiver.received}
    body = json.loads(by_path["/hook"][1])
    assert body["type"] == "new_error"
    assert (body["service"], body["container"]) == ("shop/web", "shop-web-1")
    assert body["message"] == "ValueError: bad id 17"
    assert body["text"] == "New error in shop/web: ValueError: bad id 17"
    headers, text = by_path["/topic"]
    assert headers["Title"] == "New error in shop/web"
    assert text == b"ValueError: bad id 17"


def test_logged_alerts_do_not_alert(docker: FakeDocker, launch: Launch, receiver: Receiver) -> None:
    hook = docker.run("hook")
    app = launch(Target(webhook=receiver.url))
    docker.log(hook, "ERROR boom")
    wait_for(lambda: len(receiver.received) == 1)
    docker.log(hook, "ERROR got " + receiver.received[0][2].decode())
    docker.log(hook, "ERROR another problem")
    wait_for(lambda: len(receiver.received) == 2)
    assert json.loads(receiver.received[1][2])["message"] == "ERROR another problem"
    assert len(app.texts("hook")) == 3, "the line itself is stored"


@pytest.mark.skipif(sys.platform == "win32", reason="Python on Windows has no Unix sockets")
def test_unix_socket(tmp_path: Path) -> None:
    fake = FakeDocker("/tmp/logkeep-test.sock")
    try:
        app = Instance(fake.url, tmp_path)
        try:
            web = fake.run("web")
            fake.log(web, "over a socket")
            wait_for(lambda: app.texts("web") == ["over a socket"])
        finally:
            app.stop()
    finally:
        fake.stop()
        Path("/tmp/logkeep-test.sock").unlink()


def test_not_a_docker_api(launch: Launch, receiver: Receiver) -> None:
    client = DockerClient(receiver.url.replace("http", "tcp"))
    with pytest.raises(Exception, match="HTTP 501"):
        client.connect()
