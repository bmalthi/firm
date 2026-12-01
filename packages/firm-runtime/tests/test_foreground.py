import errno
import json
import os
import signal
import socket
import sqlite3
import threading
import time as wall_time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from runtime_test_support import make_runtime

import firm_runtime.sandbox_dispatcher as sandbox_dispatcher
from firm_runtime import foreground
from firm_runtime.errors import FirmError
from firm_runtime.foreground import (
    HostControl,
    configured_providers,
    console_announcement,
    drive_announcement,
)
from firm_runtime.hosting import LocalServer
from firm_runtime.notify import OwnerNotifier
from firm_runtime.sandbox_dispatcher import HostStepFailed, SandboxDispatcher
from firm_runtime.store import OWNER, Store
from firm_sandbox import Config, Sandbox, SandboxUnavailable, lima_paths
from firm_sandbox.firm_paths import HOST_LOCK, FirmDirectory, config_file
from tools.test_support.linux_stand_in import (
    SimulatedLinuxVM,
    booted_guest,
    simulated_sandbox,
    simulated_tunnels,
)


def _runtime(tmp_path, auth_file="/missing/codex-auth.json"):
    runtime = make_runtime(
        tmp_path,
        {
            "max_active": 1,
            "staffing": False,
            "founder_profile": "codex",
            "accounts": {
                "personal": {"provider": "codex", "auth_file": auth_file, "max_active": 1}
            },
            "profiles": {
                "codex": {
                    "provider": "codex",
                    "model": "gpt-6-astra",
                    "effort": "high",
                    "accounts": ["personal"],
                }
            },
        },
        store=Store(FirmDirectory(tmp_path, create=True)),
    )
    return runtime


def test_missing_absolute_auth_file_does_not_prevent_host_reopening(tmp_path):
    runtime = _runtime(tmp_path)

    providers = configured_providers(runtime)
    runtime.start()
    invocation = runtime.admit()
    assert providers.for_session(invocation.session_id).auth_file == Path(
        "/missing/codex-auth.json"
    )


def test_relative_auth_file_is_still_rejected(tmp_path):
    with pytest.raises(FirmError, match="absolute auth_file"):
        _runtime(tmp_path, "relative-auth.json")


def _start_requests(runtime):
    with runtime.store.read() as db:
        return [tuple(row) for row in db.execute("SELECT * FROM start_request")]


def _take_start_request(runtime):
    with runtime.store.transaction() as db:
        return runtime.take_start_request(db)


def test_a_repeated_start_request_is_the_one_request_the_host_takes_once(tmp_path):
    now = [100.0]
    runtime = _runtime(tmp_path)
    runtime.store.clock = lambda: now[0]
    assert runtime.request_start() == {"status": "requested"}
    now[0] = 200.0
    assert runtime.request_start() == {"status": "requested"}
    assert _start_requests(runtime) == [(1, 100.0)]
    assert _take_start_request(runtime) is True
    assert _take_start_request(runtime) is False


def test_a_stop_cancels_a_start_request_the_host_has_not_taken(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.request_start()
    runtime.stop()
    assert _take_start_request(runtime) is False


def test_a_start_request_is_refused_until_the_firm_has_fully_stopped(tmp_path):
    runtime = _runtime(tmp_path)
    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO execution_host(singleton,sandbox_root,sandbox_firm_id,"
            "sandbox_identity,infrastructure_state) VALUES(1,?,?,?,'running')",
            (str(tmp_path), "test", "sandbox-identity"),
        )
    runtime.start()
    assert runtime.request_start() == {"status": "running"}
    assert runtime.stop()["state"] == "draining"
    # Each refusal says what the owner can do about it.
    with pytest.raises(FirmError, match=r"still stopping; wait until `firm status`.*--force"):
        runtime.request_start()
    with runtime.store.transaction() as db:
        db.execute("UPDATE firm SET state='stopped'")
        db.execute("UPDATE execution_host SET infrastructure_state='unknown'")
    with pytest.raises(FirmError, match=r"not confirmed shutdown after a failed start.*--force"):
        runtime.request_start()
    with runtime.store.transaction() as db:
        db.execute("UPDATE execution_host SET infrastructure_state='starting'")
    # The host's own start is already under way; there is nothing to ask it.
    assert runtime.request_start() == {"status": "starting"}
    assert _start_requests(runtime) == []


def test_scratch_state_has_no_host_to_ask_for_a_start(tmp_path):
    runtime = make_runtime(tmp_path)
    with pytest.raises(FirmError, match="no firm directory"):
        runtime.request_start()


def _sandbox_config(tmp_path):
    """The firm's own sandbox.toml, written and loaded as the host loads it."""
    config_file(tmp_path).write_text('[firm]\nid = "test"\n')
    return Config.load(FirmDirectory(tmp_path))


class Box(Sandbox):
    """The real sandbox the foreground host opens, a firm without a Mac, over the Linux
    stand-in (``guest``, booted for each test), counting its starts and stops; ``latest``
    is the one the host opened last. A test's subclass makes one step fail."""

    latest = None
    guest = None

    def __init__(self, config):
        super().__init__(
            config, linux_vm_factory=lambda settings: SimulatedLinuxVM(settings, Box.guest)
        )
        self.ups = self.downs = 0
        Box.latest = self

    def up(self):
        result = super().up()
        self.ups += 1
        return result

    def down(self, **options):
        result = super().down(**options)
        self.downs += 1
        return result


@pytest.fixture(autouse=True)
def linux_guest(tmp_path, monkeypatch):
    """The Linux guest every ``Box`` here runs on, kept in a directory of its own."""
    stand_in = tmp_path / ".stand-in"
    monkeypatch.setattr(lima_paths, "RUNTIME_PARENT", stand_in / "runtime" / "lima")
    simulated_tunnels(monkeypatch)
    with booted_guest(stand_in / "guest", monkeypatch) as machine:
        monkeypatch.setattr(Box, "guest", machine)
        monkeypatch.setattr(Box, "latest", None)
        yield machine


class Server:
    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


def _serve(monkeypatch, runtime, config, sandbox=Box, *, wait_for_resume=False):
    monkeypatch.setattr(foreground.Config, "load", lambda firm, path=None: config)
    monkeypatch.setattr(foreground, "Sandbox", sandbox)
    monkeypatch.setattr(foreground, "LocalServer", Server)
    silent = OwnerNotifier(runner=lambda argv: None)
    monkeypatch.setattr(foreground, "OwnerNotifier", lambda: silent)
    monkeypatch.setattr(foreground, "time", SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setattr(sandbox_dispatcher, "ingest_public_profiles", lambda *args, **kwargs: None)
    foreground.serve(
        runtime,
        sandbox_config=config_file(config.root),
        wait_for_resume=wait_for_resume,
    )


def test_the_drive_announcement_carries_the_connection_details():
    access = {
        "url": "smb://firmowner@127.0.0.1:52817/firm",
        "user": "firmowner",
        "password": "drive-admin-secret",
    }
    announcement = drive_announcement(access)
    for value in access.values():
        assert value in announcement


def test_the_console_announcement_leads_with_the_bookmarkable_address():
    announcement = console_announcement(8766, "console-key-value")
    assert announcement.splitlines()[0] == "Console: http://127.0.0.1:8766/"
    assert "http://127.0.0.1:8766/unlock/console-key-value" in announcement


def test_duplicate_signals_during_unregistered_transaction_drain_before_admission(
    tmp_path, monkeypatch, capsys
):
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)
    handlers = {}

    def install(sig, handler):
        previous = handlers.get(sig)
        handlers[sig] = handler
        return previous

    class Signalling(Box):
        def up(self):
            # Reproduce the gap after BEGIN obtains its lock but before the
            # transaction context is registered. A handler must not open a writer.
            with runtime.store._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                handlers[signal.SIGTERM](signal.SIGTERM, None)
                handlers[signal.SIGTERM](signal.SIGTERM, None)
                db.rollback()
            super().up()

    monkeypatch.setattr(foreground.signal, "signal", install)
    _serve(monkeypatch, runtime, config, Signalling)
    printed = capsys.readouterr().out
    drive = Box.latest.data_status()
    assert f"Drive: {drive['url']}\n" in printed
    assert f"  Log in as firmowner with password {drive['password']}\n" in printed
    assert runtime.status()["state"] == "stopped"
    with runtime.store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM activations").fetchone()[0] == 0
        state = db.execute("SELECT infrastructure_state FROM execution_host").fetchone()[0]
        assert state == "stopped"


def test_a_stop_from_another_terminal_closes_the_host_after_its_start(
    tmp_path, monkeypatch, capsys
):
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)

    class Stopped(Box):
        def infrastructure_status(self):
            status = super().infrastructure_status()
            if status["running"] and self.ups == 1 and self.downs == 0:
                # `firm stop <directory>` in another terminal, mid-tick.
                runtime.stop()
            return status

    _serve(monkeypatch, runtime, config, Stopped)
    sandbox = Box.latest
    assert (sandbox.ups, sandbox.downs) == (1, 1)
    assert runtime.status()["state"] == "stopped"
    assert "The firm is stopped; closing the host." in capsys.readouterr().out


