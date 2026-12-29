"""Run logkeep against the fake Docker API of the tests, with a small scripted shop.

Used for the demo video and for looking at the UI without Docker:

    python scripts/demo/scene.py            # http://127.0.0.1:8377, Ctrl+C to stop

Commands on stdin let the recorder decide when things happen: "deploy", "fail", "oom", "quit".
"""

from __future__ import annotations

import argparse
import random
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from fake_docker import FakeContainer, FakeDocker  # noqa: E402

SECOND = 10**9
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE
PATHS = ["/", "/items", "/items/{n}", "/cart", "/checkout", "/api/stock/{n}"]


class Shop:
    def __init__(self, docker: FakeDocker) -> None:
        self.docker = docker
        self.random = random.Random(11)
        self.lock = threading.Lock()
        now = time.time_ns()
        self.web = self.service("web", "shop/web:1.4.1", now - 23 * HOUR)
        self.api = self.service("api", "shop/api:2.0.3", now - 23 * HOUR)
        self.worker = self.service("worker", "shop/worker:2.0.3", now - 23 * HOUR)
        self.db = self.service("db", "postgres:17", now - 23 * HOUR)
        self.proxy = docker.run("proxy", image="caddy:2", at=now - 23 * HOUR)

    def service(self, name: str, image: str, at: int) -> FakeContainer:
        return self.docker.run(f"shop-{name}-1", project="shop", service=name, image=image, at=at)

    def line(self, at: int | None = None) -> None:
        r, log = self.random, self.docker.log
        n = r.randrange(1000, 9999)
        path = r.choice(PATHS).format(n=n)
        with self.lock:
            kind = r.random()
            if kind < 0.45:
                log(self.web, f"INFO  GET {path} 200 {r.randrange(4, 90)}ms", at=at)
            elif kind < 0.7:
                log(
                    self.api,
                    f'{{"level":"info","msg":"request","path":"{path}","ms":{n % 80}}}',
                    at=at,
                )
            elif kind < 0.85:
                log(self.worker, f"INFO  job {n} done in {r.randrange(10, 400)}ms", at=at)
            elif kind < 0.93:
                log(self.db, f"LOG:  checkpoint complete: wrote {n % 300} buffers", at=at)
            elif kind < 0.99:
                log(self.proxy, f"handled request host=shop.example status=200 size={n}", at=at)
            else:
                log(self.api, f'{{"level":"warn","msg":"slow query","ms":{n}}}', at=at)

    def history(self) -> None:
        """A day of logs with some errors in it."""
        now = time.time_ns()
        moments = sorted(now - int(self.random.random() ** 1.15 * 22.9 * HOUR) for _ in range(9000))
        for at in moments:
            self.line(at)
            if self.random.random() < 0.004:
                self.docker.log(
                    self.api,
                    '{"level":"error","msg":"payment provider timeout after 5000ms"}',
                    at=at + 1000,
                )

    def deploy_web(self, image: str, at: int | None = None) -> None:
        with self.lock:
            at = at or time.time_ns()
            old = self.web
            self.docker.log(old, "INFO  SIGTERM received, closing server", at=at)
            new = self.docker.create(
                "shop-web-1", project="shop", service="web", image=image, at=at + SECOND // 10
            )
            self.docker.die(old, 0, at=at + SECOND // 5)
            self.docker.remove(old)
            self.docker.start(new, at=at + SECOND // 2)
            self.web = new
            self.docker.log(new, "INFO  listening on :3000", at=at + SECOND)

    def out_of_memory(self) -> None:
        with self.lock:
            for percent in (90, 94, 98):
                self.docker.log(self.worker, f"WARN  heap at {percent}%")
            self.docker.die(self.worker, 137, oom=True)
            self.docker.start(self.worker)
            self.docker.log(self.worker, "INFO  worker ready")

    def fail(self) -> None:
        with self.lock:
            self.docker.log(self.web, "INFO  POST /checkout", stream="stdout")
            self.docker.log(
                self.web,
                "TypeError: Cannot read properties of undefined (reading 'total')",
                stream="stderr",
            )
            self.docker.log(self.web, "    at renderCart (/app/cart.js:42:17)", stream="stderr")
            self.docker.log(self.web, "INFO  POST /checkout 500 12ms", stream="stdout")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8377)
    parser.add_argument("--docker-port", type=int, default=0)
    parser.add_argument("--rate", type=float, default=3.0, help="lines per second")
    parser.add_argument("--data", help="keep the database in this directory")
    options = parser.parse_args()
    docker = FakeDocker(("127.0.0.1", options.docker_port))
    shop = Shop(docker)
    shop.history()
    stop = threading.Event()

    def traffic() -> None:
        while not stop.wait(shop.random.expovariate(options.rate)):
            shop.line()

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        process = subprocess.Popen(
            [
                sys.executable, "-m", "logkeep", "serve", "--docker", docker.url,
                "--port", str(options.port), "--data", options.data or directory,
            ],
            stdin=subprocess.DEVNULL,
        )  # fmt: skip
        threading.Thread(target=traffic, daemon=True).start()
        try:
            for command in sys.stdin:
                if command.strip() == "deploy":
                    shop.deploy_web("shop/web:1.5.0")
                elif command.strip() == "fail":
                    shop.fail()
                elif command.strip() == "oom":
                    shop.out_of_memory()
                elif command.strip() == "quit":
                    break
            else:
                process.wait()  # stdin is closed: run until stopped
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            process.terminate()
            process.wait()
            docker.stop()


if __name__ == "__main__":
    main()
