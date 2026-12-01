"""Fleet operations hold the firm's host locks: delete cannot race a starting host, and
listings read events under the lock the sandbox appends them with. A firm whose sandbox
cannot answer is listed as such, never failing the listing."""

import json
import shutil
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from firm_runtime import fleet
from firm_runtime.errors import FirmError
from firm_sandbox import Config, SandboxUnavailable
from firm_sandbox import events as sandbox_events
from firm_sandbox.events import Events
from firm_sandbox.firm_paths import FirmDirectory


def test_delete_refuses_while_an_execution_host_owns_the_firm(tmp_path, monkeypatch):
    firm = FirmDirectory(tmp_path / "firm", create=True)
    firm.config.write_text('[firm]\nid = "demo"\n')
    runtime = SimpleNamespace(status=lambda: {"firm_id": "demo", "state": "stopped", "active": []})
    monkeypatch.setattr(fleet, "sandbox_status", lambda firm: ("stopped", None))
    removed = []
    # What the VMs keep outside the firm directory goes first, while the firm still exists.
    monkeypatch.setattr(fleet, "Sandbox", lambda config: SimpleNamespace(
        remove_runtimes=lambda: removed.append(firm.root.exists())))
    with fleet.runtime_owner_lock(firm) as acquired:
        assert acquired
        with pytest.raises(FirmError, match="execution host owns"):
            fleet.delete(firm, "demo", runtime)
    assert firm.root.exists() and removed == []
    assert fleet.delete(firm, "demo", runtime)["status"] == "deleted"
    assert not firm.root.exists() and removed == [True]


def test_delete_keeps_a_firm_whose_vm_runtime_the_sandbox_refuses_to_remove(
    tmp_path, monkeypatch
):
    firm = FirmDirectory(tmp_path / "firm", create=True)
    firm.config.write_text('[firm]\nid = "demo"\n')
    runtime = SimpleNamespace(status=lambda: {"firm_id": "demo", "state": "stopped", "active": []})
    monkeypatch.setattr(fleet, "sandbox_status", lambda firm: ("stopped", None))

    def refuse():
        raise SandboxUnavailable("Short VM runtime is owned by another firm")

    monkeypatch.setattr(fleet, "Sandbox", lambda config: SimpleNamespace(remove_runtimes=refuse))
    with pytest.raises(FirmError, match="owned by another firm"):
        fleet.delete(firm, "demo", runtime)
    assert firm.root.exists()


def test_delete_holds_the_firm_lifecycle_lock_the_sandbox_takes(tmp_path, monkeypatch):
    import fcntl

    directory = FirmDirectory(tmp_path / "firm", create=True)
    directory.config.write_text('[firm]\nid = "demo"\n')
    runtime = SimpleNamespace(status=lambda: {"firm_id": "demo", "state": "stopped", "active": []})
    held = []

    def status(firm):
        with (firm.locks / "lifecycle").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(True)
            else:
                held.append(False)
        return "stopped", None

    monkeypatch.setattr(fleet, "sandbox_status", status)
    monkeypatch.setattr(
        fleet, "Sandbox", lambda config: SimpleNamespace(remove_runtimes=lambda: None))
    assert fleet.delete(directory, "demo", runtime)["status"] == "deleted"
    assert held == [True]


def test_a_firms_sandbox_state_is_unknown_only_for_a_named_failure(tmp_path, monkeypatch):
    """`firm list` must not fail on one firm's sandbox, but a bug is never its 'unknown'."""
    firm = FirmDirectory(tmp_path / "firm", create=True)
    state, error = fleet.sandbox_status(firm)  # no configuration yet
    assert state == "unknown" and error
    firm.config.write_text("[firm\n")
    assert fleet.sandbox_status(firm)[0] == "unknown"
    firm.config.write_text('[firm]\nid = "demo"\n')

    def box(failure):
        def state():
            raise failure
        return lambda config: SimpleNamespace(state=state)

    monkeypatch.setattr(fleet, "Sandbox", box(SandboxUnavailable("the VM did not answer")))
    assert fleet.sandbox_status(firm) == ("unknown", "the VM did not answer")
    # The sandbox names a host failure reading its records itself (test_sandbox.py), so a
    # raw builtin leaving it is a bug, as any other is.
    for bug in (PermissionError("vm.json is unreadable"), KeyError("subnet")):
        monkeypatch.setattr(fleet, "Sandbox", box(bug))
        with pytest.raises(type(bug)):
            fleet.sandbox_status(firm)