def test_waiting_host_resumes_and_stops_again_without_releasing_its_lifecycle(
    tmp_path, monkeypatch
):
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)
    monkeypatch.setattr(foreground.Config, "load", lambda firm, path=None: config)
    monkeypatch.setattr(foreground, "Sandbox", Box)
    monkeypatch.setattr(foreground, "LocalServer", Server)
    monkeypatch.setattr(
        foreground, "OwnerNotifier", lambda: OwnerNotifier(runner=lambda argv: None)
    )
    monkeypatch.setattr(foreground, "time", SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setattr(sandbox_dispatcher, "ingest_public_profiles", lambda *args, **kwargs: None)
    captured = {}

    def console_app(runtime, *, allowed_host, sandbox, control):
        captured["control"] = control
        return SimpleNamespace(state=SimpleNamespace(console_key="test-key"))

    monkeypatch.setattr(foreground, "build_console_app", console_app)
    original_tick = foreground.SandboxDispatcher.tick
    calls = []

    def stop_each_run(dispatcher):
        calls.append(True)
        runtime.stop()
        return original_tick(dispatcher)

    monkeypatch.setattr(foreground.SandboxDispatcher, "tick", stop_each_run)
    consume_calls = []

    def resume_then_close(control, timeout=1.0):
        consume_calls.append(True)
        if len(consume_calls) == 1:
            runtime.request_start()
        return len(consume_calls) == 2

    monkeypatch.setattr(foreground.HostControl, "consume", resume_then_close)
    foreground.serve(runtime, sandbox_config=config_file(config.root), wait_for_resume=True)
    assert len(calls) == 2
    assert (Box.latest.ups, Box.latest.downs) == (2, 2)
    assert runtime.status()["state"] == "stopped"
    assert not (runtime.store.path.parent / foreground.HOST_RECORD).exists()


def test_failed_start_is_reported_to_the_caller(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)

    class Unavailable(Box):
        def up(self):
            raise RuntimeError("Linux VM failed to start")

    with pytest.raises(HostStepFailed, match="RuntimeError: Linux VM failed"):
        _serve(monkeypatch, runtime, _sandbox_config(tmp_path), Unavailable)
    assert runtime.status()["state"] == "stopped"
    with runtime.store.read() as db:
        events = [
            row[0]
            for row in db.execute(
                "SELECT kind FROM analysis_events WHERE kind IN "
                "('analysis.started','analysis.stopped') ORDER BY sequence"
            )
        ]
    assert events == ["analysis.started", "analysis.stopped"]


def test_detached_failed_start_keeps_console_until_shutdown_is_confirmed_then_allows_retry(
    tmp_path, monkeypatch, capsys
):
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)
    active_servers = 0

    class TrackedServer(Server):
        def __enter__(self):
            nonlocal active_servers
            active_servers += 1
            return self

        def __exit__(self, *args):
            nonlocal active_servers
            active_servers -= 1

    monkeypatch.setattr(foreground.Config, "load", lambda firm, path=None: config)
    monkeypatch.setattr(foreground, "Sandbox", Box)
    monkeypatch.setattr(foreground, "LocalServer", TrackedServer)
    monkeypatch.setattr(
        foreground, "OwnerNotifier", lambda: OwnerNotifier(runner=lambda argv: None)
    )
    monkeypatch.setattr(foreground, "time", SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setattr(sandbox_dispatcher, "ingest_public_profiles", lambda *args, **kwargs: None)
    monkeypatch.setattr(foreground.AnalysisObserver, "resources", lambda self: None)

    controls = []
    original_control = foreground.HostControl

    def capture_control(stop):
        control = original_control(stop)
        controls.append(control)
        return control

    monkeypatch.setattr(foreground, "HostControl", capture_control)
    original_start = sandbox_dispatcher.SandboxDispatcher._start
    starts = []

    def fail_then_start(dispatcher, answering):
        starts.append(True)
        if len(starts) == 1:
            # Fails after the start opened: its request answered, the VMs booted.
            assert answering and _take_start_request(dispatcher.runtime)
            dispatcher.sandbox.up()
            dispatcher._infrastructure_state("unknown")
            raise RuntimeError("Linux VM provisioning failed")
        return original_start(dispatcher, answering)

    monkeypatch.setattr(sandbox_dispatcher.SandboxDispatcher, "_start", fail_then_start)
    original_stop = runtime.stop
    stop_failures = []

    def fail_stop_once(force=False):
        if force and not stop_failures:
            stop_failures.append(True)
            raise RuntimeError("stop request temporarily failed")
        return original_stop(force=force)

    monkeypatch.setattr(runtime, "stop", fail_stop_once)
    original_tick = sandbox_dispatcher.SandboxDispatcher.tick
    shutdown_failures = []

    def stop_after_retry(dispatcher):
        if runtime.status()["state"] == "stopping" and len(shutdown_failures) < 2:
            shutdown_failures.append(True)
            raise HostStepFailed("VM shutdown probe failed")
        if runtime.status()["state"] == "running":
            runtime.stop()
        return original_tick(dispatcher)

    monkeypatch.setattr(sandbox_dispatcher.SandboxDispatcher, "tick", stop_after_retry)
    resumes = []

    def resume_only_after_shutdown(control, timeout=1.0):
        status = runtime.status()
        with runtime.store.read() as db:
            host = db.execute(
                "SELECT infrastructure_state FROM execution_host WHERE singleton=1"
            ).fetchone()
        assert active_servers == 2
        assert status["state"] == "stopped"
        assert host["infrastructure_state"] == "stopped"
        resumes.append(True)
        if len(resumes) == 1:
            message = control.startup_error()
            assert "Linux VM provisioning failed" in message
            assert "VM shutdown is confirmed" in message
            assert len(message) < 256
            runtime.request_start()
            return False
        return True

    monkeypatch.setattr(original_control, "consume", resume_only_after_shutdown)
    foreground.serve(
        runtime,
        sandbox_config=config_file(config.root),
        wait_for_resume=True,
    )

    assert len(starts) == 2
    assert len(resumes) == 2
    assert len(stop_failures) == 1
    assert len(shutdown_failures) == 2
    assert (Box.latest.ups, Box.latest.downs) == (2, 2)
    assert active_servers == 0
    assert "Firm startup failed: RuntimeError: Linux VM provisioning failed" in (
        capsys.readouterr().out
    )


def test_http_startup_failure_closes_the_analysis_observation(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)

    def unavailable(self):
        raise FirmError("port is in use")

    monkeypatch.setattr(Server, "__enter__", unavailable)
    with pytest.raises(FirmError, match="port is in use"):
        _serve(monkeypatch, runtime, _sandbox_config(tmp_path))
    assert Box.latest.ups == 0
    with runtime.store.read() as db:
        events = [
            row[0]
            for row in db.execute(
                "SELECT kind FROM analysis_events WHERE kind IN "
                "('analysis.started','analysis.stopped') ORDER BY sequence"
            )
        ]
    assert events == ["analysis.started", "analysis.stopped"]


def test_first_tick_failure_after_successful_start_keeps_the_host_open(
    tmp_path, monkeypatch, capsys
):
    runtime = _runtime(tmp_path)
    tick = foreground.SandboxDispatcher.tick
    calls = []

    def interrupted(dispatcher):
        calls.append(True)
        if len(calls) == 1:
            raise HostStepFailed("temporary inventory failure")
        runtime.stop()
        return tick(dispatcher)

    monkeypatch.setattr(foreground.SandboxDispatcher, "tick", interrupted)
    _serve(monkeypatch, runtime, _sandbox_config(tmp_path))
    assert len(calls) >= 2
    assert (Box.latest.ups, Box.latest.downs) == (1, 1)
    assert runtime.status()["state"] == "stopped"
    assert "temporary inventory failure" in capsys.readouterr().out


def test_locked_database_during_host_loop_passes_keeps_the_host_open(
    tmp_path, monkeypatch, capsys
):
    """A locked database on status/start_requested reads outside _step never kills the host."""
    runtime = _runtime(tmp_path)
    original_read = runtime.store.read
    original_tick = foreground.SandboxDispatcher.tick
    locked_reads = 0
    passes = 0

    def flaky_read():
        nonlocal locked_reads
        if locked_reads < 3:
            locked_reads += 1
            raise sqlite3.OperationalError("database is locked")
        return original_read()

    def tick_with_locks(dispatcher):
        nonlocal passes
        passes += 1
        if passes == 1:
            monkeypatch.setattr(runtime.store, "read", flaky_read)
            raise HostStepFailed("OperationalError: database is locked")
        runtime.stop()
        return original_tick(dispatcher)

    monkeypatch.setattr(foreground.SandboxDispatcher, "tick", tick_with_locks)
    _serve(monkeypatch, runtime, _sandbox_config(tmp_path))
    assert passes >= 2
    assert locked_reads == 3
    assert (Box.latest.ups, Box.latest.downs) == (1, 1)
    assert runtime.status()["state"] == "stopped"
    assert capsys.readouterr().out.count("OperationalError: database is locked") == 1


def test_a_started_firm_reapplies_the_hosts_the_owner_granted(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)
    runtime.hosts.allow(OWNER, "pypi.org")
    tick = foreground.SandboxDispatcher.tick

    def once(dispatcher):
        runtime.stop()
        return tick(dispatcher)

    monkeypatch.setattr(foreground.SandboxDispatcher, "tick", once)
    _serve(monkeypatch, runtime, _sandbox_config(tmp_path))
    assert Box.latest.granted_hosts() == ["pypi.org"]


def test_a_firm_whose_grants_cannot_be_applied_does_not_start(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)
    runtime.hosts.allow(OWNER, "pypi.org")

    class Refusing(Box):
        def set_allowed_hosts(self, hosts):
            raise SandboxUnavailable("Allowed hosts change incomplete: linux: not confirmed")

    with pytest.raises(FirmError, match="granted hosts could not be applied.*not confirmed"):
        _serve(monkeypatch, runtime, _sandbox_config(tmp_path), Refusing)
    assert runtime.status()["state"] != "running"
    with runtime.store.read() as db:
        assert db.execute("SELECT infrastructure_state FROM execution_host").fetchone()[0] == (
            "unknown"
        )


@pytest.mark.parametrize("wait_for_resume", [False, True])
def test_signal_before_start_leaves_the_firm_stopped_without_booting(
    tmp_path, monkeypatch, wait_for_resume
):
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)

    def install(sig, handler):
        if sig == signal.SIGTERM and callable(handler):
            handler(sig, None)
        return None

    monkeypatch.setattr(foreground.signal, "signal", install)
    _serve(monkeypatch, runtime, config, wait_for_resume=wait_for_resume)
    assert runtime.status()["state"] == "stopped"
    assert Box.latest.ups == 0
    with runtime.store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM activations").fetchone()[0] == 0


