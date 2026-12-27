from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest
from conftest import Receiver, free_port, wait_for
from fake_docker import FakeDocker

from logkeep import cli
from logkeep.store import SECOND


@pytest.fixture
def stored(docker: FakeDocker, tmp_path: Path) -> Path:
    """A data directory written by the real `logkeep serve` command."""
    old = docker.run("shop-web-1", project="shop", service="web", image="web:1")
    for i in range(5):
        docker.log(old, f"GET /items/{i} 200")
    docker.die(old, 0)
    docker.remove(old)
    new = docker.run("shop-web-1", project="shop", service="web", image="web:2")
    docker.log(new, "ERROR payment 17 failed", stream="stderr")
    other = docker.run("blog-web-1", project="blog", service="web")
    docker.log(other, "payment page")
    data = tmp_path / "data"
    port = free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOGKEEP")}
    env |= {"DOCKER_HOST": docker.url, "LOGKEEP_DATA": str(data), "LOGKEEP_PORT": str(port)}
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    process = subprocess.Popen(
        [sys.executable, "-m", "logkeep"], env=env, stderr=subprocess.PIPE, creationflags=flags
    )
    try:

        def ready() -> bool:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/logs", timeout=2) as r:
                    return len(json.load(r)["lines"]) == 2
            except OSError:
                return False

        wait_for(ready, 30)
        if sys.platform == "win32":
            process.terminate()  # there is no SIGTERM to handle
            process.communicate(timeout=20)
        else:
            process.send_signal(signal.SIGTERM)
            _, errors = process.communicate(timeout=20)
            assert process.returncode == 0
            assert b"stopping" in errors
    finally:
        if process.poll() is None:
            process.kill()
            _, errors = process.communicate()
            print(errors.decode())
    return data


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(argv)
    output = capsys.readouterr()
    return code, output.out, output.err


def test_reading_commands(stored: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = ("--data", str(stored))
    code, out, _ = run(capsys, "services", *data)
    assert code == 0
    assert [line.split()[0] for line in out.splitlines()] == ["SERVICE", "blog/web", "shop/web"]

    code, out, _ = run(capsys, "logs", "shop/web", *data)
    assert code == 0
    assert "--- start shop-web-1: web:2 ---" in out
    assert out.splitlines()[-1].endswith("ERROR payment 17 failed")

    code, out, _ = run(capsys, "search", "payment", *data, "--json")
    assert code == 0
    records = [json.loads(line) for line in out.splitlines()]
    assert {(r["service"], r["text"]) for r in records} == {
        ("shop/web", "ERROR payment 17 failed"),
        ("blog/web", "payment page"),
    }
    code, out, _ = run(capsys, "search", "payment", "--service", "blog/web", *data)
    assert (code, len(out.splitlines())) == (0, 1)

    code, out, _ = run(capsys, "errors", *data)
    assert (code, "ERROR payment 17 failed" in out) == (0, True)
    code, out, _ = run(capsys, "errors", *data, "--json")
    assert json.loads(out)["count"] == 1
    code, out, _ = run(capsys, "events", *data, "--json")
    assert {json.loads(line)["kind"] for line in out.splitlines()} == {"start"}

    assert run(capsys, "search", "absent", *data) == (1, "", "")
    assert run(capsys, "search", "payment", "--until", "1d", *data)[0] == 1
    code, _, err = run(capsys, "logs", "web", *data)
    assert (code, "ambiguous: blog/web, shop/web" in err) == (2, True)
    code, _, err = run(capsys, "logs", "nope", *data)
    assert (code, "stored services: blog/web, shop/web" in err) == (2, True)
    assert run(capsys, "search", " ", *data)[0] == 2


def test_limit_note(stored: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run(capsys, "search", "payment", "-n", "1", "--data", str(stored))
    assert (code, len(out.splitlines())) == (0, 1)
    assert "raise --limit" in err


def test_follow_prints_each_line_once(tmp_path: Path) -> None:
    import itertools
    import threading
    import time

    from logkeep.store import NewLine, Store

    store = Store(tmp_path)
    web = store.add_container(
        "a", project="", service="web", name="web", number="", image="i", image_id="",
        state="running", first_seen=1,
    )  # fmt: skip
    now = time.time_ns()

    def lines(*pairs: tuple[int, str]) -> list[NewLine]:
        return [NewLine(web.service_id, web.id, ts, "stdout", text) for ts, text in pairs]

    store.write(lines((now, "shown before")))
    seen = {line.seq for line in store.lines().lines}
    follow = cli._follow(store, [web.service_id], now, seen, 0)

    def later() -> None:
        store.write(lines((now + SECOND, "b")))
        time.sleep(0.7)
        store.write(lines((now + SECOND // 2, "a, late"), (now + 2 * SECOND, "c")))
        store.add_event(web, "restart", now + 3 * SECOND)

    thread = threading.Thread(target=later)
    thread.start()
    items = list(itertools.islice(follow, 4))
    thread.join()
    store.close()
    assert [getattr(item, "text", None) or item.kind for item in items] == [  # type: ignore[union-attr]
        "b",
        "a, late",
        "c",
        "restart",
    ]


@pytest.mark.parametrize(
    "argv",
    [
        ["serve", "--docker", "npipe:////./pipe/docker_engine"],
        ["serve", "--max-size", "1MB"],
        ["serve", "--webhook", "not a url"],
        ["test-alert"],
    ],
)
def test_runtime_errors(
    argv: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("LOGKEEP_WEBHOOK_URL", "LOGKEEP_NTFY_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOGKEEP_DATA", str(tmp_path / "x"))
    code, _, err = run(capsys, *argv)
    assert code == 2
    assert err.startswith("logkeep: ")


@pytest.mark.parametrize(
    "argv",
    [["--max-size", "huge"], ["--port", "70000"], ["logs"], ["nope"], ["logs", "x", "-n", "0"]],
)
def test_usage_errors(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(argv)
    assert caught.value.code == 2


def test_port_in_use(
    docker: FakeDocker, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    port = docker.url.rpartition(":")[2]
    code, _, err = run(capsys, "--data", str(tmp_path), "--docker", docker.url, "--port", port)
    assert (code, "cannot listen on" in err) == (2, True)


def test_test_alert(receiver: Receiver, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "test-alert", "--webhook", receiver.url)[0] == 0
    assert json.loads(receiver.received[0][2])["type"] == "test"
    receiver.answers = [403]
    code, _, err = run(capsys, "test-alert", "--webhook", receiver.url)
    assert (code, "HTTP 403" in err) == (2, True)
