"""The sandbox's event log: owner-only appends, never through a link, read whole."""

import json
import threading

import pytest

from firm_sandbox import Config, Run
from firm_sandbox.events import Events
from firm_sandbox.host_paths import UnsafePrivateFile


@pytest.fixture
def events(tmp_path):
    return Events(Config(tmp_path, firm_id="demo"))


def test_events_are_appended_and_read_back_in_order(events, tmp_path):
    assert events.read() == []
    first = events.write("firm.started")
    second = events.write("run.started", Run("analyst", "run-1", "g" * 32), exit_code=0)
    assert events.read() == [first, second]
    assert first["firm_id"] == "demo" and first["kind"] == "firm.started"
    assert "role_id" not in first
    assert (second["role_id"], second["run_id"], second["exit_code"]) == (
        "analyst", "run-1", 0,
    )
    path = tmp_path / "durable" / "events.jsonl"
    assert [json.loads(line)["kind"] for line in path.read_text().splitlines()] == [
        "firm.started", "run.started",
    ]
    assert path.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "durable").stat().st_mode & 0o777 == 0o700


def test_concurrent_writers_never_interleave_lines(events):
    def write(index):
        for number in range(25):
            events.write("tick", writer=index, number=number, padding="x" * 512)

    threads = [threading.Thread(target=write, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    records = events.read()
    assert len(records) == 100
    for index in range(4):
        assert [r["number"] for r in records if r["writer"] == index] == list(range(25))


def test_the_log_is_never_written_or_read_through_a_link(events, tmp_path):
    (tmp_path / "durable").mkdir(mode=0o700)
    outside = tmp_path / "outside.jsonl"
    outside.write_text("")
    (tmp_path / "durable" / "events.jsonl").symlink_to(outside)
    with pytest.raises(OSError):
        events.write("firm.started")
    assert outside.read_text() == ""
    with pytest.raises(UnsafePrivateFile, match="link"):
        events.read()


def test_a_log_others_can_write_is_not_trusted(events, tmp_path):
    events.write("firm.started")
    (tmp_path / "durable" / "events.jsonl").chmod(0o622)
    with pytest.raises(UnsafePrivateFile, match="owner-controlled"):
        events.read()


def test_a_long_log_is_read_whole(events):
    for number in range(400):
        events.write("tick", number=number, padding="x" * 4096)
    assert [record["number"] for record in events.read()] == list(range(400))
