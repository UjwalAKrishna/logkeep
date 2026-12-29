"""Follow every container: one thread for events, one per container log, one writer."""

from __future__ import annotations

import collections
import queue
import socket
import threading
import time
from collections.abc import Callable
from typing import Any

from logkeep import errors
from logkeep.alerts import NEW_ERROR, Alert, Notifier
from logkeep.docker import (
    MULTIPLEXED_STREAM,
    RAW_STREAM,
    DockerClient,
    DockerError,
    LogDecoder,
    LogLine,
    Stream,
    json_objects,
    parse_timestamp,
)
from logkeep.store import Container, Event, Line, NewLine, Service, Store, StoreError

SECOND = 10**9
IGNORE_LABEL = "logkeep.ignore"
BATCH_LINES = 1000
BATCH_CHARS = 512 * 1024
BATCH_DELAY = 0.2
MAINTAIN_INTERVAL = 60.0
EXPIRE_INTERVAL = 3600.0
RECONNECT_MAX = 30.0
# A start this long after creation is a restart, when nothing better is known.
FIRST_START_WINDOW = 120 * SECOND
EVENTS = {"create", "start", "die", "oom", "destroy"}

Report = Callable[[str], None]


class Hub:
    """Passes stored lines and events on to live tails. A slow tail loses items, not the writer."""

    CAPACITY = 5000

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[Subscription] = set()

    def subscribe(self) -> Subscription:
        subscription = Subscription(self)
        with self._lock:
            self._subscribers.add(subscription)
        return subscription

    def unsubscribe(self, subscription: Subscription) -> None:
        with self._lock:
            self._subscribers.discard(subscription)

    def publish(self, items: list[Line] | list[Event]) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for subscription in subscribers:
            subscription.put(items)


class Subscription:
    def __init__(self, hub: Hub) -> None:
        self._hub = hub
        self._items: collections.deque[Line | Event] = collections.deque()
        self._dropped = 0
        self._ready = threading.Condition()

    def put(self, items: list[Line] | list[Event]) -> None:
        with self._ready:
            self._items.extend(items)
            while len(self._items) > Hub.CAPACITY:
                self._items.popleft()
                self._dropped += 1
            self._ready.notify()

    def get(self, timeout: float) -> tuple[list[Line | Event], int]:
        """Waiting items, and how many were lost before them."""
        with self._ready:
            if not self._items:
                self._ready.wait(timeout)
            items, dropped = list(self._items), self._dropped
            self._items.clear()
            self._dropped = 0
        return items, dropped

    def close(self) -> None:
        self._hub.unsubscribe(self)


def identify(info: dict[str, Any]) -> dict[str, str]:
    """The stable identity of a container, from its inspect data."""
    config = info.get("Config") or {}
    labels = config.get("Labels") or {}
    name = str(info.get("Name") or info["Id"][:12]).lstrip("/")
    project = labels.get("com.docker.compose.project", "")
    service = labels.get("com.docker.compose.service", "")
    number = ""
    if project and service:
        number = labels.get("com.docker.compose.container-number", "1")
        if labels.get("com.docker.compose.oneoff", "").lower() == "true":
            number = f"run-{info['Id'][:12]}"  # `docker compose run` replaces nothing
    else:
        project, service = "", name
    return {
        "project": project,
        "service": service,
        "name": name,
        "number": number,
        "image": str(config.get("Image") or ""),
        "image_id": str(info.get("Image") or ""),
        "state": str((info.get("State") or {}).get("Status") or "unknown"),
    }


def docker_time(value: object) -> int:
    """Nanoseconds of a Docker timestamp, 0 for "never"."""
    parsed = parse_timestamp(str(value or "").encode())
    return parsed[0] if parsed and parsed[0] > 0 else 0


