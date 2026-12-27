from __future__ import annotations

import os
import random
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

from logkeep import store as store_module
from logkeep.store import (
    DAY,
    SECOND,
    Container,
    Cursor,
    Line,
    NewLine,
    Query,
    Store,
    StoreError,
    pack,
    unpack,
)

NOW = time.time_ns()
WORDS = [
    "request",
    "timeout",
    "refused",
    "payment",
    "order",
    "user",
    "café",
    "Naïve",
    "db-1",
    "user_id=42",
    "ok",
    "retry",
]


def add(store: Store, service: str = "web", number: str = "1", docker_id: str = "") -> Container:
    return store.add_container(
        docker_id or f"{service}-{number}",
        project="shop",
        service=service,
        name=f"shop-{service}-{number}",
        number=number,
        image="web:1",
        image_id="sha256:1",
        state="running",
        first_seen=NOW - DAY,
    )


def line(container: Container, ts: int, text: str) -> NewLine:
    return NewLine(container.service_id, container.id, ts, "stdout", text)


def read_all(store: Store, *, forward: bool, limit: int = 7, **filters: object) -> list[Line]:
    """Every matching line through paging, in time order."""
    result: list[Line] = []
    cursor: Cursor | None = Cursor(0, 0) if forward else None
    while True:
        step = {"after": cursor} if forward else {"before": cursor}
        page = store.lines(limit=limit, **step, **filters)  # type: ignore[arg-type]
        assert len(page.lines) <= limit
        result = result + page.lines if forward else page.lines + result
        if page.next is None:
            return result
        cursor = page.next


@pytest.fixture
def filled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Store, list[Line]]:
    """Chunks that overlap in time, several segments, and unpacked lines."""
    monkeypatch.setattr(store_module, "CHUNK_LINES", 20)
    chance = random.Random(7)
    store = Store(tmp_path)
    containers = [add(store, "web"), add(store, "web", "2"), add(store, "api")]
    expected: list[Line] = []
    for _ in range(60):
        base = NOW - chance.randrange(3 * DAY)
        batch = [
            line(
                chance.choice(containers),
                base + chance.randrange(5) * SECOND,  # many equal timestamps
                " ".join(chance.choices(WORDS, k=4)),
            )
            for _ in range(chance.randrange(1, 25))
        ]
        expected += store.write(batch).lines
    assert store._pending, "some lines must still be unpacked"
    with store._reader() as db:
        assert db.execute("SELECT count(*) FROM segments").fetchone()[0] >= 3
    return store, sorted(expected)


def test_pack_round_trip() -> None:
    lines = [Line(5, 9, 3, 1, "stdout", "a\tb"), Line(4, 2, 3, 2, "stderr", "é \u2028 ✓")]
    assert unpack(3, pack(lines)) == lines


@pytest.mark.parametrize("forward", [True, False])
@pytest.mark.parametrize(
    "text",
    ["", "timeout", "TIME", "user_id=42", '"timeout refused"', "ok -retry", "caf", "café",
     "naïve payment", "id", "-timeout", "42", "db-1", "=42", "absent", "meout"],
)  # fmt: skip
def test_search_and_paging_match_a_plain_scan(
    filled: tuple[Store, list[Line]], text: str, forward: bool
) -> None:
    store, expected = filled
    query = Query(text) if text else None
    wanted = [item for item in expected if query is None or query(item.text)]
    assert read_all(store, forward=forward, query=query) == wanted
    if text in ("absent", "meout"):
        assert not wanted
    else:
        assert wanted


@pytest.mark.parametrize("forward", [True, False])
def test_filters_and_scan_limit(filled: tuple[Store, list[Line]], forward: bool) -> None:
    store, expected = filled
    api = next(s.id for s in store.services() if s.name == "api")
    since, until = NOW - 2 * DAY, NOW - DAY
    wanted = [x for x in expected if x.service_id == api and since <= x.ts <= until]
    assert wanted
    found = read_all(
        store, forward=forward, service_ids=[api], since=since, until=until, scan_limit=1
    )
    assert found == wanted