def test_signal_after_start_closes_a_waiting_host_once_firm_is_stopped(
    tmp_path, monkeypatch, capsys
):
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)
    handlers = {}

    def install(sig, handler):
        handlers[sig] = handler
        return None

    monkeypatch.setattr(foreground.signal, "signal", install)
    tick = foreground.SandboxDispatcher.tick
    calls = []

    def signal_once(dispatcher):
        calls.append(True)
        if len(calls) == 1:
            handlers[signal.SIGTERM](signal.SIGTERM, None)
        return tick(dispatcher)

    monkeypatch.setattr(foreground.SandboxDispatcher, "tick", signal_once)
    _serve(monkeypatch, runtime, config, wait_for_resume=True)
    assert runtime.status()["state"] == "stopped"
    assert (Box.latest.ups, Box.latest.downs) == (1, 1)
    assert "closing the host after the signal" in capsys.readouterr().out


def test_a_signal_while_waiting_for_resume_closes_without_waiting_again(
    tmp_path, monkeypatch, capsys
):
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)
    handlers = {}

    def install(sig, handler):
        handlers[sig] = handler
        return None

    monkeypatch.setattr(foreground.signal, "signal", install)
    tick = foreground.SandboxDispatcher.tick
    armed = []

    def stop_once(dispatcher):
        if runtime.status()["state"] == "running":
            runtime.stop()
        result = tick(dispatcher)
        armed.append(runtime.status()["state"] == "stopped")
        return result

    monkeypatch.setattr(foreground.SandboxDispatcher, "tick", stop_once)
    status = runtime.status
    stopped_reads = []

    def signal_before_the_wait():
        value = status()
        if any(armed) and value["state"] == "stopped":
            stopped_reads.append(True)
            # The first read closes the pass; the next opens the pass that would wait.
            if len(stopped_reads) == 2:
                handlers[signal.SIGTERM](signal.SIGTERM, None)
        return value

    monkeypatch.setattr(runtime, "status", signal_before_the_wait)
    consumed = []

    def wait(control, timeout=1.0):
        consumed.append(True)
        return False

    monkeypatch.setattr(foreground.HostControl, "consume", wait)
    _serve(monkeypatch, runtime, config, wait_for_resume=True)
    assert consumed == []
    assert "closing the host after the signal" in capsys.readouterr().out


