"""Bounded log pages: each byte once, never a request past what the caller asked for."""

import pytest

from firm_sandbox import log_pagination
from firm_sandbox.log_pagination import PAGE_BYTES, pages


class Log:
    """A log that can grow between page requests, recording each request."""

    def __init__(self, data=b""):
        self.data = bytearray(data)
        self.requests = []
        self.grow = b""

    def read(self, run, *, offset, limit):
        self.requests.append((run, offset, limit))
        chunk = bytes(self.data[offset : offset + limit])
        self.data += self.grow
        return chunk


@pytest.fixture(autouse=True)
def small_pages(monkeypatch):
    monkeypatch.setattr(log_pagination, "PAGE_BYTES", 4)


def test_pages_read_each_byte_once_and_stop_at_the_empty_page():
    log = Log(b"abcdefghij")
    assert list(pages(log.read, "run-1")) == [b"abcd", b"efgh", b"ij"]
    assert log.requests == [("run-1", 0, 4), ("run-1", 4, 4), ("run-1", 8, 4), ("run-1", 10, 4)]


def test_pages_resume_from_an_offset():
    log = Log(b"abcdefghij")
    assert b"".join(pages(log.read, "run-1", offset=6)) == b"ghij"


def test_a_known_size_stops_without_asking_for_the_page_past_it():
    log = Log(b"abcdefghij")
    assert b"".join(pages(log.read, "run-1", until=10)) == b"abcdefghij"
    assert log.requests[-1] == ("run-1", 8, 2)
    assert list(pages(log.read, "run-1", offset=10, until=10)) == []


def test_a_log_growing_during_the_read_never_pushes_bytes_past_until():
    log = Log(b"abcdef")
    log.grow = b"+"
    assert b"".join(pages(log.read, "run-1", until=6)) == b"abcdef"
    assert all(offset + limit <= 6 for _, offset, limit in log.requests)


def test_a_log_shorter_than_until_ends_at_its_end():
    log = Log(b"abc")
    assert list(pages(log.read, "run-1", until=100)) == [b"abc"]


def test_short_pages_advance_by_the_bytes_actually_read():
    served = iter([b"ab", b"c", b""])
    requests = []

    def reader(run, *, offset, limit):
        requests.append(offset)
        return next(served)

    assert list(pages(reader, "run-1")) == [b"ab", b"c"]
    assert requests == [0, 2, 3]


def test_the_shipped_page_is_one_mebibyte():
    assert PAGE_BYTES == 1024 * 1024