@pytest.mark.parametrize("state", ["linked", "subnet-not-a-network", "subnet-not-private-24"])
def test_a_firms_vm_directory_as_the_host_finds_it_is_an_unknown_state(
    tmp_path, monkeypatch, state
):
    """What a firm directory holds is the host's state, which the sandbox names where it
    reads it: `firm list` shows the firm as unknown and why, never a traceback."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/false")  # Lima, never run
    firm = FirmDirectory(tmp_path / "firm", create=True)
    firm.config.write_text('[firm]\nid = "demo"\n')
    linux = firm.durable / "linux"
    if state == "linked":
        (tmp_path / "elsewhere").mkdir()
        linux.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    else:
        linux.mkdir(mode=0o700)
        subnet = "not-a-subnet" if state == "subnet-not-a-network" else "10.1.2.0/16"
        (linux / "vm.json").write_text(json.dumps({"subnet": subnet}))
        (linux / "vm.json").chmod(0o600)
    status, why = fleet.sandbox_status(firm)
    assert status == "unknown"
    assert ("not a link" if state == "linked" else "names no private IPv4 /24 subnet") in why


def test_newest_event_time_compares_mixed_offsets_in_utc_and_skips_bad_lines(tmp_path):
    firm = FirmDirectory(tmp_path / "firm", create=True)
    (firm.durable / sandbox_events.LOG).write_bytes(
        b'{"time": "2026-01-01T10:00:00+00:00"}\n'
        b'{"time": "2026-01-01T12:30:00"}\n'  # no offset: written in UTC
        b'{"time": "2026-01-01T13:00:00+02:00"}\n'  # 11:00 UTC
        b'["not", "an", "event"]\n'
        b'{"time": 5}\n'
        b'{"time": "yesterday"}\n'
        b"\xff\xfe not utf-8\n"
        b"{truncated\n"
    )
    assert fleet.newest_event_time(firm) == datetime(2026, 1, 1, 12, 30, tzinfo=UTC)
    assert fleet.newest_event_time(FirmDirectory(tmp_path / "empty", create=True)) is None


def test_newest_event_time_waits_for_an_append_in_progress(tmp_path):
    import fcntl
    import threading

    firm = FirmDirectory(tmp_path / "firm", create=True)
    log = firm.durable / sandbox_events.LOG
    log.write_text('{"time": "2026-01-01T10:00:00+00:00"}\n')
    result = []
    with (firm.locks / sandbox_events.LOCK).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        reader = threading.Thread(target=lambda: result.append(fleet.newest_event_time(firm)))
        reader.start()
        reader.join(timeout=0.3)
        assert reader.is_alive() and result == []
        with log.open("a") as stream:
            stream.write('{"time": "2026-01-02T10:00:00+00:00"}\n')
        fcntl.flock(handle, fcntl.LOCK_UN)
    reader.join(timeout=10)
    assert result == [datetime(2026, 1, 2, 10, tzinfo=UTC)]


def test_newest_event_time_reads_the_log_the_sandbox_writes_and_never_a_link(tmp_path):
    """Listings read the log through the sandbox's one reader: what ``Events`` appended is
    seen, and a log replaced by a link to another file says nothing."""
    firm = FirmDirectory(tmp_path / "firm", create=True)
    written = Events(Config(firm.root, firm_id="demo")).write("firm.started")
    assert fleet.newest_event_time(firm) == datetime.fromisoformat(written["time"])
    elsewhere = tmp_path / "elsewhere.jsonl"
    elsewhere.write_text('{"time": "2999-01-01T00:00:00+00:00"}\n')
    log = firm.durable / sandbox_events.LOG
    log.unlink()
    log.symlink_to(elsewhere)
    assert fleet.newest_event_time(firm) is None