def test_unconfirmed_vm_shutdown_after_failed_start_paces_the_loop(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)
    monkeypatch.setattr(foreground.Config, "load", lambda firm, path=None: config)
    monkeypatch.setattr(foreground, "Sandbox", Box)
    monkeypatch.setattr(foreground, "LocalServer", Server)
    monkeypatch.setattr(
        foreground, "OwnerNotifier", lambda: OwnerNotifier(runner=lambda argv: None)
    )
    sleeps = []
    monkeypatch.setattr(foreground, "time", SimpleNamespace(sleep=sleeps.append))
    monkeypatch.setattr(sandbox_dispatcher, "ingest_public_profiles", lambda *args, **kwargs: None)
    monkeypatch.setattr(foreground.AnalysisObserver, "resources", lambda self: None)

    def fail_start(dispatcher):
        dispatcher.sandbox.up()
        dispatcher._infrastructure_state("unknown")
        raise RuntimeError("Linux VM provisioning failed")

    monkeypatch.setattr(sandbox_dispatcher.SandboxDispatcher, "_start", fail_start)
    original_stop = sandbox_dispatcher.SandboxDispatcher.stop
    forced = []

    def count_stop(dispatcher, force=False):
        forced.append(runtime.status()["state"])
        return original_stop(dispatcher, force=force)

    monkeypatch.setattr(sandbox_dispatcher.SandboxDispatcher, "stop", count_stop)
    original_tick = sandbox_dispatcher.SandboxDispatcher.tick
    passes = []

    def unconfirmed_shutdown(dispatcher):
        passes.append(runtime.status()["state"])
        assert len(passes) < 50, "the host loop is spinning"
        if len(passes) < 4:
            # The firm is stopped, but the VM's shutdown has not been confirmed yet.
            if runtime.status()["state"] == "stopping":
                original_tick(dispatcher)
            dispatcher._infrastructure_state("unknown")
            return None
        return original_tick(dispatcher)

    monkeypatch.setattr(sandbox_dispatcher.SandboxDispatcher, "tick", unconfirmed_shutdown)
    waits = []

    def close_when_confirmed(control, timeout=1.0):
        waits.append(True)
        return True

    monkeypatch.setattr(foreground.HostControl, "consume", close_when_confirmed)
    foreground.serve(runtime, sandbox_config=config_file(config.root), wait_for_resume=True)
    assert waits == [True]
    # Every pass that did not wait for the owner slept instead of spinning.
    assert len(sleeps) >= len(passes) - 1
    assert "stopping" not in forced[1:]


