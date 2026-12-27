from __future__ import annotations

import struct

import pytest
from fake_docker import FakeDocker

from logkeep.docker import (
    MAX_LINE,
    DockerClient,
    DockerError,
    LogDecoder,
    clean,
    format_since,
    json_objects,
    parse_timestamp,
)

T = b"2026-01-02T03:04:05.000000006Z "
NS = 1767323045 * 10**9 + 6


def frame(payload: bytes, stream: int = 1) -> bytes:
    return struct.pack(">BxxxI", stream, len(payload)) + payload


def test_frames_split_at_every_position() -> None:
    data = frame(T + b"one\n") + frame(T + b"two\n", 2) + frame(T + b"\n")
    for cut in range(len(data)):
        decoder = LogDecoder(multiplexed=True)
        lines = decoder.feed(data[:cut]) + decoder.feed(data[cut:]) + decoder.finish()
        assert lines == [(NS, "stdout", "one"), (NS, "stderr", "two"), (NS, "stdout", "")]


def test_partial_messages_are_joined_per_stream() -> None:
    decoder = LogDecoder(multiplexed=True)
    lines = decoder.feed(
        frame(T + b"a" * 5) + frame(T + b"err\n", 2) + frame(T + b"b" * 5) + frame(T + b"c\n")
    )
    assert [line.text for line in lines] == ["err", "aaaaabbbbbc"]


def test_message_without_newline_is_kept_at_the_end() -> None:
    decoder = LogDecoder(multiplexed=True)
    assert decoder.feed(frame(T + b"last words")) == []
    assert decoder.finish() == [(NS, "stdout", "last words")]
    raw = LogDecoder(multiplexed=False)
    assert raw.feed(T + b"last words") == []
    assert raw.finish() == [(NS, "stdout", "last words")]


def test_raw_stream_of_a_terminal() -> None:
    decoder = LogDecoder(multiplexed=False)
    lines = decoder.feed(T + b"\x1b[31mred\x1b[0m text\r\n" + T + b"two\r\n")
    assert [line.text for line in lines] == ["red text", "two"]


def test_long_lines_are_cut() -> None:
    decoder = LogDecoder(multiplexed=True)
    decoder.feed(frame(T + b"x" * MAX_LINE))
    (line,) = decoder.feed(frame(T + b"y" * 10 + b"\n"))
    assert line.text == "x" * MAX_LINE + " [10 bytes cut]"


def test_unframed_data_is_rejected() -> None:
    with pytest.raises(DockerError, match="expected format"):
        LogDecoder(multiplexed=True).feed(b"plain text, not a frame\n")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (b"2026-01-02T03:04:05Z x", NS - 6),
        (b"2026-01-02T03:04:05.5Z x", NS - 6 + 5 * 10**8),
        (b"2026-01-02T05:04:05+02:00 x", NS - 6),
        (b"2026-01-02T01:34:05-01:30 x", NS - 6),
        (b"0001-01-01T00:00:00Z", None),
        (b"hello", None),
        (b"2026-13-02T03:04:05Z x", None),
    ],
)
def test_parse_timestamp(text: bytes, expected: int | None) -> None:
    parsed = parse_timestamp(text)
    assert (parsed[0] if parsed else None) == expected


def test_clean() -> None:
    assert clean(b"\x1b]0;title\x07a\x00b\tc\xff") == "ab\tc\ufffd"
    assert clean("naïve ✓".encode()) == "naïve ✓"


def test_format_since() -> None:
    assert format_since(NS) == "1767323045.000000006"
    assert format_since(-5) == "0.000000000"


def test_events_split_over_chunks() -> None:
    assert list(json_objects(iter([b'{"a":1}\n{"b', b'":2}\n', b'{"c":3}']))) == [
        {"a": 1},
        {"b": 2},
        {"c": 3},
    ]


@pytest.mark.parametrize("url", ["npipe:////./pipe/docker", "tcp://", "unix://", "tcp://a:b", "x"])
def test_unsupported_addresses(url: str) -> None:
    with pytest.raises(ValueError):
        DockerClient(url)


def test_unreachable_daemon(docker: FakeDocker) -> None:
    docker.stop()
    with pytest.raises(DockerError, match="cannot reach Docker"):
        DockerClient(docker.url).connect()


def test_errors_carry_status_and_message(docker: FakeDocker) -> None:
    client = DockerClient(docker.url)
    client.connect()
    with pytest.raises(DockerError, match="No such container") as caught:
        client.inspect("missing")
    assert caught.value.status == 404
