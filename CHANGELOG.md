# Changelog

All notable changes to this project are documented here. The format follows Keep a Changelog and the project uses Semantic Versioning.

## [1.0.0] - 2026-12-29

Initial release.

### Added

- Collection of all container logs through the Docker Engine API, stored per Compose project and service
- Deploy, start, restart, out-of-memory and exit markers
- Compressed SQLite storage with a hard size cap, retention and full-text search
- Backfill on first start and catch-up after downtime
- Alerts for errors a service has not logged before, to a webhook or an ntfy topic
- Web UI with timeline, search and live tail
- `services`, `logs`, `search`, `events`, `errors` and `test-alert` commands with `--json` output
- Container image for amd64 and arm64