def test_another_firms_configuration_is_refused_before_sandbox_creation(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)
    runtime.store.directory.config.write_text('[firm]\nid = "another-firm"\n')

    def unexpected_sandbox(_):
        pytest.fail("wrong firm configuration reached the sandbox")

    monkeypatch.setattr(foreground, "Sandbox", unexpected_sandbox)
    with pytest.raises(FirmError, match="must match the initialized firm's id"):
        foreground.serve(runtime, sandbox_config=runtime.store.directory.config)


def test_the_host_serves_the_firm_its_database_belongs_to(tmp_path, monkeypatch):
    """A configuration kept elsewhere, even beside another firm, gives its settings only:
    the sandbox the host opens is rooted in the database's own firm directory."""
    runtime = _runtime(tmp_path / "firm")
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    config_file(other).write_text(f'[firm]\nid = "{runtime.status()["firm_id"]}"\n')
    roots = []

    def record(config):
        roots.append(config.root)
        raise FirmError("stop after the sandbox's configuration")

    monkeypatch.setattr(foreground, "Sandbox", record)
    with pytest.raises(FirmError, match="stop after"):
        foreground.serve(runtime, sandbox_config=config_file(other))
    assert roots == [runtime.store.directory.root]
    assert [path.name for path in other.iterdir()] == ["sandbox.toml"]


def test_a_taken_port_names_the_port_and_the_likely_cause():
    taken = socket.socket()
    taken.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    port = taken.getsockname()[1]
    try:
        with pytest.raises(FirmError) as error:
            with LocalServer(lambda port: None, port=port):
                pass
    finally:
        taken.close()
    assert f"cannot listen on 127.0.0.1:{port}" in str(error.value)
    assert "another firm's host is probably running" in str(error.value)
    assert "--mcp-port" in str(error.value)


@pytest.mark.parametrize(
    "failure",
    [
        OSError(errno.EADDRINUSE, "Address already in use"),
        OSError(errno.EACCES, "Permission denied"),
        OSError(errno.EPERM, "Operation not permitted"),
        OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address"),
        OSError("socket bind failed"),
    ],
)
def test_local_server_bind_failure_reports_the_cause_and_closes_socket(monkeypatch, failure):
    listener = Mock()
    listener.bind.side_effect = failure
    monkeypatch.setattr("firm_runtime.hosting.socket.socket", Mock(return_value=listener))
    app_factory = Mock()

    with pytest.raises(FirmError) as error:
        with LocalServer(app_factory, port=8765):
            pytest.fail("server started despite a failed bind")

    message = str(error.value)
    assert "cannot listen on 127.0.0.1:8765" in message
    assert str(failure) in message
    if failure.errno == errno.EADDRINUSE:
        assert "another firm's host is probably running" in message
        assert "--mcp-port" in message
        assert "--console-port" in message
    else:
        assert "another firm" not in message
        assert "--mcp-port" not in message
        assert "--console-port" not in message
    if failure.errno in {errno.EACCES, errno.EPERM}:
        assert "permissions or sandbox restrictions" in message
    app_factory.assert_not_called()
    listener.close.assert_called_once_with()


def test_one_execution_host_holds_the_firms_host_lock_for_its_life(tmp_path):
    """The host, the launcher's probe and the fleet commands share one lock and one name:
    while a host is open a second cannot open, the probe sees it and nothing that must not
    meet a host proceeds; once it closes, all three see the firm free."""
    from firm_runtime import fleet

    runtime = _runtime(tmp_path)
    firm = runtime.store.directory
    box = Box(_sandbox_config(tmp_path))
    with SandboxDispatcher(runtime, box, {}, mcp_url="http://127.0.0.1:9/mcp"):
        assert foreground._host_lock_active(firm)
        with fleet.runtime_owner_lock(firm) as free:
            assert not free
        with pytest.raises(FirmError, match="another execution host owns this firm"):
            SandboxDispatcher(runtime, Box(_sandbox_config(tmp_path)), {},
                              mcp_url="http://127.0.0.1:9/mcp").__enter__()
    assert not foreground._host_lock_active(firm)
    with fleet.runtime_owner_lock(firm) as free:
        assert free
    assert sorted(path.name for path in firm.locks.iterdir()) == [HOST_LOCK]
    assert not list(firm.durable.glob("*.lock"))


def test_a_dispatcher_refused_the_host_releases_nothing_the_host_holds(tmp_path, monkeypatch):
    """A second dispatcher that cannot become the host acquired nothing, so the open
    host keeps its Mac calls and the GitHub tokens it issued."""
    revoked = []
    monkeypatch.setattr("firm_runtime.github._revoke", revoked.append)
    runtime = _runtime(tmp_path)
    with SandboxDispatcher(runtime, Box(_sandbox_config(tmp_path)), {},
                           mcp_url="http://127.0.0.1:9/mcp"):
        token = (("firmery/site",), "read", "ghs_live", runtime.store.clock() + 3600)
        runtime.github.tokens["activation"] = [token]
        second = SandboxDispatcher(runtime, Box(_sandbox_config(tmp_path)), {},
                                   mcp_url="http://127.0.0.1:9/mcp")
        with pytest.raises(FirmError, match="another execution host owns this firm"):
            second.__enter__()
        assert runtime.mac.attached
        assert runtime.github.tokens == {"activation": [token]}
        assert revoked == []
    assert not runtime.mac.attached
    assert revoked == ["ghs_live"]


