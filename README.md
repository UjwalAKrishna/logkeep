<p>
  <img src="https://github.com/UjwalAKrishna/logkeep/raw/main/assets/logo.svg" alt="logkeep" width="330" height="64">
</p>

# logkeep

Docker logs that survive redeploys. One container keeps the logs of every service on the host, searchable, with each
deploy, restart, OOM kill and exit marked in between.

[![CI](https://github.com/UjwalAKrishna/logkeep/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/UjwalAKrishna/logkeep/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/logkeep)](https://pypi.org/project/logkeep/)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue)](https://github.com/UjwalAKrishna/logkeep/blob/main/LICENSE)

```sh
docker run -d --name logkeep -p 127.0.0.1:8377:8377 -v /var/run/docker.sock:/var/run/docker.sock:ro -v logkeep:/data ghcr.io/ujwalakrishna/logkeep:1
```

[![logkeep showing the log of a service across a deploy](https://github.com/UjwalAKrishna/logkeep/raw/main/assets/demo.gif)](https://github.com/UjwalAKrishna/logkeep/blob/main/assets/demo.mp4)

Social preview image: [assets/og-preview.png](assets/og-preview.png)

`docker logs` belongs to a container. When `docker compose up` replaces that container, its logs are deleted with it,
which is when you want to compare before and after. logkeep stores lines under the Compose project and service name
instead, so the history of `shop/web` goes on through any number of redeploys.

## Quick start

1. Run the command above, or download [compose.yml](https://github.com/UjwalAKrishna/logkeep/blob/main/compose.yml) and run `docker compose up -d`.
2. Open <http://localhost:8377>. Lines that Docker still has for existing containers are imported first.
3. Redeploy something: `docker compose up -d --force-recreate` in one of your projects. The old lines stay, and a
   marker shows where the new container took over.

There is nothing to configure per container. On another machine, reach the UI through an SSH tunnel:
`ssh -L 8377:localhost:8377 your-server`.

## What it does

- **History per service.** The key is Compose project + service. Containers without Compose labels use their name.
- **Markers.** Deploys (with old and new image), restarts, out-of-memory kills and exit codes, in the log and on the
  timeline.
- **Search.** Words match from their start, all on one line: `timeout user_id=42`. `"exact text"` matches as written,
  `-healthcheck` excludes. Select a result's time to see the lines around it.
- **Live tail**, also while a search is active.
- **New-error alerts.** One message the first time a service logs an error it has never logged before. Errors that
  differ only in numbers, ids, addresses and times count as the same.
- **Bounded storage.** Compressed, in one SQLite file. The oldest lines go when the size cap (2 GB) or the age limit
  (30 days) is reached.
- **Catches up.** Lines written while logkeep was stopped are read when it starts again, without duplicates.

## Alerts

Set one or both. A webhook gets JSON that Slack, Mattermost and Discord also accept; ntfy gets a plain message.

```sh
docker run ... -e LOGKEEP_WEBHOOK_URL=https://hooks.example.com/... -e LOGKEEP_NTFY_URL=https://ntfy.sh/my-topic ghcr.io/ujwalakrishna/logkeep:1
docker exec logkeep logkeep test-alert
```

```json
{
  "version": 1,
  "type": "new_error",
  "service": "shop/web",
  "container": "shop-web-1",
  "time": "2026-12-27T17:02:01.907000+00:00",
  "message": "TypeError: Cannot read properties of undefined (reading 'total')",
  "fingerprint": "d34a3300c9b6fd8f",
  "count": 1,
  "text": "New error in shop/web: TypeError: ...",
  "content": "New error in shop/web: TypeError: ..."
}
```

At most 10 messages are sent in 5 minutes; further new errors are counted and reported in one message afterwards.
Errors that were logged before logkeep first ran do not send alerts. Neither do lines that quote an
alert, so a receiver on the same host may log what it gets. A line counts as an error when its level says so
(JSON, logfmt or a level word near the start) or when it begins like an exception.

## Settings

Everything is optional.

| Variable | Option of `serve` | Default | Meaning |
| :-- | :-- | :-- | :-- |
| `LOGKEEP_MAX_SIZE` | `--max-size` | `2GB` | Hard cap for the database, at least `17MB` |
| `LOGKEEP_RETENTION` | `--retention` | `30d` | Delete lines older than this |
| `LOGKEEP_WEBHOOK_URL` | `--webhook` | | Alert webhook |
| `LOGKEEP_NTFY_URL` | `--ntfy` | | ntfy topic address |
| `LOGKEEP_NTFY_TOKEN` | | | ntfy access token |
| `LOGKEEP_ALLOWED_HOSTS` | `--allow-host` | | Public host names the UI is reached by, separated by commas |
| `LOGKEEP_HOST` | `--host` | `127.0.0.1`, in the image `0.0.0.0` | Listen address |
| `LOGKEEP_PORT` | `--port` | `8377` | Listen port |
| `LOGKEEP_DATA` | `--data` | `~/.logkeep`, in the image `/data` | Data directory |
| `DOCKER_HOST` | `--docker` | `unix:///var/run/docker.sock` | `unix:///path` or `tcp://host:port` |

To leave a container out, give it the label `logkeep.ignore=true`.

## Command line

The same data in the terminal, for example `docker exec logkeep logkeep search timeout --since 6h`:

| Command | Meaning |
| :-- | :-- |
| `serve` | Collect logs and serve the UI. The default. |
| `services` | Stored services, their state and last line. |
| `logs SERVICE [-n 100] [--since T] [--until T] [-f]` | Lines and markers of a service. |
| `search QUERY [--service S] [-n 100] [--since T] [--until T]` | Search. |
| `events [--service S]` | Deploys, restarts, OOM kills and exits. |
| `errors [--service S]` | Distinct errors with first and last time and count. |
| `test-alert` | Send a test alert. |

`T` is an age (`30m`, `6h`, `7d`) or a time (`2026-01-31T18:00:00Z`). The reading commands take `--json` and then print
one JSON object per line. Exit codes: `0` success, `1` nothing found, `2` error.

Without Docker: `uvx logkeep` or `pip install logkeep` (Python 3.10 or newer, no other dependencies). On Windows this
needs a `tcp://` address, because Python there cannot open Docker's named pipe; use the container instead.

## HTTP API

`GET` only: `/api/logs`, `/api/tail` (server-sent events), `/api/events`, `/api/errors`, `/api/services`,
`/api/volume`, `/api/status`, `/api/health`. `/api/logs` takes `service` (repeatable), `q`, `level=error`, `since`,
`until`, `before`, `after` and `limit`, and returns `next`, the cursor of the following page.

## Security

- Access to the Docker socket is equivalent to root on the host, and `:ro` does not change that: it protects the socket
  file, not the API. logkeep sends only `GET` requests. To enforce that, put a filtering socket proxy in between and
  set `DOCKER_HOST=tcp://proxy:2375`; logkeep needs the version, events and container read endpoints.
- The UI has no login. The commands here publish it on `127.0.0.1` only. For access from elsewhere use an SSH tunnel or
  a reverse proxy with authentication, and name its host in `LOGKEEP_ALLOWED_HOSTS`.
- Stored lines are compressed, not encrypted.

## Limits

- Lines that Docker has already deleted cannot be recovered. History starts with what exists at the first start.
- A container that is removed within moments of starting (`docker run --rm`) can be gone before its log is read.
- While logkeep is stopped, the lines of containers that are removed in that time are lost. Docker keeps only a
  limited number of past events, so some markers from that time can be missing or approximate.
- Logging drivers that Docker cannot read back (for example `none`) cannot be collected. The service list says so.
- The size cap is shared: a very noisy service shortens the history of the others.
- Lines are cut at 64 KB. Terminal colours are removed. Search does not find text in the middle of a word.
- One Docker host per instance, no TLS for `tcp://`, no Kubernetes, no metrics, no container management.

## How it is tested

The test suite runs logkeep against a fake Docker Engine API (`tests/fake_docker.py`) on Linux, macOS and Windows. CI
also builds the image and runs it against the real Docker daemon of the runner: backfill, a Compose redeploy, a restart,
an OOM kill, alerts, search, downtime and shutdown (`tests/smoke/smoke.py`). Podman, rootless Docker, Docker Desktop and
the arm64 image are not part of the tests.

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](https://github.com/UjwalAKrishna/logkeep/blob/main/CONTRIBUTING.md) and the
[code of conduct](https://github.com/UjwalAKrishna/logkeep/blob/main/CODE_OF_CONDUCT.md). Report security problems as described in [SECURITY.md](https://github.com/UjwalAKrishna/logkeep/blob/main/SECURITY.md).

## Licence

[MIT](https://github.com/UjwalAKrishna/logkeep/blob/main/LICENSE)
