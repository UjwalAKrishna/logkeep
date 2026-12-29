"""The JSON shape of stored objects, shared by the HTTP API and ``--json`` output."""

from __future__ import annotations

from typing import Any

from logkeep import errors
from logkeep.store import Container, ErrorGroup, Event, Line, Service, Store
from logkeep.units import iso


class Names:
    """Labels of services and containers by database id."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._services: dict[int, str] = {}
        self._containers: dict[int, str] = {}

    def service(self, service_id: int) -> str:
        if service_id not in self._services:
            self._services = {item.id: item.label for item in self._store.services()}
        return self._services.get(service_id, "?")

    def container(self, container_id: int) -> str:
        if container_id not in self._containers:
            self._containers = {item.id: item.name for item in self._store.containers()}
        return self._containers.get(container_id, "?")


def line_view(line: Line, names: Names) -> dict[str, Any]:
    return {
        "time": iso(line.ts),
        "cursor": f"{line.ts}.{line.seq}",
        "service": names.service(line.service_id),
        "container": names.container(line.container_id),
        "stream": line.stream,
        "level": errors.level(line.text),
        "text": line.text,
    }


def event_view(event: Event, names: Names) -> dict[str, Any]:
    return {
        "time": iso(event.ts),
        "id": event.id,
        "service": names.service(event.service_id),
        "container": event.container,
        "kind": event.kind,
        "exit_code": event.exit_code,
        "image": event.image,
        "previous_image": event.previous_image,
    }


def error_view(group: ErrorGroup, names: Names) -> dict[str, Any]:
    return {
        "service": names.service(group.service_id),
        "fingerprint": group.fingerprint,
        "sample": group.sample,
        "first_time": iso(group.first_ts),
        "last_time": iso(group.last_ts),
        "count": group.lines,
    }


def service_views(services: list[Service], containers: list[Container]) -> list[dict[str, Any]]:
    result = []
    for service in services:
        own = [item for item in containers if item.service_id == service.id]
        states = {item.state for item in own}
        latest = max(own, key=lambda item: item.first_seen, default=None)
        state = "running" if "running" in states else latest.state if latest else "removed"
        result.append(
            {
                "id": service.id,
                "service": service.label,
                "project": service.project,
                "name": service.name,
                "state": state,
                "last_time": iso(service.last_ts) if service.last_ts else None,
                "containers": [
                    {
                        "name": item.name,
                        "docker_id": item.docker_id[:12],
                        "image": item.image,
                        "state": item.state,
                        "created": iso(item.first_seen),
                        "problem": item.problem,
                    }
                    for item in reversed(own)
                ],
            }
        )
    return result