# The launcher leaves its host running on purpose and drops the Popen, so Python warns.
@pytest.mark.filterwarnings("ignore:subprocess .* is still running:ResourceWarning")
def test_detached_launcher_returns_reconnects_and_keeps_child_output_alive(tmp_path, monkeypatch):
    directory = tmp_path / "detached-firm"
    directory.mkdir(mode=0o700)
    make_runtime(tmp_path, store=Store(FirmDirectory(directory, create=True)))
    durable = directory / "durable"
    key_file = durable / "console-key"
    key_file.write_text("A" * 43, encoding="ascii")
    key_file.chmod(0o600)
    fake_child = tmp_path / "fake-child"
    fake_child.write_text(
        "#!/bin/sh\n"
        'directory="$4"\n'
        'cat > "$directory/durable/owner-host.json" <<EOF\n'
        '{"pid":$$,"mcp_port":8765,"console_port":8766,"firm_id":"test",'
        '"console_scope":"fake-scope"}\n'
        "EOF\n"
        'chmod 600 "$directory/durable/owner-host.json"\n'
        "sleep 0.3\n"
        "echo later stdout\n"
        'echo child-owned bounded log >> "$FIRM_OWNER_HOST_LOG"\n'
        "sleep 4\n",
        encoding="utf-8",
    )
    fake_child.chmod(0o700)
    monkeypatch.setattr(foreground.sys, "executable", str(fake_child))

    def alive(record, _durable):
        try:
            os.kill(record["pid"], 0)
            return True
        except OSError:
            return False

    monkeypatch.setattr(foreground, "_console_alive", alive)
    first = foreground.launch_local_host(
        directory,
        sandbox_config=config_file(directory),
        open_browser=False,
    )
    assert first["reused"] is False and first["request"] is None
    assert first["unlock_url"].endswith("/unlock/" + "A" * 43)
    # The child writes after the launcher returned; a write that killed it never logs.
    log = durable / foreground.HOST_LOG
    deadline = wall_time.monotonic() + 10
    while "child-owned bounded log" not in (log.read_text() if log.exists() else ""):
        assert wall_time.monotonic() < deadline, "the detached child never wrote its log"
        wall_time.sleep(0.05)
    assert os.kill(first["pid"], 0) is None
    second = foreground.launch_local_host(
        directory,
        sandbox_config=config_file(directory),
        open_browser=False,
    )
    assert second["reused"] is True and second["pid"] == first["pid"]
    os.killpg(first["pid"], signal.SIGTERM)


def _host_with_console(monkeypatch, runtime, config, owner):
    """Serve the firm as the detached host does, its console listening on a free port.

    Each time the stopped host waits for the owner, ``owner`` is called with how many
    waits there have been and the host's console app; a true answer closes the host,
    otherwise the wait goes on.
    """
    monkeypatch.setattr(foreground.Config, "load", lambda firm, path=None: config)
    monkeypatch.setattr(foreground, "Sandbox", Box)
    silent = OwnerNotifier(runner=lambda argv: None)
    monkeypatch.setattr(foreground, "OwnerNotifier", lambda: silent)
    monkeypatch.setattr(foreground, "time", SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setattr(sandbox_dispatcher, "ingest_public_profiles", lambda *args, **kwargs: None)
    apps = []
    build = foreground.build_console_app

    def keep(*args, **kwargs):
        apps.append(build(*args, **kwargs))
        return apps[-1]

    monkeypatch.setattr(foreground, "build_console_app", keep)
    consume = foreground.HostControl.consume
    waits = []

    def wait(control, timeout=1.0):
        waits.append(True)
        (app,) = apps
        if owner(len(waits), app):
            control.request_close()
        return consume(control, timeout)

    monkeypatch.setattr(foreground.HostControl, "consume", wait)
    # The guests are told the MCP port before it is bound, so it is a free one, not 0.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        mcp_port = probe.getsockname()[1]
    foreground.serve(
        runtime, sandbox_config=config_file(config.root), mcp_port=mcp_port, console_port=0,
        wait_for_resume=True,
    )


def _launch(directory):
    """``firm start DIRECTORY`` from another terminal: the launcher against the live host."""
    try:
        return foreground.launch_local_host(
            directory, sandbox_config=config_file(directory), open_browser=False
        )
    except FirmError as exc:
        return str(exc)


def _stop_whenever_running(monkeypatch, runtime, during=lambda: None):
    """Each tick of a running firm calls ``during`` and then drains it."""
    tick = foreground.SandboxDispatcher.tick

    def drain(dispatcher):
        if runtime.status()["state"] == "running":
            during()
            runtime.stop()
        return tick(dispatcher)

    monkeypatch.setattr(foreground.SandboxDispatcher, "tick", drain)


def test_firm_start_asks_the_live_host_of_a_stopped_firm_to_start_it(tmp_path, monkeypatch):
    """After `firm stop`, the host keeps its console up; `firm start` reconnects to it and
    the host starts the firm, as the console's Resume would."""
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)
    launches = []
    _stop_whenever_running(monkeypatch, runtime, lambda: launches.append(_launch(tmp_path)))

    def owner(waits, app):
        if waits == 1:
            launches.append(_launch(tmp_path))
        return waits > 1

    _host_with_console(monkeypatch, runtime, config, owner)
    assert (Box.latest.ups, Box.latest.downs) == (2, 2)
    # Running, it only reconnects; stopped, it asks; running again, it only reconnects.
    assert [(result["reused"], result["request"]) for result in launches] == [
        (True, None), (True, "start"), (True, None),
    ]
    assert {result["pid"] for result in launches} == {os.getpid()}
    assert runtime.status()["state"] == "stopped"


def test_firm_start_while_a_stop_drains_is_refused_and_asks_nothing(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)
    refused = []
    opened = []
    tick = foreground.SandboxDispatcher.tick
    monkeypatch.setattr(foreground.webbrowser, "open", opened.append)

    def drain_then_start(dispatcher):
        if runtime.status()["state"] == "running":
            runtime.stop()
            with pytest.raises(FirmError) as refusal:
                foreground.launch_local_host(tmp_path, sandbox_config=config_file(tmp_path))
            refused.append((runtime.status()["state"], str(refusal.value)))
        return tick(dispatcher)

    monkeypatch.setattr(foreground.SandboxDispatcher, "tick", drain_then_start)
    _host_with_console(monkeypatch, runtime, config, lambda waits, app: True)
    ((state, message),) = refused
    # The refusal says what to do, and names the console, where the cause and the forced
    # stop are; no browser is opened for it.
    assert state == "draining"
    assert "still stopping" in message and "firm stop --force" in message
    unlock = f"/unlock/{foreground.read_console_key(FirmDirectory(tmp_path).durable)}"
    assert unlock in message
    assert opened == []
    assert (Box.latest.ups, Box.latest.downs) == (1, 1)
    assert _start_requests(runtime) == []


