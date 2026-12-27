"""Run the built image against a real Docker daemon. Used by CI:

    docker build -t ghcr.io/ujwalakrishna/logkeep:1 . && python3 tests/smoke/smoke.py

Creates and removes containers whose names start with "smoke-", and the projects "shop" and
"logkeep-smoke".
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
IMAGE = "ghcr.io/ujwalakrishna/logkeep:1"
API = "http://127.0.0.1:8377/api/"
COMPOSE = ["compose", "-p", "logkeep-smoke", "-f", str(HERE.parents[1] / "compose.yml")]
RECEIVER = """
import http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        print("ALERT", self.rfile.read(int(self.headers["Content-Length"])).decode(), flush=True)
        self.send_response(200); self.end_headers()
    def log_message(self, *a): pass
http.server.HTTPServer(("", 80), H).serve_forever()
"""


def docker(*args: str, check: bool = True, **env: str) -> str:
    result = subprocess.run(
        ["docker", *args], capture_output=True, text=True, env={**os.environ, **env}
    )
    if check and result.returncode:
        raise SystemExit(f"docker {' '.join(args)} failed:\n{result.stdout}{result.stderr}")
    return result.stdout + result.stderr


def get(path: str, **query: Any) -> Any:
    url = API + path + "?" + urllib.parse.urlencode(query)
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.load(response)


def texts(service: str, **query: Any) -> list[str]:
    try:
        return [line["text"] for line in get("logs", service=service, limit=1000, **query)["lines"]]
    except urllib.error.HTTPError:
        return []  # the service is not known yet


def kinds(service: str) -> list[str]:
    return [event["kind"] for event in get("events", service=service)["events"]]


def wait(what: str, condition: Callable[[], Any], timeout: float = 45) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        try:
            value = condition()
        except OSError:
            value = None
        if value:
            print(f"ok    {what}", flush=True)
            return value
        if time.monotonic() > deadline:
            raise SystemExit(f"FAIL  {what}")
        time.sleep(0.3)


def build_web(version: str) -> None:
    script = (
        f'echo "web {version} started"; i=0; '
        f'while [ $i -lt 5 ]; do i=$((i+1)); echo "web {version} request $i"; done; '
        "exec sleep 1000"
    )
    dockerfile = f"FROM busybox\nCMD {json.dumps(['sh', '-c', script])}\n"
    subprocess.run(
        ["docker", "build", "-q", "-t", f"logkeep-smoke-web:{version}", "-"],
        input=dockerfile,
        text=True,
        check=True,
        stdout=subprocess.DEVNULL,
    )


def main() -> None:
    print(docker("version", "--format", "Docker {{.Server.Version}}, API {{.Server.APIVersion}}"))
    build_web("1")
    build_web("2")
    python = ["--entrypoint", "python", IMAGE, "-c"]

    # Before logkeep runs: history to backfill, and an error that must not raise an alert.
    docker("run", "-d", "--name", "smoke-old", "busybox", "sh", "-c",
           "echo early line; echo ERROR known problem 1; exit 3")  # fmt: skip
    docker("run", "-d", "--name", "smoke-receiver", *python, RECEIVER)
    docker("wait", "smoke-old")

    docker(*COMPOSE, "up", "-d", "--no-build", LOGKEEP_WEBHOOK_URL="http://smoke-receiver/hook")
    # Docker does not route between bridge networks, so the receiver joins the one of logkeep.
    docker("network", "connect", "logkeep-smoke_default", "smoke-receiver")
    wait("logkeep connects", lambda: get("status")["docker"] == "connected")
    wait("backfill", lambda: texts("smoke-old") == ["early line", "ERROR known problem 1"])
    wait("start and exit are inferred", lambda: kinds("smoke-old") == ["start", "exit"])
    assert get("events", service="smoke-old")["events"][-1]["exit_code"] == 3

    first = ["web 1 started", *(f"web 1 request {i}" for i in range(1, 6))]
    second = [line.replace("web 1", "web 2") for line in first]
    shop = ["compose", "-f", str(HERE / "shop.yml")]
    docker(*shop, "up", "-d", VERSION="1")
    wait("a new service is followed", lambda: texts("shop/web") == first)
    docker(*shop, "up", "-d", VERSION="2")
    wait("history continues across a redeploy", lambda: texts("shop/web") == first + second)
    wait("the deploy is marked", lambda: kinds("shop/web") == ["start", "exit", "deploy"])
    deploy = get("events", service="shop/web")["events"][-1]
    images = (deploy["previous_image"], deploy["image"])
    assert images == ("logkeep-smoke-web:1", "logkeep-smoke-web:2"), images
    assert "web 1" not in docker("logs", "shop-web-1"), "Docker itself has lost the old lines"
    docker("restart", "-t", "1", "shop-web-1")
    wait("a restart is marked", lambda: kinds("shop/web")[-2:] == ["exit", "restart"])
    wait("lines after the restart", lambda: texts("shop/web") == first + second * 2)

    docker("run", "-d", "--name", "smoke-oom", "--memory", "64m", "--memory-swap", "64m", *python,
           "import time; time.sleep(1); x = bytearray(400 * 2**20); time.sleep(60)")  # fmt: skip
    wait("an out-of-memory kill is marked", lambda: "oom" in kinds("smoke-oom"))
    wait("with its exit", lambda: kinds("smoke-oom")[-1] == "exit")
    assert get("events", service="smoke-oom")["events"][-1]["exit_code"] == 137

    docker("run", "-d", "--name", "smoke-errors", *python,
           "import sys\nfor i in range(3): print(f'ERROR order {i} failed', file=sys.stderr)\n"
           "print('x' * 40000)\nraise ValueError('bad id 7')")  # fmt: skip
    wait("a long line is one line", lambda: "x" * 40_000 in texts("smoke-errors"))
    alerts = wait(
        "new errors send alerts",
        lambda: (out := docker("logs", "smoke-receiver")).count("ALERT") >= 2 and out,
    )
    bodies = [json.loads(line[6:]) for line in alerts.splitlines() if line.startswith("ALERT")]
    messages = sorted(body["message"] for body in bodies)
    # The receiver logs what it gets, which must not raise further alerts.
    assert messages == ["ERROR order 0 failed", "ValueError: bad id 7"], messages

    docker("run", "-d", "-t", "--name", "smoke-tty", "busybox", "sh", "-c",
           r"printf '\033[31mcoloured\033[0m\n'; exec sleep 1000")  # fmt: skip
    wait("a terminal container", lambda: texts("smoke-tty") == ["coloured"])
    found = [line["service"] for line in get("logs", q="web request -2")["lines"]]
    assert set(found) == {"shop/web"}, found
    cli = docker(
        *COMPOSE, "exec", "-T", "logkeep", "logkeep", "search", '"web 1 request 5"', "--json"
    )
    assert json.loads(cli)["service"] == "shop/web"
    print("ok    search over HTTP and in the container", flush=True)

    before = {name: texts(name) for name in ("shop/web", "smoke-old", "smoke-errors")}
    docker(*COMPOSE, "stop")
    docker("exec", "shop-web-1", "sh", "-c", "echo written while logkeep was down > /proc/1/fd/1")
    docker(*COMPOSE, "start")
    expected = [*before["shop/web"], "written while logkeep was down"]
    wait("catch-up after downtime", lambda: texts("shop/web") == expected)
    time.sleep(3)
    before["shop/web"] = expected
    assert {name: texts(name) for name in before} == before
    print("ok    nothing is lost or stored twice", flush=True)
    names = [service["service"] for service in get("services")["services"]]
    assert not [name for name in names if name.startswith("logkeep-smoke/")], "ignores itself"
    container = docker(*COMPOSE, "ps", "-q", "logkeep").strip()
    wait(
        "the health check passes",
        lambda: docker("inspect", "-f", "{{.State.Health.Status}}", container).strip() == "healthy",
        60,
    )
    started = time.monotonic()
    docker(*COMPOSE, "stop")
    assert time.monotonic() - started < 8, "SIGTERM must stop logkeep"
    print("ok    stops on SIGTERM", flush=True)


def clean() -> None:
    names = docker("ps", "-aq", "--filter", "name=^smoke-", check=False).split()
    if names:
        docker("rm", "-f", *names, check=False)
    docker("compose", "-f", str(HERE / "shop.yml"), "down", "-t", "1", check=False, VERSION="2")
    docker(*COMPOSE, "down", "-v", "-t", "1", check=False)


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        print(docker(*COMPOSE, "logs", check=False), file=sys.stderr)
        raise
    finally:
        clean()
