# logkeep: product specification

## 1. Problem and scope

`docker logs` belongs to a container. `docker compose up` after an image change removes that container and its
logs with it, which is exactly when you want to compare "before" and "after". `logkeep` is one container that
follows every container on the host and stores its logs under a key that does not change on redeploy:
Compose project + service.

One sharp problem: **the logs from before the last deploy are still there, in the same stream, with the deploy marked.**

In scope for v1:

- Collect stdout and stderr of every container through the Docker Engine API (Unix socket or plain TCP).
- Key: Compose project + service from the container labels; the container name for containers without them.
- Compressed storage in one SQLite file with a hard size cap and an age limit.
- Full-text search and live tail.
- Deploy, start, restart, OOM and exit markers, in the log view and on a timeline.
- Backfill of the logs Docker still has, on first start and after downtime.
- One alert the first time an error appears that this service has never logged, to a webhook or an ntfy topic.
- Web UI served by the same process. No configuration required.

Out of scope: metrics, traces, container management (start, stop, exec), Kubernetes, Swarm-specific grouping,
several hosts in one instance, user accounts, TLS to the Docker API, log shipping to other systems.

## 2. Stack

- Python `>=3.10`, **standard library only** (`sqlite3` with FTS5, `http.server`, `http.client`, `zlib`,
  `threading`, `argparse`). No runtime dependencies.
- UI: plain HTML, CSS and JavaScript shipped inside the package. No build step, no external requests.
- Packaging: `hatchling`, `src/` layout, console script `logkeep`.
- Dev extras: `ruff` (lint, format), `mypy` (strict typing), `pytest` (tests), `build` (sdist and wheel).
- Checks: `ruff check .`, `ruff format --check .`, `mypy src`, `pytest`, `python -m build`.

## 3. CLI

| Command | Meaning |
| :-- | :-- |
| `serve` | Collect logs and serve the UI. The default when no command is given. |
| `services [--json]` | Stored services with state, containers and last line time. |
| `logs SERVICE [-n 100] [--since T] [--until T] [-f] [--json]` | Print lines and markers, oldest first. |
| `search QUERY [--service S] [-n 100] [--since T] [--until T] [--json]` | Full-text search, oldest first. |
| `events [--service S] [-n 100] [--json]` | Deploy, start, restart, OOM and exit markers. |
| `errors [--service S] [-n 100] [--json]` | Distinct errors with first and last time and count. |
| `test-alert` | Send a test message to the configured webhook and ntfy topic. |

Global: `--data DIR` (`LOGKEEP_DATA`, default `~/.logkeep`; `/data` in the image), `--version`.

`serve` options, each with an environment variable:

| Option | Variable | Default |
| :-- | :-- | :-- |
| `--host` | `LOGKEEP_HOST` | `127.0.0.1` (`0.0.0.0` in the image) |
| `--port` | `LOGKEEP_PORT` | `8377` |
| `--docker` | `DOCKER_HOST` | `unix:///var/run/docker.sock` |
| `--max-size` | `LOGKEEP_MAX_SIZE` | `2GB` |
| `--retention` | `LOGKEEP_RETENTION` | `30d` |
| `--webhook` | `LOGKEEP_WEBHOOK_URL` | none |
| `--ntfy` | `LOGKEEP_NTFY_URL` | none (`LOGKEEP_NTFY_TOKEN` for access tokens) |
| `--allow-host` | `LOGKEEP_ALLOWED_HOSTS` | none |

`T` is an age (`30m`, `6h`, `7d`) or an ISO 8601 time. `SERVICE` is `project/service`, or `service` when that is unique.

`--json` prints one JSON object per line for `logs`, `search`, `events`, `errors` and `services`.

Exit codes: `0` success; `1` nothing matched; `2` usage or runtime error, or an alert that could not be delivered.

## 4. Behaviour

### Collection
- Only `GET` requests are sent to the Docker API.
- On connect: replay the events the daemon still holds since the last one seen, list all containers, add markers
  that are missing by comparing each container's start and finish time, then follow every running container and
  read stopped ones once. Reconnect with backoff when the daemon goes away.
- Reading resumes one second before the last stored line of that container and drops lines already stored, so a
  restart of logkeep neither loses nor repeats lines that Docker still has.
- Backfill reads at most the retention period.
- Messages Docker split at 16 KB are joined again. Lines are cut at 64 KB. Terminal escape sequences are removed.
- A container labelled `logkeep.ignore=true` is skipped, and so is logkeep's own container.

### Markers
`deploy`: a new container replaced an earlier one of the same service and replica number (with old and new image).
`start`: first container of a service or replica. `restart`: the same container started again. `oom`: Docker
reported an out-of-memory kill. `exit`: with the exit code.

### Storage
- New lines are written to a table at once, then packed into zlib-compressed chunks of at most 1000 lines.
- Chunks belong to a segment (one UTC day, or 1/16 of the size cap if that is reached first). Each segment has its
  own contentless FTS5 index over its chunks. Search finds chunks in the index and checks each line in them.
- The size cap covers the database file and its write-ahead log. The oldest segment is dropped as a whole to stay
  under it. SQLite's `max_page_count` is set as a backstop.
- Lines older than the retention period are never returned and are deleted within a day.
- The data directory is created with owner-only permissions where the platform supports them.

### Search
Words are matched from their start, case-insensitively, and all must be on the same line. `"quoted text"` matches
as written. `-word` excludes lines.

### New-error alerts
- A line is an error when its level field (JSON or logfmt) or level word says so, or it begins like an exception.
- Errors are grouped per service after replacing numbers, ids, addresses and timestamps.
- Errors logged before logkeep first ran are recorded silently. After that the first line of each new group sends one alert.
- At most 10 alerts in 5 minutes; the rest are counted and reported in one message afterwards. Three attempts per message.

### HTTP
- `GET` only. JSON API under `/api/`, live tail as server-sent events, static UI files.
- Requests whose `Host` is a public domain name are refused unless allowed, to block DNS rebinding. No authentication.

## 5. Layout

```
src/logkeep/cli.py         arguments, output, exit codes
src/logkeep/docker.py      Engine API client, log stream decoding
src/logkeep/collector.py   event watcher, container readers, writer
src/logkeep/store.py       SQLite schema, chunks, search, cap and retention
src/logkeep/errors.py      error detection and grouping
src/logkeep/alerts.py      webhook and ntfy delivery
src/logkeep/server.py      HTTP API, live tail
src/logkeep/web/           UI
tests/                     unit tests and tests against a fake Docker Engine API server
tests/smoke/               CI: the image against real containers
```

## 6. Test plan

- Unit: stream decoding, timestamps, search syntax, error detection and grouping, size and duration parsing.
- Store: paging, search against a brute-force reference, cap under sustained writes, retention, reopening.
- Integration against a fake Engine API over TCP (and a Unix socket where available): backfill, recreate, restart, OOM,
  daemon restart, resume without loss or duplicates, unreadable log driver, alerts, live tail, HTTP limits.
- CI on Linux builds the image and runs it with real containers: collect, redeploy with Compose, search, OOM and exit
  markers, alert to a local receiver, restart of logkeep.

## 7. Release channels

GHCR image (`ghcr.io/ujwalakrishna/logkeep`, amd64 and arm64), PyPI (`logkeep`), GitHub Releases. All from
`release.yml` on a `v*` tag. Website: `website/`, Cloudflare Pages project `logkeep`.