def test_the_consoles_resume_makes_the_same_request_the_host_takes(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)
    _stop_whenever_running(monkeypatch, runtime)
    record = runtime.store.directory.durable / foreground.HOST_RECORD
    responses = []

    def resume(waits, app):
        if waits > 1:
            return True
        origin = f"http://127.0.0.1:{json.loads(record.read_text())['console_port']}"
        client = TestClient(app, base_url=origin)
        client.get(f"/unlock/{app.state.console_key}", follow_redirects=False)
        response = client.post(
            "/api/control/resume",
            headers={"Origin": origin, "Sec-Fetch-Site": "same-origin"},
            json={"operation_id": "op-resume"},
        )
        responses.append(response.status_code)
        return False

    _host_with_console(monkeypatch, runtime, config, resume)
    assert responses == [202]
    assert (Box.latest.ups, Box.latest.downs) == (2, 2)


def test_a_launching_host_answers_a_request_a_closed_host_left_with_one_start(
    tmp_path, monkeypatch
):
    """A request recorded just as the last host closed is the new host's own start: the
    firm boots once and nothing is left waiting."""
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)
    assert runtime.request_start() == {"status": "requested"}
    _stop_whenever_running(monkeypatch, runtime)
    _host_with_console(monkeypatch, runtime, config, lambda waits, app: True)
    assert (Box.latest.ups, Box.latest.downs) == (1, 1)
    assert _start_requests(runtime) == []


def test_a_stop_during_the_launching_hosts_preflight_cancels_its_start_cleanly(
    tmp_path, monkeypatch, capsys
):
    """The host's first start is a request like any other: `firm stop` before the start
    opens cancels it, nothing boots, and no failed start is reported. Shown for a firm a
    closed host left stopped, whose stop has nothing to drain, and for a new firm."""
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)
    with monkeypatch.context() as first:
        _stop_whenever_running(first, runtime)
        _host_with_console(first, runtime, config, lambda waits, app: True)
    assert Box.latest.ups == 1 and runtime.status()["state"] == "stopped"
    capsys.readouterr()

    preflight = foreground.SandboxDispatcher._preflight

    def stopped_during(dispatcher):
        preflight(dispatcher)
        assert runtime.stop()["state"] == "stopped"

    monkeypatch.setattr(foreground.SandboxDispatcher, "_preflight", stopped_during)
    _host_with_console(monkeypatch, runtime, config, lambda waits, app: True)
    assert Box.latest.ups == 0
    assert runtime.status()["state"] == "stopped"
    assert _start_requests(runtime) == []
    assert "startup failed" not in capsys.readouterr().out.lower()


def test_a_stop_during_a_new_firms_first_preflight_cancels_its_start(
    tmp_path, monkeypatch, capsys
):
    runtime = _runtime(tmp_path)
    config = _sandbox_config(tmp_path)
    preflight = foreground.SandboxDispatcher._preflight

    def stopped_during(dispatcher):
        preflight(dispatcher)
        runtime.stop()

    monkeypatch.setattr(foreground.SandboxDispatcher, "_preflight", stopped_during)
    _host_with_console(monkeypatch, runtime, config, lambda waits, app: True)
    assert Box.latest.ups == 0
    assert runtime.status()["state"] == "stopped"
    assert "startup failed" not in capsys.readouterr().out.lower()


def test_console_reconnect_probe_rejects_a_stale_or_different_http_service(tmp_path, monkeypatch):
    import json
    import urllib.error

    from firm_runtime.console_context import console_cookie_name, console_scope

    firm = FirmDirectory(tmp_path, create=True)
    key_file = firm.durable / "console-key"
    key_file.write_text("B" * 43, encoding="ascii")
    key_file.chmod(0o600)
    record = {
        "pid": os.getpid(),
        "mcp_port": 8765,
        "console_port": 8766,
        "firm_id": "expected-firm",
        "console_scope": console_scope(firm.database, "expected-firm"),
    }
    seen = {}

    def stale(request, timeout):
        seen["cookie"] = request.headers["Cookie"]
        raise urllib.error.HTTPError(request.full_url, 401, "unauthorized", {}, None)

    _patch_opener(monkeypatch, stale)
    assert foreground._console_alive(record, firm) is False
    assert seen["cookie"] == f"{console_cookie_name('127.0.0.1:8766')}={'B' * 43}"

    class Response:
        status = 200

        def __init__(self, firm_id, scope):
            self.firm_id, self.scope = firm_id, scope

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, _limit):
            return json.dumps(
                {"principal": "owner", "firm_id": self.firm_id, "console_scope": self.scope}
            ).encode()

    _patch_opener(monkeypatch, lambda request, timeout: Response("other-firm", "wrong-scope"))
    assert foreground._console_alive(record, firm) is False
    _patch_opener(
        monkeypatch, lambda request, timeout: Response("expected-firm", record["console_scope"])
    )
    assert foreground._console_alive(record, firm) is True


def _patch_opener(monkeypatch, open_request):
    """Replace the loopback opener's transport with a canned response."""
    import urllib.request

    from firm_runtime import loopback

    def build_opener(*handlers):
        (proxies,) = [h for h in handlers if isinstance(h, urllib.request.ProxyHandler)]
        assert proxies.proxies == {}
        assert any(isinstance(h, urllib.request.HTTPRedirectHandler) for h in handlers)
        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(loopback.urllib.request, "build_opener", build_opener)