def test_query_syntax() -> None:
    assert Query('"connection refused" -probe')("ERROR Connection refused by db")
    assert not Query('"connection refused" -probe')("probe: connection refused")
    assert not Query("out")("timeout")
    assert Query("[error]")("x [error] y")
    assert Query('a"b')('xx a"b')
    # FTS5 operators are plain words.
    assert Query("NOT AND OR").match == '"not"* AND "and"* AND "or"*'


def test_reopening_keeps_everything(filled: tuple[Store, list[Line]], tmp_path: Path) -> None:
    store, expected = filled
    store.close()
    again = Store(tmp_path)
    more = again.write([line(again.containers()[0], NOW, "after reopening")]).lines
    assert more[0].seq == max(item.seq for item in expected) + 1
    again.pack_all()
    assert not again._pending
    assert sorted(read_all(again, forward=True, limit=1000)) == sorted(expected + more)
    again.close()


def test_size_cap_holds_while_writing_and_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cap = store_module.MIN_SIZE
    store = Store(tmp_path, max_size=cap)
    container = add(store)
    chance = random.Random(3)
    stop = threading.Event()
    failures: list[BaseException] = []

    def read() -> None:
        while not stop.is_set():
            try:
                store.lines(query=Query("needle"), limit=50)
            except BaseException as error:
                failures.append(error)
                return

    reader = threading.Thread(target=read)
    reader.start()
    largest = 0
    total = 0
    # Random hexadecimal text compresses to about half, so this is several times the cap.
    for batch in range(150):
        rows = [
            line(container, NOW + batch * SECOND + i, f"needle {chance.randbytes(500).hex()}")
            for i in range(500)
        ]
        total += sum(len(row.text) for row in rows)
        store.write(rows)
        largest = max(largest, store.size())
    stop.set()
    reader.join()
    assert not failures
    assert total > 4 * cap
    assert largest <= cap
    lines = store.lines(limit=1000).lines
    assert lines[-1].ts == NOW + 149 * SECOND + 499, "the newest lines are kept"
    kept = len(read_all(store, forward=True, limit=1000))
    assert kept > 5000
    store.close()


