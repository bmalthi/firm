"""Fleet operations hold the firm's host locks: delete cannot race a starting host, and
listings read events under the lock the sandbox appends them with."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from firm_runtime import fleet
from firm_runtime.errors import FirmError


def test_delete_refuses_while_an_execution_host_owns_the_firm(tmp_path, monkeypatch):
    directory = tmp_path / "firm"
    directory.mkdir()
    (directory / "sandbox.toml").write_text('[firm]\nid = "demo"\n')
    runtime = SimpleNamespace(status=lambda: {"firm_id": "demo", "state": "stopped", "active": []})
    monkeypatch.setattr(fleet, "sandbox_status", lambda path: ("stopped", None))
    with fleet.runtime_owner_lock(directory) as acquired:
        assert acquired
        with pytest.raises(FirmError, match="execution host owns"):
            fleet.delete(directory, "demo", runtime)
    assert directory.exists()
    assert fleet.delete(directory, "demo", runtime)["status"] == "deleted"
    assert not directory.exists()


def test_delete_holds_the_firm_lifecycle_lock_the_sandbox_takes(tmp_path, monkeypatch):
    import fcntl

    directory = tmp_path / "firm"
    directory.mkdir()
    (directory / "sandbox.toml").write_text('[firm]\nid = "demo"\n')
    runtime = SimpleNamespace(status=lambda: {"firm_id": "demo", "state": "stopped", "active": []})
    held = []

    def status(path):
        with (directory / "locks" / "lifecycle").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(True)
            else:
                held.append(False)
        return "stopped", None

    monkeypatch.setattr(fleet, "sandbox_status", status)
    assert fleet.delete(directory, "demo", runtime)["status"] == "deleted"
    assert held == [True]


def test_newest_event_time_compares_mixed_offsets_in_utc_and_skips_bad_lines(tmp_path):
    durable = tmp_path / "firm" / "durable"
    durable.mkdir(parents=True)
    (durable / "events.jsonl").write_bytes(
        b'{"time": "2026-01-01T10:00:00+00:00"}\n'
        b'{"time": "2026-01-01T12:30:00"}\n'  # no offset: written in UTC
        b'{"time": "2026-01-01T13:00:00+02:00"}\n'  # 11:00 UTC
        b'["not", "an", "event"]\n'
        b'{"time": 5}\n'
        b'{"time": "yesterday"}\n'
        b"\xff\xfe not utf-8\n"
        b"{truncated\n"
    )
    assert fleet.newest_event_time(durable) == datetime(2026, 1, 1, 12, 30, tzinfo=UTC)
    assert fleet.newest_event_time(tmp_path / "missing" / "durable") is None


def test_newest_event_time_waits_for_an_append_in_progress(tmp_path):
    import fcntl
    import threading

    durable = tmp_path / "firm" / "durable"
    durable.mkdir(parents=True)
    (tmp_path / "firm" / "locks").mkdir()
    events = durable / "events.jsonl"
    events.write_text('{"time": "2026-01-01T10:00:00+00:00"}\n')
    result = []
    with (tmp_path / "firm" / "locks" / "events").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        reader = threading.Thread(target=lambda: result.append(fleet.newest_event_time(durable)))
        reader.start()
        reader.join(timeout=0.3)
        assert reader.is_alive() and result == []
        with events.open("a") as stream:
            stream.write('{"time": "2026-01-02T10:00:00+00:00"}\n')
        fcntl.flock(handle, fcntl.LOCK_UN)
    reader.join(timeout=10)
    assert result == [datetime(2026, 1, 2, 10, tzinfo=UTC)]