def test_console_probe_never_sends_the_owner_cookie_to_a_proxy_in_the_environment(
    tmp_path, monkeypatch
):
    """With every proxy variable naming a listener and no ``no_proxy``, the probe still
    goes straight to the console, and nothing reaches the listener."""
    import http.server

    from firm_runtime.console_context import console_scope

    firm = FirmDirectory(tmp_path, create=True)
    key_file = firm.durable / "console-key"
    key_file.write_text("P" * 43, encoding="ascii")
    key_file.chmod(0o600)
    with socket.socket() as stand_in:
        stand_in.bind(("127.0.0.1", 0))
        stand_in.listen()
        stand_in.settimeout(0.2)
        proxy = f"http://127.0.0.1:{stand_in.getsockname()[1]}"
        for name in ("http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.setenv(name, proxy)
            monkeypatch.setenv(name.upper(), proxy)
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        record = {
            "pid": os.getpid(), "mcp_port": 8765, "console_port": 0, "firm_id": "expected-firm",
            "console_scope": console_scope(firm.database, "expected-firm"),
        }
        session = {
            "principal": "owner", "firm_id": "expected-firm",
            "console_scope": record["console_scope"],
        }
        cookies = []

        class Console(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                cookies.append(self.headers.get("Cookie"))
                body = json.dumps(session).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return None

        server = http.server.HTTPServer(("127.0.0.1", 0), Console)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            record["console_port"] = server.server_address[1]
            assert foreground._console_alive(record, firm) is True
        finally:
            server.shutdown()
            server.server_close()
        assert len(cookies) == 1 and cookies[0].endswith("=" + "P" * 43)
        with pytest.raises(TimeoutError):
            stand_in.accept()[0].close()  # Nothing reached the proxy.


def test_the_loopback_opener_only_ever_asks_this_hosts_own_port():
    from firm_runtime.loopback import open_loopback

    for port in (0, 65536, "8766", True, None):
        with pytest.raises(ValueError, match="port"):
            open_loopback(port, "/api/session", timeout=0.1)
    for path in ("api/session", "@evil.example/", "", b"/api"):
        with pytest.raises(ValueError, match="path"):
            open_loopback(8766, path, timeout=0.1)


def test_console_probe_does_not_follow_a_redirect_with_the_owner_cookie(tmp_path):
    import http.server

    from firm_runtime.console_context import console_scope

    firm = FirmDirectory(tmp_path, create=True)
    key_file = firm.durable / "console-key"
    key_file.write_text("D" * 43, encoding="ascii")
    key_file.chmod(0o600)
    cookies = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            cookies.append((self.path, self.headers.get("Cookie")))
            if self.path == "/api/session":
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()
                return
            body = json.dumps({"principal": "owner"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return None

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        record = {
            "pid": os.getpid(),
            "mcp_port": 8765,
            "console_port": port,
            "firm_id": "expected-firm",
            "console_scope": console_scope(firm.database, "expected-firm"),
        }
        assert foreground._console_read(record, firm, "/api/session") is None
    finally:
        server.shutdown()
        server.server_close()
    assert [path for path, _ in cookies] == ["/api/session"]


def test_private_reads_refuse_links_shared_modes_and_malformed_keys(tmp_path):
    from firm_runtime.console_context import read_console_key

    durable = tmp_path / "durable"
    durable.mkdir()
    record = durable / foreground.HOST_RECORD
    value = {
        "pid": 1, "mcp_port": 1, "console_port": 2, "firm_id": "f", "console_scope": "s",
    }
    record.write_text(json.dumps(value))
    record.chmod(0o600)
    assert foreground._read_host_record(record) == value
    record.chmod(0o644)
    assert foreground._read_host_record(record) is None
    record.chmod(0o600)
    linked = durable / "linked.json"
    linked.symlink_to(record)
    assert foreground._read_host_record(linked) is None

    key_file = durable / "console-key"
    key_file.write_text("short", encoding="ascii")
    key_file.chmod(0o600)
    assert read_console_key(durable) is None
    key_file.write_text("E" * 43 + "\n", encoding="ascii")
    assert read_console_key(durable) == "E" * 43
    key_file.chmod(0o640)
    assert read_console_key(durable) is None


def test_cloned_firm_record_cannot_reconnect_to_the_source_console(tmp_path, monkeypatch):
    from firm_runtime.console_context import console_scope

    source = FirmDirectory(tmp_path / "source-firm", create=True)
    clone = FirmDirectory(tmp_path / "cloned-firm", create=True)
    key = "C" * 43
    for firm in (source, clone):
        key_file = firm.durable / "console-key"
        key_file.write_text(key, encoding="ascii")
        key_file.chmod(0o600)
    record = {
        "pid": os.getpid(),
        "mcp_port": 8765,
        "console_port": 8766,
        "firm_id": "same-firm-id",
        "console_scope": console_scope(source.database, "same-firm-id"),
    }
    contacted = []
    _patch_opener(monkeypatch, lambda request, timeout: contacted.append(request) or None)
    assert foreground._console_alive(record, clone) is False
    assert contacted == []


def test_bounded_host_log_rotates_owner_only_and_refuses_symlinks(tmp_path):
    path = tmp_path / "owner-host.log"
    path.parent.chmod(0o700)
    stream = foreground.BoundedHostLog(path)
    stream.write("x" * foreground.HOST_LOG_MAX)
    stream.write("y")
    stream.close()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_text() == "y"
    assert path.with_name(path.name + ".1").stat().st_size == foreground.HOST_LOG_MAX

    path.unlink()
    target = tmp_path / "target"
    target.write_text("untouched")
    path.symlink_to(target)
    stream = foreground.BoundedHostLog(path)
    with pytest.raises(OSError):
        stream.write("blocked")
    assert target.read_text() == "untouched"


def test_a_resource_sample_that_raises_a_bug_does_not_end_the_host_loop(
    tmp_path, monkeypatch, caplog
):
    """The loop samples resources outside its step guards, over a real Sandbox; a builtin
    leaving that read is logged with its traceback, and every later pass still runs."""
    runtime = _runtime(tmp_path / "host")
    with simulated_sandbox(tmp_path / "sandbox", monkeypatch) as (box, guest):
        reads = []

        def defective():
            reads.append(True)
            raise TypeError("'list' object is not a mapping")

        monkeypatch.setattr(box, "resources", defective)
        observer = foreground.AnalysisObserver(runtime.store, box)
        passes = []

        def tick():
            passes.append(True)
            observer.sampled_resources_at = None  # every pass samples, not once a minute
            if len(passes) == 3:
                runtime.stop()

        def start(answering):
            # The host's start answers the request it made for itself as it launched.
            assert answering and _take_start_request(runtime)
            return runtime.start()

        dispatcher = SimpleNamespace(start=start, tick=tick, stop=runtime.stop)
        monkeypatch.setattr(foreground, "time", SimpleNamespace(sleep=lambda seconds: None))
        loop = foreground._HostLoop(runtime, box, dispatcher, observer,
                                    HostControl(runtime.stop), wait_for_resume=False)
        loop.run()
    assert len(passes) == 3 and len(reads) == 3
    assert runtime.status()["state"] == "stopped"
    assert "Resource sample failed" in caplog.text and "TypeError" in caplog.text