def test_lowering_the_cap_shrinks_the_file(tmp_path: Path) -> None:
    chance = random.Random(5)
    store = Store(tmp_path, max_size=10**9)
    container = add(store)
    for day in range(40):
        store.write(
            [
                line(container, NOW - day * DAY // 2 + i, chance.randbytes(500).hex())
                for i in range(1000)
            ]
        )
    assert store.size() > store_module.MIN_SIZE
    store.close()
    smaller = Store(tmp_path, max_size=store_module.MIN_SIZE)
    assert smaller.size() <= store_module.MIN_SIZE
    assert smaller.lines(limit=1).lines[0].ts == NOW + 999
    smaller.close()


def test_full_disk_does_not_delete_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(tmp_path)
    container = add(store)
    store.write([line(container, NOW, "kept")])
    store.pack_all()

    def fail(_: object) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    usage = type("Usage", (), {"free": 0})
    monkeypatch.setattr(store, "_insert", fail)
    monkeypatch.setattr(store_module.shutil, "disk_usage", lambda _: usage)
    with pytest.raises(StoreError, match="disk is full"):
        store.write([line(container, NOW, "lost")])
    assert [item.text for item in store.lines().lines] == ["kept"]
    store.close()


def test_retention(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(tmp_path, retention=5 * DAY)
    old, new = add(store, "old"), add(store, "new")
    store.write([line(old, NOW - 9 * DAY, "ERROR expired"), line(new, NOW, "fresh")])
    store.write([line(new, NOW - 9 * DAY, "expired too")])
    store.add_event(old, "start", NOW - 9 * DAY)
    store.pack_all()
    assert [item.text for item in store.lines().lines] == ["fresh"], "hidden before deletion"
    store.mark_removed(["new-1"])
    with store._write() as db:
        db.execute("UPDATE containers SET first_seen = ? WHERE id = ?", (NOW - 9 * DAY, old.id))
    store.expire()
    with store._reader() as db:
        assert db.execute("SELECT count(*) FROM chunks").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM segments").fetchone()[0] == 1
    assert [service.name for service in store.services()] == ["new"]
    assert store.error_groups() == []
    store.close()


def test_new_errors_are_reported_once(tmp_path: Path) -> None:
    store = Store(tmp_path)
    web, api = add(store, "web"), add(store, "api")
    first = store.write(
        [line(web, NOW, "ERROR job 1 failed"), line(web, NOW + 1, "ERROR job 2 failed")]
    )
    assert [item.text for item in first.new_errors] == ["ERROR job 1 failed"]
    assert store.write([line(web, NOW + 2, "ERROR job 3 failed")]).new_errors == []
    assert len(store.write([line(api, NOW + 3, "ERROR job 4 failed")]).new_errors) == 1
    group = next(g for g in store.error_groups() if g.service_id == web.service_id)
    assert (group.lines, group.first_ts, group.last_ts) == (3, NOW, NOW + 2)
    store.close()


def test_volume(tmp_path: Path) -> None:
    store = Store(tmp_path)
    web = add(store)
    start = NOW // (600 * SECOND) * 600 * SECOND
    store.write([line(web, start + 1, "a"), line(web, start + 301 * SECOND, "ERROR b")])
    store.write([line(web, start + 2, "c")])
    fine = store.volume(service_ids=None, since=start, until=start + DAY, step=300 * SECOND)
    assert fine == [(start, 2, 0), (start + 300 * SECOND, 1, 1)]
    coarse = store.volume(
        service_ids=[web.service_id], since=start, until=start + DAY, step=600 * SECOND
    )
    assert coarse == [(start, 3, 1)]
    store.close()


def test_the_same_event_is_stored_once(tmp_path: Path) -> None:
    store = Store(tmp_path)
    web = add(store)
    assert store.add_event(web, "start", NOW, inferred=True) is not None
    assert store.add_event(web, "start", NOW - 5) is None, "the event corrects the inferred time"
    assert store.add_event(web, "start", NOW - 5) is None
    assert store.add_event(web, "restart", NOW + 10**8) is not None, "a fast crash loop"
    assert store.add_event(web, "restart", NOW + 10**8 + 3, inferred=True) is None
    assert [event.ts for event in store.events()] == [NOW - 5, NOW + 10**8]
    api = add(store, "api")
    store.add_event(api, "start", NOW, inferred=True)
    store.add_event(api, "exit", NOW + 10)
    assert store.add_event(api, "restart", NOW + 20) is not None, "not the inferred start"
    store.close()


def test_newer_schema_is_refused(tmp_path: Path) -> None:
    Store(tmp_path).close()
    db = sqlite3.connect(tmp_path / "logkeep.db")
    db.execute("PRAGMA user_version = 99")
    db.close()
    with pytest.raises(StoreError, match="newer version"):
        Store(tmp_path)


def test_read_only_needs_a_database(tmp_path: Path) -> None:
    with pytest.raises(StoreError, match="no logkeep database"):
        Store(tmp_path / "missing", read_only=True)
    assert not (tmp_path / "missing").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no POSIX file modes")
def test_files_are_private(tmp_path: Path) -> None:
    Store(tmp_path / "data").close()
    assert os.stat(tmp_path / "data").st_mode & 0o077 == 0
    assert os.stat(tmp_path / "data" / "logkeep.db").st_mode & 0o077 == 0


def test_invalid_cursor() -> None:
    for text in ("", "1", "a.b", "1.2.3", "-1.0", "9" * 20 + ".1"):
        with pytest.raises(ValueError):
            Cursor.parse(text)
