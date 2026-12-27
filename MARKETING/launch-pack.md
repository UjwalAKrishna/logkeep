# Launch pack

Post only after the release is public: the image on GHCR, the package on PyPI, the repository visible and the site
deployed. Replace every `[bracketed placeholder]` with your own words, or delete it.

## Product Hunt

**Tagline:** Docker logs that survive redeploys

**Description:**
logkeep is one container that keeps the logs of every service on a Docker host. Search them, follow them live, and see
each deploy, restart, OOM kill and exit marked in between. It can alert you when a service logs an error for the first
time. Open source, no configuration, no account.

**First comment:**

> Hi, I'm the maker of logkeep.
>
> [why you built it: your own experience here]
>
> The problem it addresses: `docker logs` belongs to a container. When Compose replaces the container, the old log is
> deleted, right when you want to compare before and after the deploy.
>
> logkeep reads all containers through the Docker socket and stores lines under the Compose project and service name.
> A new container continues the same log, with a marker that names the old and the new image.
>
> It is deliberately limited: one Docker host, logs only. No metrics, no Kubernetes, no container management, and no
> login, so keep the port on localhost or behind a proxy with authentication. Access to the Docker socket is equivalent
> to root; logkeep sends only GET requests, and the README explains how to enforce that with a socket proxy.
>
> I would like to hear which setups it does not handle well.

**Gallery captions:**

1. One log per service, across container replacements.
2. A deploy marker, and the first error after it.
3. Every distinct error once, with first and last time.
4. Search all services, then open a result in its context.

## Hacker News

**Title:** Show HN: Logkeep - Docker logs that survive redeploys

**First comment:**

> logkeep is a single container for one Docker host. It follows every container's log through the Engine API and keys it
> by Compose project + service, so history continues when a container is replaced.
>
> Implementation: Python standard library only. Lines are stored in SQLite as zlib-compressed chunks with a contentless
> FTS5 index next to them. The index only finds candidate chunks; the lines are then checked one by one, which keeps
> the index small. Data is split into segments, and the oldest segment is dropped when the size cap (2 GB by default)
> or the age limit is reached.
>
> New-error alerts use a fingerprint of the line with numbers, ids, addresses and times removed. It sends one message the
> first time a service logs a given fingerprint, and at most 10 in 5 minutes.
>
> Alternatives exist and may suit you better: Dozzle is a good live viewer, and Loki with Grafana or a hosted service is
> the better choice for several hosts or long queries. logkeep is for one host where you want history without running
> a stack.
>
> Limits: no login, one host, needs the Docker socket, cannot bring back logs deleted before it first ran.

## Reddit

Read each subreddit's rules on self-promotion before posting, and do not post all three on the same day.

### r/selfhosted

Check the subreddit's self-promotion rules first.

**Title:** logkeep: keep Docker logs across redeploys, one container, no configuration

> Compose deletes a container's logs when it replaces the container. logkeep stores them per service instead, so you
> can still read what happened before an update.
>
> - One container and one SQLite file, 2 GB and 30 days at most by default
> - Search, live tail, markers for deploys, restarts, OOM kills and exits
> - Message to ntfy or a webhook when a service logs an error it has never logged before
> - No telemetry, and the UI loads nothing from other servers
>
> It needs the Docker socket, which is equivalent to root on the host. It sends only GET requests, and it works behind a
> filtering socket proxy. There is no login; the documented command publishes it on localhost only.
>
> Source: https://github.com/UjwalAKrishna/logkeep

### r/docker

Check the subreddit's self-promotion rules first.

**Title:** Where container logs go when Compose recreates a container, and one way to keep them

> With the default logging driver, the log file belongs to the container and is removed with it. So after
> `docker compose up -d` with a new image, `docker logs` starts from zero. Options:
>
> 1. A logging driver that ships lines elsewhere (journald, syslog, fluentd and others)
> 2. A collector with a log database, such as Loki
> 3. Something small that reads the Engine API and stores lines per service
>
> I wrote a tool for the third case: https://github.com/UjwalAKrishna/logkeep. It also marks deploys, restarts and OOM
> kills in the log. It is for a single host; for several, the second option is the better one.
>
> [what you use it for, in your own words]

### r/Python

Check the subreddit's self-promotion rules and its required showcase format first.

**Title:** logkeep: a Docker log store with search, using only the standard library

> **What it does:** follows the logs of all containers on a host, stores them compressed in SQLite with full-text search,
> and serves a web UI with live tail and deploy markers.
>
> **Target audience:** people who run Docker Compose on a server or at home.
>
> **Comparison:** Dozzle focuses on live viewing. Loki and similar systems handle many hosts and need more setup.
> logkeep keeps history for one host.
>
> **Implementation notes:** `http.client` over a unix socket for the Engine API, `sqlite3` with FTS5, server-sent events
> from `http.server`, mypy strict, no runtime dependencies. The tests run against a fake Engine API, and CI runs the image
> against a real Docker daemon.
>
> Source: https://github.com/UjwalAKrishna/logkeep

## X

1. `docker compose up -d` replaced the container, and its logs went with it. logkeep keeps them.
   One container, all services, searchable. Open source. #docker #selfhosted
2. Lines are stored per Compose service, not per container. A deploy shows up as a marker in the log, with the old and the
   new image. #devops
3. Restarts, OOM kills and exit codes are marked too, so "it restarted at night" comes with the lines before it.
4. A service logs an error it has never logged before: one message to ntfy or your webhook. Not one per line.
5. What it is not: metrics, Kubernetes, several hosts, container management. One host, logs only.
6. Demo and source:
   https://logkeep.pages.dev
   https://github.com/UjwalAKrishna/logkeep
   #opensource #homelab

## LinkedIn

> When a container is replaced, Docker deletes its logs. For small teams that deploy with Compose, the evidence of what
> went wrong is often gone with the deploy that caused it.
>
> I built logkeep to keep it. It is one container that stores the logs of every service on a Docker host, marks deploys,
> restarts and out-of-memory kills in between, and can send a message when a service logs an error for the first time.
>
> The scope is deliberately small: one host, logs only, one file with a hard size cap. It does not replace a log
> platform for many hosts.
>
> [a short note on your own motivation]
>
> Source and demo: https://github.com/UjwalAKrishna/logkeep
>
> #opensource #docker #devops #selfhosted

## Free directories

Verify before submitting: that the site is still active, accepts this kind of project and is free to list on.

| Directory | Note |
| :-- | :-- |
| AlternativeTo | verify before submitting |
| SaaSHub | verify before submitting |
| LibHunt | verify before submitting |
| selfh.st (newsletter and app directory for self-hosted software) | verify before submitting |
| DevHunt | verify before submitting |
| Uneed | verify before submitting |
| Peerlist Launchpad | verify before submitting |
| Open Hub | verify before submitting |
| Console.dev (newsletter that reviews developer tools) | verify before submitting |

## Awesome lists

Read each list's contribution guide first. Some require a minimum project age or popularity.

| Repository | Section | Note |
| :-- | :-- | :-- |
| `awesome-selfhosted/awesome-selfhosted-data` | Monitoring & Status Pages | verify before submitting; entries are YAML files |
| `awesome-foss/awesome-sysadmin` | Log Management | verify before submitting |
| `veggiemonk/awesome-docker` | choose the section for logging or monitoring | verify before submitting |
| `toolleeo/awesome-cli-apps-in-a-csv` | choose the closest section | verify before submitting; entries go in the CSV data |