class Collector:
    def __init__(
        self, client: DockerClient, store: Store, notifier: Notifier, hub: Hub, report: Report
    ) -> None:
        self._client = client
        self._store = store
        self._notifier = notifier
        self._hub = hub
        self._report = report
        self._created = store.created
        self._hostname = socket.gethostname()
        self._stopping = threading.Event()
        # An Event in the queue is set once everything before it has been stored.
        self._queue: queue.Queue[NewLine | threading.Event] = queue.Queue(maxsize=20_000)
        self._lock = threading.Lock()
        self._readers: dict[str, bool] = {}  # docker id: read again after the current stream
        self._streams: set[Stream] = set()
        self._labels: dict[int, str] = {}
        self._names: dict[int, str] = {}
        self._writer = threading.Thread(target=self._write_loop, name="writer", daemon=True)
        self.status = "connecting"  # "connected", or why there is no connection

    # -------------------------------------------------------------- lifecycle

    def start(self) -> None:
        self._writer.start()
        threading.Thread(target=self._event_loop, name="events", daemon=True).start()

    def stop(self) -> None:
        """Stop reading, then store what was already received."""
        self._stopping.set()
        with self._lock:
            streams = list(self._streams)
        for stream in streams:
            stream.close()
        # Only the writer holds data that matters. A reader blocked on its socket can take a
        # moment to notice the shutdown on Windows, and finds the store closed if it does.
        self._writer.join(10)

    def _open(self, stream: Stream) -> Stream:
        with self._lock:
            self._streams.add(stream)
        if self._stopping.is_set():
            stream.close()
        return stream

    def _done(self, stream: Stream) -> None:
        with self._lock:
            self._streams.discard(stream)

    # -------------------------------------------------------------- events

    def _event_loop(self) -> None:
        delay = 1.0
        while not self._stopping.is_set():
            started = time.monotonic()
            try:
                self._session()
                problem = "Docker closed the event stream"
            except (DockerError, StoreError) as error:
                problem = str(error)
            except Exception as error:
                problem = f"unexpected {type(error).__name__}: {error}"
            if self._stopping.is_set():
                return
            if time.monotonic() - started > RECONNECT_MAX:
                delay = 1.0
            if problem != self.status:
                self._report(f"{problem}; retrying")
            self.status = problem
            self._stopping.wait(delay)
            delay = min(delay * 2, RECONNECT_MAX)

    def _session(self) -> None:
        """One connection to the daemon: catch up, compare, then follow."""
        now = self._client.connect()
        last = self._store.get_meta("last_event")
        if last is not None:
            with self._client.events(since=int(last), until=now) as stream:
                self._open(stream)
                try:
                    for event in json_objects(stream.chunks()):
                        self._handle(event)
                finally:
                    self._done(stream)
        else:
            # The next start replays from here, also when no event arrives until then.
            self._store.set_meta("last_event", str(now * SECOND))
        with self._client.events(since=now * SECOND) as stream:
            self._open(stream)
            try:
                self._reconcile()
                self._report("connected to Docker, following containers")
                self.status = "connected"
                for event in json_objects(stream.chunks()):
                    self._handle(event)
            finally:
                self._done(stream)

    def _handle(self, event: dict[str, Any]) -> None:
        action = str(event.get("Action") or event.get("status") or "")
        actor = event.get("Actor") or {}
        docker_id = str(actor.get("ID") or event.get("id") or "")
        ts = int(event.get("timeNano") or int(event.get("time") or 0) * SECOND)
        if action not in EVENTS or not docker_id:
            return
        if action == "destroy":
            known = self._store.container(docker_id)
            if known is not None:
                self._store.set_state(known.id, "removed")
        else:
            attributes = actor.get("Attributes") or {}
            self._container_event(action, docker_id, ts, attributes)
        self._store.set_meta("last_event", str(ts))

    def _container_event(
        self, action: str, docker_id: str, ts: int, attributes: dict[str, Any]
    ) -> None:
        before = self._store.container(docker_id)
        try:
            info = self._client.inspect(docker_id)
        except DockerError as error:
            if error.status != 404:
                raise
            info = None  # already removed
        container = before if info is None else self._register(info)
        if container is None:
            return
        if action == "create":
            # The inspect data can already say "running" when events arrive late. A container that
            # was known before is being replayed, and its state is right.
            if before is None:
                self._store.set_state(container.id, "created")
        elif action == "start":
            self._mark_start(container, ts, before)
            if info is not None:
                self._read(container, self._is_tty(info))
        elif action == "die":
            code = str(attributes.get("exitCode", ""))
            self._mark(container, "exit", ts, exit_code=int(code) if code.isdigit() else None)
            if info is None:
                self._store.set_state(container.id, "exited")
        elif action == "oom":
            self._mark(container, "oom", ts)

    def _reconcile(self) -> None:
        """Register all containers, add markers that were missed and start reading."""
        present = []
        found = []
        for item in self._client.containers():
            docker_id = str(item.get("Id") or "")
            present.append(docker_id)
            before = self._store.container(docker_id)
            try:
                info = self._client.inspect(docker_id)
            except DockerError as error:
                if error.status == 404:
                    continue  # removed since the list was made
                raise
            found.append((info, before))
        # Oldest first, so that a replacement finds the container it replaced.
        found.sort(key=lambda pair: docker_time(pair[0].get("Created")))
        for info, before in found:
            container = self._register(info)
            if container is None:
                continue
            state = info.get("State") or {}
            started = docker_time(state.get("StartedAt"))
            finished = docker_time(state.get("FinishedAt"))
            running = bool(state.get("Running"))
            if started:
                self._mark_start(container, started, before, inferred=True)
            if finished and not running and finished >= started:
                code = state.get("ExitCode")
                if state.get("OOMKilled"):
                    self._mark(container, "oom", finished - 1, inferred=True)
                self._mark(container, "exit", finished, exit_code=code, inferred=True)
            self._read(container, self._is_tty(info))
        self._store.mark_removed(present)

    @staticmethod
    def _is_tty(info: dict[str, Any]) -> bool:
        return bool((info.get("Config") or {}).get("Tty"))

    def _register(self, info: dict[str, Any]) -> Container | None:
        """Add or update a container. Returns None when it is to be ignored."""
        docker_id = str(info["Id"])
        labels = (info.get("Config") or {}).get("Labels") or {}
        if str(labels.get(IGNORE_LABEL, "")).lower() in ("true", "1", "yes"):
            return None
        if len(self._hostname) == 12 and docker_id.startswith(self._hostname):
            return None  # logkeep itself
        identity = identify(info)
        container = self._store.add_container(
            docker_id, first_seen=docker_time(info.get("Created")) or time.time_ns(), **identity
        )
        label = Service(0, identity["project"], identity["service"], 0, 0).label
        self._labels[container.service_id] = label
        self._names[container.id] = container.name
        return container

    def _mark_start(
        self, container: Container, ts: int, before: Container | None, *, inferred: bool = False
    ) -> None:
        """Tell a first start, a replacement and a restart apart. ``before`` is the stored state."""
        if self._store.has_started(container.id, ts):
            first = False
        elif before is not None and before.state == "created":
            first = True
        else:
            first = ts - container.first_seen < FIRST_START_WINDOW
        if not first:
            self._mark(container, "restart", ts, inferred=inferred)
            return
        previous = self._store.previous_container(container)
        if previous is None:
            self._mark(container, "start", ts, inferred=inferred)
            return
        image = previous.image
        if previous.image == container.image and previous.image_id != container.image_id:
            image = f"{image} ({previous.image_id.removeprefix('sha256:')[:12]})"
        self._mark(container, "deploy", ts, previous_image=image, inferred=inferred)

    def _mark(self, container: Container, kind: str, ts: int, **details: Any) -> None:
        event = self._store.add_event(container, kind, ts, **details)
        if event is not None:
            self._hub.publish([event])

    # -------------------------------------------------------------- reading

    def _read(self, container: Container, tty: bool) -> None:
        with self._lock:
            if container.docker_id in self._readers:
                self._readers[container.docker_id] = True
                return
            self._readers[container.docker_id] = False
        threading.Thread(
            target=self._read_loop,
            args=(container, tty),
            name=f"logs-{container.name}",
            daemon=True,
        ).start()

    def _read_loop(self, container: Container, tty: bool) -> None:
        docker_id = container.docker_id
        delay = 1.0
        reported: str | None = container.problem
        while not self._stopping.is_set():
            problem: str | None = None
            follow = True  # until Docker says otherwise, so that a failed request is retried
            try:
                follow = bool(self._client.inspect(docker_id)["State"].get("Running"))
                self._read_once(container, tty, follow)
                delay = 1.0
            except DockerError as error:
                if error.status == 404:
                    break
                problem = str(error)
            except StoreError as error:
                problem = str(error)
            except Exception as error:
                problem = f"unexpected {type(error).__name__}: {error}"
            if self._stopping.is_set():
                break
            if problem != reported:
                if problem is not None:
                    self._report(f"{container.name}: {problem}")
                self._note_problem(container, problem)
                reported = problem
            with self._lock:
                again = self._readers[docker_id]
                self._readers[docker_id] = False
                if not again and not follow:
                    del self._readers[docker_id]
                    return
            if not again:
                # The stream of a running container ended, or something failed.
                self._stopping.wait(delay)
                delay = min(delay * 2, RECONNECT_MAX)
        with self._lock:
            self._readers.pop(docker_id, None)

    def _note_problem(self, container: Container, problem: str | None) -> None:
        try:
            self._store.set_problem(container.id, problem)
        except StoreError as error:
            self._report(str(error))

    def _read_once(self, container: Container, tty: bool, follow: bool) -> None:
        """Read from the last stored line on, skipping what is already stored."""
        known = self._store.container(container.docker_id)
        last = known.last_ts if known else 0
        stored: collections.Counter[LogLine] = collections.Counter()
        since = max(last - SECOND, time.time_ns() - self._store.retention)
        if last:
            # Lines still in the queue were read by an earlier stream of this container.
            self._flush()
            stored.update(
                LogLine(line.ts, line.stream, line.text)
                for line in self._store.recent_of_container(
                    container.id, container.service_id, since
                )
            )
        with self._client.logs(container.docker_id, since=since, follow=follow) as stream:
            self._open(stream)
            multiplexed = not tty
            if stream.content_type in (RAW_STREAM, MULTIPLEXED_STREAM) and tty:
                multiplexed = stream.content_type == MULTIPLEXED_STREAM
            decoder = LogDecoder(multiplexed=multiplexed)
            try:
                for data in stream.chunks():
                    self._accept(container, decoder.feed(data), stored)
                self._accept(container, decoder.finish(), stored)
            finally:
                self._done(stream)

    def _flush(self) -> None:
        barrier = threading.Event()
        self._queue.put(barrier)
        while not barrier.wait(0.5):
            if self._stopping.is_set():
                raise DockerError("stopping")

    def _accept(
        self, container: Container, lines: list[LogLine], stored: collections.Counter[LogLine]
    ) -> None:
        for line in lines:
            if stored and stored[line] > 0:
                stored[line] -= 1
                continue
            self._queue.put(
                NewLine(container.service_id, container.id, line.ts, line.stream, line.text)
            )

    # -------------------------------------------------------------- writing

    def _write_loop(self) -> None:
        last_maintain = time.monotonic()
        last_expire = 0.0
        while True:
            batch, barrier = self._batch()
            if batch:
                self._store_batch(batch)
            if barrier is not None:
                barrier.set()
            elif not batch and self._stopping.is_set():
                return
            now = time.monotonic()
            try:
                if now - last_maintain >= MAINTAIN_INTERVAL:
                    last_maintain = now
                    self._store.maintain()
                if not last_expire or now - last_expire >= EXPIRE_INTERVAL:
                    last_expire = now
                    self._store.expire()
            except Exception as error:
                self._report(f"maintenance failed: {error}")

    def _batch(self) -> tuple[list[NewLine], threading.Event | None]:
        batch: list[NewLine] = []
        size = 0
        deadline = time.monotonic() + BATCH_DELAY
        while len(batch) < BATCH_LINES and size < BATCH_CHARS:
            wait = deadline - time.monotonic()
            try:
                line = self._queue.get(timeout=wait) if wait > 0 else self._queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(line, threading.Event):
                return batch, line
            batch.append(line)
            size += len(line.text)
        return batch, None

    def _store_batch(self, batch: list[NewLine]) -> None:
        delay = 1.0
        while True:
            try:
                written = self._store.write(batch)
                break
            except Exception as error:
                # Keep the batch: the disk may have room again later. Readers wait meanwhile.
                self._report(f"cannot store lines: {error}")
                if self._stopping.wait(delay):
                    return
                delay = min(delay * 2, RECONNECT_MAX)
        self._hub.publish(written.lines)
        for line in written.new_errors:
            # A receiver on this host may log the alerts it gets. Alerting on those would never end.
            if line.ts >= self._created and NEW_ERROR not in line.text:
                self._notifier.send(
                    Alert(
                        "new_error",
                        self._labels.get(line.service_id, ""),
                        line.text[:1000],
                        container=self._names.get(line.container_id, ""),
                        ts=line.ts,
                        fingerprint=(errors.fingerprint(line.text) or ("",))[0],
                    )
                )
