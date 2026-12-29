"""SQLite storage: recent lines as rows, older lines in compressed, indexed chunks.

Lines are first written to ``pending``. When a service has enough of them they are packed into a
zlib-compressed chunk. Chunks belong to a segment, and each segment has its own contentless FTS5
table with one entry per chunk. Search asks the index for candidate chunks and then checks every
line in them. Dropping a segment frees its data and its index together, which is what makes the
size cap cheap to enforce.
"""

from __future__ import annotations

import contextlib
import heapq
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import zlib
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from logkeep import errors

SCHEMA_VERSION = 1
DATABASE = "logkeep.db"
SECOND = 10**9
DAY = 86_400 * SECOND
BUCKET = 300 * SECOND  # width of one bar of the volume table

CHUNK_LINES = 1000
CHUNK_BYTES = 256 * 1024
PACK_AFTER = 3600.0  # seconds a line may stay unpacked in a quiet service
SEGMENTS_PER_CAP = 16
MIN_SIZE = 16 * 1024 * 1024
MAX_GROUPS = 5000  # error groups kept per service
SCAN_LIMIT = 400  # chunks unpacked for one page of results
MAX_SEQ = 2**63 - 1

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE services (
    id INTEGER PRIMARY KEY,
    project TEXT NOT NULL,
    name TEXT NOT NULL,
    first_ts INTEGER NOT NULL,
    last_ts INTEGER NOT NULL DEFAULT 0,
    UNIQUE (project, name)
);
CREATE TABLE containers (
    id INTEGER PRIMARY KEY,
    docker_id TEXT NOT NULL UNIQUE,
    service_id INTEGER NOT NULL REFERENCES services (id),
    name TEXT NOT NULL,
    number TEXT NOT NULL,
    image TEXT NOT NULL,
    image_id TEXT NOT NULL,
    state TEXT NOT NULL,
    first_seen INTEGER NOT NULL,
    last_ts INTEGER NOT NULL DEFAULT 0,
    problem TEXT
);
CREATE INDEX containers_service ON containers (service_id);
CREATE TABLE pending (
    seq INTEGER PRIMARY KEY,
    service_id INTEGER NOT NULL,
    container_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    stream INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX pending_service ON pending (service_id, ts);
CREATE TABLE segments (
    id INTEGER PRIMARY KEY,
    day INTEGER NOT NULL,
    bytes INTEGER NOT NULL,
    max_ts INTEGER NOT NULL
);
CREATE TABLE chunks (
    id INTEGER PRIMARY KEY,
    segment_id INTEGER NOT NULL,
    service_id INTEGER NOT NULL,
    min_ts INTEGER NOT NULL,
    max_ts INTEGER NOT NULL,
    lines INTEGER NOT NULL,
    data BLOB NOT NULL
);
CREATE INDEX chunks_service ON chunks (service_id, max_ts, min_ts);
CREATE INDEX chunks_segment ON chunks (segment_id);
CREATE TABLE events (
    id INTEGER PRIMARY KEY,
    service_id INTEGER NOT NULL,
    container_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,
    exit_code INTEGER,
    image TEXT NOT NULL,
    previous_image TEXT,
    inferred INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX events_service ON events (service_id, ts);
CREATE INDEX events_container ON events (container_id, ts);
CREATE TABLE volume (
    service_id INTEGER NOT NULL,
    bucket INTEGER NOT NULL,
    lines INTEGER NOT NULL,
    errors INTEGER NOT NULL,
    PRIMARY KEY (service_id, bucket)
) WITHOUT ROWID;
CREATE TABLE error_groups (
    service_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    sample TEXT NOT NULL,
    first_ts INTEGER NOT NULL,
    last_ts INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (service_id, fingerprint)
) WITHOUT ROWID;
"""


class StoreError(Exception):
    """The database cannot be used."""


class Line(NamedTuple):
    ts: int
    seq: int
    service_id: int
    container_id: int
    stream: str
    text: str


class NewLine(NamedTuple):
    service_id: int
    container_id: int
    ts: int
    stream: str
    text: str


class Cursor(NamedTuple):
    """Position between two lines, ordered by time and then by arrival."""

    ts: int
    seq: int

    def __str__(self) -> str:
        return f"{self.ts}.{self.seq}"

    @classmethod
    def parse(cls, value: str) -> Cursor:
        match = re.fullmatch(r"(\d{1,19})\.(\d{1,19})", value)
        if match is None:
            raise ValueError(f"invalid cursor {value!r}")
        return cls(min(int(match[1]), MAX_SEQ), min(int(match[2]), MAX_SEQ))


class Service(NamedTuple):
    id: int
    project: str
    name: str
    first_ts: int
    last_ts: int

    @property
    def label(self) -> str:
        return f"{self.project}/{self.name}" if self.project else self.name


class Container(NamedTuple):
    id: int
    docker_id: str
    service_id: int
    name: str
    number: str
    image: str
    image_id: str
    state: str
    first_seen: int
    last_ts: int
    problem: str | None


class Event(NamedTuple):
    id: int
    service_id: int
    container_id: int
    container: str
    ts: int
    kind: str
    exit_code: int | None
    image: str
    previous_image: str | None


class ErrorGroup(NamedTuple):
    service_id: int
    fingerprint: str
    sample: str
    first_ts: int
    last_ts: int
    lines: int


class Volume(NamedTuple):
    start: int
    lines: int
    errors: int


@dataclass(frozen=True)
class Page:
    lines: list[Line]
    next: Cursor | None  # where to continue, or None at the end


@dataclass
class Written:
    lines: list[Line] = field(default_factory=list)
    new_errors: list[Line] = field(default_factory=list)


# ---------------------------------------------------------------------------- query syntax


class Query:
    """Words match from the start of a word, all on one line. "Quoted text" and -exclusions."""

    def __init__(self, text: str) -> None:
        self._wanted: list[re.Pattern[str]] = []
        self._unwanted: list[re.Pattern[str]] = []
        tokens: list[str] = []
        for match in re.finditer(r'(-?)(?:"([^"]*)"?|(\S+))', text):
            term = match[2] if match[2] is not None else match[3]
            if not term:
                continue
            # A term that starts with a letter or digit must start a word of the line.
            start = r"(?<![^\W_])" if term[0].isalnum() else ""
            pattern = re.compile(start + re.escape(term), re.IGNORECASE)
            if match[1]:
                self._unwanted.append(pattern)
                continue
            self._wanted.append(pattern)
            tokens += _index_tokens(term)
        # Every index token is searched as a prefix, so the index finds a superset of the matches.
        self.match = " AND ".join(f'"{token}"*' for token in dict.fromkeys(tokens))

    def __call__(self, text: str) -> bool:
        return all(p.search(text) for p in self._wanted) and not any(
            p.search(text) for p in self._unwanted
        )


def _index_tokens(term: str) -> list[str]:
    """Words of a term as the FTS5 tokenizer splits them.

    Python and SQLite can disagree about characters outside ASCII, so words that contain any are
    left to the line check.
    """
    words = re.findall(r"[^\W_]+", term)
    return [word.lower() for word in words if word.isascii()]


# ---------------------------------------------------------------------------- chunks


def pack(lines: Sequence[Line]) -> bytes:
    """Column by column with small differences, which compresses far better than rows."""
    previous_ts = previous_seq = 0
    ts, seq = [], []
    for line in lines:
        ts.append(line.ts - previous_ts)
        seq.append(line.seq - previous_seq)
        previous_ts, previous_seq = line.ts, line.seq
    columns = [
        ts,
        seq,
        [line.container_id for line in lines],
        [int(line.stream == "stderr") for line in lines],
        [line.text for line in lines],
    ]
    return zlib.compress(
        json.dumps(columns, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6
    )


def unpack(service_id: int, data: bytes) -> list[Line]:
    columns = json.loads(zlib.decompress(data))
    ts = seq = 0
    lines = []
    for ts_step, seq_step, container_id, stderr, text in zip(*columns, strict=True):
        ts += ts_step
        seq += seq_step
        lines.append(
            Line(ts, seq, service_id, container_id, "stderr" if stderr else "stdout", text)
        )
    return lines


# ---------------------------------------------------------------------------- store


class Store:
    """One writer, any number of readers. All public methods are safe to call from any thread."""

    def __init__(
        self,
        directory: Path,
        *,
        max_size: int = 2 * 10**9,
        retention: int = 30 * DAY,
        read_only: bool = False,
    ) -> None:
        self.path = directory / DATABASE
        self.max_size = max_size
        self.retention = retention
        self._lock = threading.RLock()
        self._pending: dict[int, list[float]] = {}  # service: [lines, bytes, oldest arrival]
        self._writer: sqlite3.Connection | None = None
        try:
            if read_only:
                if not self.path.exists():
                    raise StoreError(
                        f"no logkeep database in {directory}; run 'logkeep serve' or pass --data"
                    )
                with self._reader() as db:
                    self._check_version(db)
                return
            if max_size < MIN_SIZE:
                raise StoreError(f"the size cap must be at least {MIN_SIZE // 2**20} MiB")
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not self.path.exists():
                os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
            self._writer = self._open_writer()
        except (OSError, sqlite3.Error) as error:
            raise StoreError(f"cannot open {self.path}: {error}") from error

    # -------------------------------------------------------------- connections

    def _open_writer(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        db.execute("PRAGMA auto_vacuum = INCREMENTAL")
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA synchronous = NORMAL")
        # Room for the write-ahead log inside the cap.
        self._page_size = int(db.execute("PRAGMA page_size").fetchone()[0])
        self._wal_room = min(self.max_size // 4, 16 * 2**20)
        if self._check_version(db) == 0:
            db.executescript(f"BEGIN; {SCHEMA} PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;")
            db.execute("INSERT INTO meta VALUES ('created', ?)", (str(time.time_ns()),))
        now = time.monotonic()
        for service_id, count, size in db.execute(
            "SELECT service_id, count(*), sum(length(text)) FROM pending GROUP BY service_id"
        ):
            self._pending[service_id] = [count, size, now]
        self._writer = db
        self._fit(db)
        return db

    def _check_version(self, db: sqlite3.Connection) -> int:
        version = int(db.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise StoreError(f"{self.path} was written by a newer version of logkeep")
        return version

    @contextlib.contextmanager
    def _reader(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            db.execute("PRAGMA query_only = 1")
            db.execute("BEGIN")
            yield db
        except sqlite3.Error as error:
            raise StoreError(f"cannot read {self.path}: {error}") from error
        finally:
            db.close()

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._writer is None:
                raise StoreError("the store is not open for writing")
            self._writer.execute("BEGIN IMMEDIATE")
            try:
                yield self._writer
            except BaseException:
                if self._writer.in_transaction:
                    self._writer.execute("ROLLBACK")
                raise
            self._writer.execute("COMMIT")
            if self._file_size("-wal") > self._wal_room // 4:
                # A reader keeps the log from being reused, so automatic checkpoints are not
                # enough to bound it. This waits for running readers, at most the busy timeout.
                self._writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    def close(self) -> None:
        with self._lock:
            if self._writer is not None:
                self._writer.close()
                self._writer = None

    # -------------------------------------------------------------- metadata

    @property
    def created(self) -> int:
        with self._reader() as db:
            return int(db.execute("SELECT value FROM meta WHERE key = 'created'").fetchone()[0])

    def get_meta(self, key: str) -> str | None:
        with self._reader() as db:
            row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def set_meta(self, key: str, value: str) -> None:
        with self._write() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    # -------------------------------------------------------------- services and containers

    def add_container(
        self,
        docker_id: str,
        *,
        project: str,
        service: str,
        name: str,
        number: str,
        image: str,
        image_id: str,
        state: str,
        first_seen: int,
    ) -> Container:
        with self._write() as db:
            db.execute(
                "INSERT INTO services (project, name, first_ts) VALUES (?, ?, ?)"
                " ON CONFLICT (project, name) DO NOTHING",
                (project, service, first_seen),
            )
            db.execute(
                "INSERT INTO containers (docker_id, service_id, name, number, image, image_id,"
                " state, first_seen) SELECT ?, id, ?, ?, ?, ?, ?, ? FROM services"
                " WHERE project = ? AND name = ?"
                " ON CONFLICT (docker_id) DO UPDATE SET name = excluded.name,"
                " state = excluded.state",
                (docker_id, name, number, image, image_id, state, first_seen, project, service),
            )
            row = db.execute(
                f"SELECT {_CONTAINER} FROM containers WHERE docker_id = ?", (docker_id,)
            ).fetchone()
        return Container(*row)

    def set_state(self, container_id: int, state: str) -> None:
        with self._write() as db:
            db.execute("UPDATE containers SET state = ? WHERE id = ?", (state, container_id))

    def set_problem(self, container_id: int, problem: str | None) -> None:
        with self._write() as db:
            db.execute(
                "UPDATE containers SET problem = ? WHERE id = ? AND problem IS NOT ?",
                (problem, container_id, problem),
            )

    def mark_removed(self, present: Iterable[str]) -> None:
        """Set the state of every container Docker no longer lists."""
        keep = set(present)
        with self._write() as db:
            rows = db.execute("SELECT id, docker_id FROM containers WHERE state != 'removed'")
            gone = [(row[0],) for row in rows if row[1] not in keep]
            db.executemany("UPDATE containers SET state = 'removed' WHERE id = ?", gone)

    def services(self) -> list[Service]:
        with self._reader() as db:
            rows = db.execute(
                "SELECT id, project, name, first_ts, last_ts FROM services ORDER BY project, name"
            )
            return [Service(*row) for row in rows]

    def container(self, docker_id: str) -> Container | None:
        with self._reader() as db:
            row = db.execute(
                f"SELECT {_CONTAINER} FROM containers WHERE docker_id = ?", (docker_id,)
            ).fetchone()
        return Container(*row) if row else None

    def containers(self, service_id: int | None = None) -> list[Container]:
        where, values = ("", ()) if service_id is None else ("WHERE service_id = ?", (service_id,))
        with self._reader() as db:
            rows = db.execute(f"SELECT {_CONTAINER} FROM containers {where} ORDER BY id", values)
            return [Container(*row) for row in rows]

    # -------------------------------------------------------------- events

    def previous_container(self, container: Container) -> Container | None:
        """The container that had this service and replica number before."""
        with self._reader() as db:
            row = db.execute(
                f"SELECT {_CONTAINER} FROM containers WHERE service_id = ? AND number = ?"
                " AND id != ? AND first_seen <= ? ORDER BY first_seen DESC, id DESC LIMIT 1",
                (container.service_id, container.number, container.id, container.first_seen),
            ).fetchone()
        return Container(*row) if row else None

    def has_started(self, container_id: int, before: int) -> bool:
        with self._reader() as db:
            row = db.execute(
                "SELECT 1 FROM events WHERE container_id = ? AND ts < ?"
                " AND kind IN ('start', 'deploy', 'restart') LIMIT 1",
                (container_id, before),
            ).fetchone()
        return row is not None

    def add_event(
        self,
        container: Container,
        kind: str,
        ts: int,
        *,
        exit_code: int | None = None,
        previous_image: str | None = None,
        inferred: bool = False,
    ) -> Event | None:
        """Store a marker once. Returns None when it is already there.

        The same start or exit can be seen twice: in Docker's event stream and in the container's
        own start and finish time, which differ by a few milliseconds. The event wins.
        """
        kinds = (
            ("start", "deploy", "restart") if kind in ("start", "deploy", "restart") else (kind,)
        )
        marks = ", ".join("?" * len(kinds))
        with self._write() as db:
            near = db.execute(
                f"SELECT id, ts, inferred, kind FROM events WHERE container_id = ?"
                f" AND kind IN ({marks}) AND ts BETWEEN ? AND ? ORDER BY abs(ts - ?)",
                (container.id, *kinds, ts - SECOND, ts + SECOND, ts),
            ).fetchall()
            if any(row[1] == ts for row in near) or (inferred and near):
                return None
            for row in near:
                # With another event in between, these are two starts (or two exits) of a container
                # that restarts quickly.
                between = db.execute(
                    f"SELECT 1 FROM events WHERE container_id = ? AND kind NOT IN ('oom', {marks})"
                    " AND ts BETWEEN ? AND ?",
                    (container.id, *kinds, min(ts, row[1]), max(ts, row[1])),
                ).fetchone()
                if row[2] and not between:
                    db.execute("UPDATE events SET ts = ?, inferred = 0 WHERE id = ?", (ts, row[0]))
                    return None
            cursor = db.execute(
                "INSERT INTO events (service_id, container_id, ts, kind, exit_code, image,"
                " previous_image, inferred) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    container.service_id,
                    container.id,
                    ts,
                    kind,
                    exit_code,
                    container.image,
                    previous_image,
                    int(inferred),
                ),
            )
            event_id = int(cursor.lastrowid or 0)
        return Event(
            event_id,
            container.service_id,
            container.id,
            container.name,
            ts,
            kind,
            exit_code,
            container.image,
            previous_image,
        )

    def events(
        self,
        *,
        service_ids: Sequence[int] | None = None,
        since: int = 0,
        until: int = MAX_SEQ,
        limit: int = 1000,
    ) -> list[Event]:
        """The latest matching events, oldest first."""
        scope, values = _scope("e.service_id", service_ids)
        with self._reader() as db:
            rows = db.execute(
                "SELECT e.id, e.service_id, e.container_id, c.name, e.ts, e.kind, e.exit_code,"
                " e.image, e.previous_image FROM events e JOIN containers c ON c.id ="
                f" e.container_id WHERE e.ts BETWEEN ? AND ? {scope}"
                " ORDER BY e.ts DESC, e.id DESC LIMIT ?",
                (max(since, self._cutoff()), until, *values, limit),
            ).fetchall()
        return [Event(*row) for row in reversed(rows)]

    # -------------------------------------------------------------- writing lines

    def write(self, lines: Sequence[NewLine]) -> Written:
        """Store a batch of lines and keep the database within its limits."""
        with self._lock:
            for attempt in range(8):
                try:
                    written = self._insert(lines)
                    break
                except sqlite3.OperationalError as error:
                    self._make_room(error, attempt)
            self.maintain()
        return written

    def _insert(self, lines: Sequence[NewLine]) -> Written:
        written = Written()
        volume: dict[tuple[int, int], list[int]] = {}
        groups: dict[tuple[int, str], list[Line]] = {}
        latest: dict[int, int] = {}
        service_latest: dict[int, int] = {}
        sizes: dict[int, list[int]] = {}
        with self._write() as db:
            # Not taken from `pending` alone: that table is empty after everything was packed.
            seq = int(self._meta(db, "seq", "0"))
            for new in lines:
                seq += 1
                line = Line(new.ts, seq, new.service_id, new.container_id, new.stream, new.text)
                written.lines.append(line)
                latest[line.container_id] = max(latest.get(line.container_id, 0), line.ts)
                service_latest[line.service_id] = max(
                    service_latest.get(line.service_id, 0), line.ts
                )
                size = sizes.setdefault(line.service_id, [0, 0])
                size[0] += 1
                size[1] += len(line.text)
                bucket = volume.setdefault((line.service_id, line.ts // BUCKET), [0, 0])
                bucket[0] += 1
                if errors.level(line.text) == "error":
                    bucket[1] += 1
                    found = errors.fingerprint(line.text)
                    if found is not None:
                        groups.setdefault((line.service_id, found[0]), []).append(line)
            db.executemany(
                "INSERT INTO pending VALUES (?, ?, ?, ?, ?, ?)",
                (
                    (x.seq, x.service_id, x.container_id, x.ts, int(x.stream == "stderr"), x.text)
                    for x in written.lines
                ),
            )
            db.execute("INSERT OR REPLACE INTO meta VALUES ('seq', ?)", (str(seq),))
            db.executemany(
                "UPDATE containers SET last_ts = max(last_ts, ?) WHERE id = ?",
                ((ts, key) for key, ts in latest.items()),
            )
            db.executemany(
                "UPDATE services SET last_ts = max(last_ts, ?1),"
                " first_ts = min(first_ts, ?1) WHERE id = ?2",
                ((ts, key) for key, ts in service_latest.items()),
            )
            db.executemany(
                "INSERT INTO volume VALUES (?, ?, ?, ?) ON CONFLICT DO UPDATE SET"
                " lines = lines + excluded.lines, errors = errors + excluded.errors",
                ((key[0], key[1], n[0], n[1]) for key, n in volume.items()),
            )
            for (service_id, key), members in groups.items():
                if self._count_errors(db, service_id, key, members):
                    written.new_errors.append(members[0])
        now = time.monotonic()
        for service_id, (count, size_) in sizes.items():
            entry = self._pending.setdefault(service_id, [0, 0, now])
            entry[0] += count
            entry[1] += size_
        return written

    @staticmethod
    def _meta(db: sqlite3.Connection, key: str, default: str) -> str:
        row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return default if row is None else str(row[0])

    @staticmethod
    def _count_errors(
        db: sqlite3.Connection, service_id: int, key: str, members: list[Line]
    ) -> bool:
        """Add lines to an error group. Returns True when the group is new."""
        first, last = min(x.ts for x in members), max(x.ts for x in members)
        updated = db.execute(
            "UPDATE error_groups SET count = count + ?, first_ts = min(first_ts, ?),"
            " last_ts = max(last_ts, ?) WHERE service_id = ? AND fingerprint = ?",
            (len(members), first, last, service_id, key),
        )
        if updated.rowcount:
            return False
        db.execute(
            "INSERT INTO error_groups VALUES (?, ?, ?, ?, ?, ?)",
            (
                service_id,
                key,
                members[0].text[: errors.SAMPLE_LENGTH],
                first,
                last,
                len(members),
            ),
        )
        db.execute(
            "DELETE FROM error_groups WHERE service_id = ?1 AND fingerprint IN (SELECT"
            " fingerprint FROM error_groups WHERE service_id = ?1 ORDER BY last_ts DESC"
            " LIMIT -1 OFFSET ?2)",
            (service_id, MAX_GROUPS),
        )
        return True

    # -------------------------------------------------------------- packing, cap and retention

    def maintain(self) -> None:
        """Pack full or old batches, and enforce the size cap. Cheap when there is nothing to do."""
        with self._lock:
            now = time.monotonic()
            for service_id, (count, size, since) in list(self._pending.items()):
                if count >= CHUNK_LINES or size >= CHUNK_BYTES or now - since >= PACK_AFTER:
                    self._pack_service(service_id, everything=now - since >= PACK_AFTER)
            if self._writer is not None:
                self._fit(self._writer)

    def pack_all(self) -> None:
        with self._lock:
            for service_id in list(self._pending):
                self._pack_service(service_id, everything=True)

    def _pack_service(self, service_id: int, *, everything: bool) -> None:
        for attempt in range(8):
            try:
                with self._write() as db:
                    rows = db.execute(
                        "SELECT ts, seq, service_id, container_id, stream, text FROM pending"
                        " WHERE service_id = ? ORDER BY ts, seq",
                        (service_id,),
                    ).fetchall()
                    left = self._pack_rows(db, [_row_line(row) for row in rows], everything)
                break
            except sqlite3.OperationalError as error:
                self._make_room(error, attempt)
                everything = True
        if left:
            self._pending[service_id] = [
                len(left),
                sum(len(line.text) for line in left),
                time.monotonic(),
            ]
        else:
            self._pending.pop(service_id, None)

    def _pack_rows(self, db: sqlite3.Connection, lines: list[Line], everything: bool) -> list[Line]:
        """Write full chunks. Returns the lines that did not fill one."""
        batch: list[Line] = []
        size = 0
        for line in lines:
            # A chunk never crosses midnight, so retention can work on whole segments.
            if batch and (
                len(batch) >= CHUNK_LINES
                or size + len(line.text) > CHUNK_BYTES
                or line.ts // DAY != batch[0].ts // DAY
            ):
                self._add_chunk(db, batch)
                batch, size = [], 0
            batch.append(line)
            size += len(line.text)
        if batch and (everything or len(batch) >= CHUNK_LINES or size >= CHUNK_BYTES):
            self._add_chunk(db, batch)
            batch = []
        return batch

    def _add_chunk(self, db: sqlite3.Connection, lines: list[Line]) -> None:
        data = pack(lines)
        text = "\n".join(line.text for line in lines)
        day = lines[0].ts // DAY
        row = db.execute(
            "SELECT id, bytes FROM segments WHERE day = ? ORDER BY id DESC LIMIT 1", (day,)
        ).fetchone()
        if row is None or row[1] >= self.max_size // SEGMENTS_PER_CAP:
            segment = int(
                db.execute(
                    "INSERT INTO segments (day, bytes, max_ts) VALUES (?, 0, 0)", (day,)
                ).lastrowid
                or 0
            )
            db.execute(
                f"CREATE VIRTUAL TABLE search_{segment} USING fts5"
                " (text, content='', detail=none, tokenize='unicode61 remove_diacritics 0')"
            )
        else:
            segment = int(row[0])
        chunk = db.execute(
            "INSERT INTO chunks (segment_id, service_id, min_ts, max_ts, lines, data)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (segment, lines[0].service_id, lines[0].ts, lines[-1].ts, len(lines), data),
        ).lastrowid
        db.execute(f"INSERT INTO search_{segment} (rowid, text) VALUES (?, ?)", (chunk, text))
        db.execute(
            "UPDATE segments SET bytes = bytes + ?, max_ts = max(max_ts, ?) WHERE id = ?",
            (len(data), lines[-1].ts, segment),
        )
        db.executemany("DELETE FROM pending WHERE seq = ?", ((line.seq,) for line in lines))

    def _pages(self, db: sqlite3.Connection) -> tuple[int, int]:
        total = int(db.execute("PRAGMA page_count").fetchone()[0])
        free = int(db.execute("PRAGMA freelist_count").fetchone()[0])
        return total, free

    def _fit(self, db: sqlite3.Connection) -> None:
        limit = (self.max_size - self._wal_room) // self._page_size
        while True:
            total, free = self._pages(db)
            if total - free <= limit * 0.92 or not self._evict_oldest():
                break
        while total > limit and free:
            # Only after the cap was lowered: give free pages back to the file system, in steps
            # that keep the write-ahead log small. executescript, because execute stops after the
            # first page.
            db.executescript("PRAGMA incremental_vacuum(500)")
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            total, free = self._pages(db)
        db.execute(f"PRAGMA max_page_count = {limit}")

    def _make_room(self, error: sqlite3.OperationalError, attempt: int) -> None:
        """Drop old lines after a write hit the cap. Other failures are raised."""
        disk_full = shutil.disk_usage(self.path.parent).free < 32 * 2**20
        if "full" not in str(error) or disk_full or attempt >= 7 or not self._evict_oldest():
            raise StoreError(f"cannot write {self.path}: {error}") from error

    def _evict_oldest(self) -> bool:
        """Drop the segment with the oldest lines, or the oldest unpacked lines without one."""
        with self._write() as db:
            row = db.execute("SELECT id FROM segments ORDER BY day, id LIMIT 1").fetchone()
            if row is not None:
                self._drop_segment(db, int(row[0]))
                return True
            deleted = db.execute(
                "DELETE FROM pending WHERE seq IN (SELECT seq FROM pending ORDER BY ts LIMIT 5000)"
            ).rowcount
        return deleted > 0

    @staticmethod
    def _drop_segment(db: sqlite3.Connection, segment: int) -> None:
        db.execute(f"DROP TABLE search_{segment}")
        db.execute("DELETE FROM chunks WHERE segment_id = ?", (segment,))
        db.execute("DELETE FROM segments WHERE id = ?", (segment,))

    def _cutoff(self) -> int:
        return time.time_ns() - self.retention

    def expire(self) -> None:
        """Delete everything older than the retention period."""
        cutoff = self._cutoff()
        with self._write() as db:
            for (segment,) in db.execute(
                "SELECT id FROM segments WHERE max_ts < ?", (cutoff,)
            ).fetchall():
                self._drop_segment(db, segment)
            db.execute("DELETE FROM pending WHERE ts < ?", (cutoff,))
            db.execute("DELETE FROM volume WHERE bucket < ?", (cutoff // BUCKET,))
            db.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            db.execute(
                "DELETE FROM containers WHERE state = 'removed' AND max(last_ts, first_seen) < ?1"
                " AND id NOT IN (SELECT container_id FROM events)"
                " AND id NOT IN (SELECT container_id FROM pending)",
                (cutoff - DAY,),
            )
            db.execute(
                "DELETE FROM error_groups WHERE service_id NOT IN"
                " (SELECT service_id FROM containers)"
            )
            db.execute("DELETE FROM services WHERE id NOT IN (SELECT service_id FROM containers)")

    def size(self) -> int:
        """Bytes on disk, including the write-ahead log."""
        return sum(self._file_size(suffix) for suffix in ("", "-wal", "-shm"))

    def _file_size(self, suffix: str) -> int:
        try:
            return os.stat(f"{self.path}{suffix}").st_size
        except FileNotFoundError:
            return 0

    # -------------------------------------------------------------- reading lines

    def lines(
        self,
        *,
        service_ids: Sequence[int] | None = None,
        query: Query | None = None,
        level: str = "",
        since: int = 0,
        until: int = MAX_SEQ,
        before: Cursor | None = None,
        after: Cursor | None = None,
        limit: int = 200,
        scan_limit: int = SCAN_LIMIT,
    ) -> Page:
        """One page of matching lines, always oldest first.

        With ``after`` the page starts right after that position; otherwise it ends right before
        ``before``, or at the latest line. ``next`` continues in the same direction. A page can hold
        fewer lines than ``limit`` and still have a ``next`` when many chunks had to be checked.
        """
        forward = after is not None
        since = max(since, self._cutoff())
        if after is not None:
            since = max(since, after.ts)
        if before is not None:
            until = min(until, before.ts)

        def wanted(line: Line) -> bool:
            position = (line.ts, line.seq)
            return (
                since <= line.ts <= until
                and (before is None or position < before)
                and (after is None or position > after)
                and (query is None or query(line.text))
                and (not level or errors.level(line.text) == level)
            )

        def order(line: Line) -> tuple[int, int, Line]:
            return (line.ts, line.seq, line) if forward else (-line.ts, -line.seq, line)

        found: list[Line] = []
        with self._reader() as db:
            heap = [
                order(line) for line in self._pending_lines(db, service_ids, since, until, wanted)
            ]
            heapq.heapify(heap)
            chunks = self._candidates(db, service_ids, query, since, until, forward)
            for scanned, (edge, chunk_id) in enumerate(chunks):
                # Every line of this chunk and the following ones is on the far side of `edge`.
                while heap and len(found) <= limit:
                    line = heap[0][2]
                    if line.ts >= edge if forward else line.ts <= edge:
                        break
                    found.append(heapq.heappop(heap)[2])
                if len(found) > limit:
                    break
                if scanned >= scan_limit:
                    # `found` holds everything up to `edge`; continue there. Chunks that reach
                    # over the starting point come first and do not move the position.
                    cursor = Cursor(edge - 1, MAX_SEQ) if forward else Cursor(edge + 1, 0)
                    if (after is None or cursor > after) and (before is None or cursor < before):
                        return self._page(found, forward, cursor)
                row = db.execute(
                    "SELECT service_id, data FROM chunks WHERE id = ?", (chunk_id,)
                ).fetchone()
                for line in unpack(row[0], row[1]):
                    if wanted(line):
                        heapq.heappush(heap, order(line))
            while heap and len(found) <= limit:
                found.append(heapq.heappop(heap)[2])
        if len(found) <= limit:
            return self._page(found, forward, None)
        found = found[:limit]
        last = found[-1]
        return self._page(found, forward, Cursor(last.ts, last.seq))

    @staticmethod
    def _page(lines: list[Line], forward: bool, cursor: Cursor | None) -> Page:
        return Page(lines if forward else lines[::-1], cursor)

    @staticmethod
    def _pending_lines(
        db: sqlite3.Connection,
        service_ids: Sequence[int] | None,
        since: int,
        until: int,
        wanted: Callable[[Line], bool],
    ) -> Iterator[Line]:
        scope, values = _scope("service_id", service_ids)
        rows = db.execute(
            "SELECT ts, seq, service_id, container_id, stream, text FROM pending"
            f" WHERE ts BETWEEN ? AND ? {scope}",
            (since, until, *values),
        )
        return (line for line in map(_row_line, rows) if wanted(line))

    @staticmethod
    def _candidates(
        db: sqlite3.Connection,
        service_ids: Sequence[int] | None,
        query: Query | None,
        since: int,
        until: int,
        forward: bool,
    ) -> Iterable[tuple[int, int]]:
        """(nearest time, chunk id) of the chunks that can match, nearest first."""
        scope, values = _scope("c.service_id", service_ids)
        edge = "c.min_ts" if forward else "c.max_ts"
        select = f"SELECT {edge}, c.id FROM chunks c"
        where = f"c.max_ts >= ? AND c.min_ts <= ? {scope}"
        if query is None or not query.match:
            direction = "ASC" if forward else "DESC"
            return db.execute(
                f"{select} WHERE {where} ORDER BY {edge} {direction}", (since, until, *values)
            )
        found: list[tuple[int, int]] = []
        for (segment,) in db.execute(
            "SELECT id FROM segments WHERE max_ts >= ? AND day <= ?", (since, until // DAY)
        ).fetchall():
            found += db.execute(
                f"{select} JOIN search_{segment} s ON s.rowid = c.id"
                f" WHERE search_{segment} MATCH ? AND {where}",
                (query.match, since, until, *values),
            )
        found.sort(reverse=not forward)
        return found

    def lines_after_seq(self, seq: int, limit: int) -> list[Line]:
        """Unpacked lines that arrived after ``seq``, for a live tail that reconnects."""
        with self._reader() as db:
            rows = db.execute(
                "SELECT ts, seq, service_id, container_id, stream, text FROM pending"
                " WHERE seq > ? ORDER BY seq DESC LIMIT ?",
                (seq, limit),
            ).fetchall()
        return [_row_line(row) for row in reversed(rows)]

    def recent_of_container(self, container_id: int, service_id: int, since: int) -> list[Line]:
        """All stored lines of one container from ``since`` on."""
        result = []
        cursor = Cursor(max(since - 1, 0), MAX_SEQ)
        while True:
            page = self.lines(service_ids=[service_id], after=cursor, limit=5000)
            result += [line for line in page.lines if line.container_id == container_id]
            if page.next is None:
                return result
            cursor = page.next

    # -------------------------------------------------------------- aggregates

    def volume(
        self, *, service_ids: Sequence[int] | None, since: int, until: int, step: int
    ) -> list[Volume]:
        """Line and error counts per ``step`` nanoseconds (a multiple of BUCKET)."""
        scope, values = _scope("service_id", service_ids)
        width = max(step // BUCKET, 1)
        with self._reader() as db:
            rows = db.execute(
                "SELECT bucket / ?1, sum(lines), sum(errors) FROM volume"
                f" WHERE bucket BETWEEN ?2 AND ?3 {scope} GROUP BY 1 ORDER BY 1",
                (width, since // BUCKET, until // BUCKET, *values),
            )
            return [Volume(row[0] * width * BUCKET, row[1], row[2]) for row in rows]

    def error_groups(
        self, *, service_ids: Sequence[int] | None = None, limit: int = 100
    ) -> list[ErrorGroup]:
        """Distinct errors, the most recently discovered first."""
        scope, values = _scope("service_id", service_ids)
        with self._reader() as db:
            rows = db.execute(
                "SELECT service_id, fingerprint, sample, first_ts, last_ts, count FROM"
                f" error_groups WHERE 1 {scope} ORDER BY first_ts DESC LIMIT ?",
                (*values, limit),
            )
            return [ErrorGroup(*row) for row in rows]


_CONTAINER = (
    "id, docker_id, service_id, name, number, image, image_id, state, first_seen, last_ts, problem"
)


def _row_line(row: Sequence[int | str]) -> Line:
    ts, seq, service_id, container_id, stderr, text = row
    return Line(
        int(ts),
        int(seq),
        int(service_id),
        int(container_id),
        "stderr" if stderr else "stdout",
        str(text),
    )


def _scope(column: str, service_ids: Sequence[int] | None) -> tuple[str, tuple[int, ...]]:
    if service_ids is None:
        return "", ()
    marks = ", ".join("?" * len(service_ids))
    return f"AND {column} IN ({marks})", tuple(service_ids)
