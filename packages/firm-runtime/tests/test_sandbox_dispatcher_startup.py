"""Opening and closing the dispatcher host, startup workspaces and infrastructure state."""

import threading
from types import SimpleNamespace

import dispatcher_test_support
import pytest
from dispatcher_test_support import host, launch

from firm_runtime.errors import FirmError
from firm_runtime.runtime import Runtime
from firm_runtime.sandbox_dispatcher import MappingProviderPool, SandboxDispatcher
from firm_runtime.store import OWNER, Store
from firm_runtime.workspaces import sandbox_role_id
from firm_sandbox import Organization, SandboxUnavailable

# The shared fixture, bound here so pytest collects it for this module.
system = dispatcher_test_support.system


def test_opening_creates_the_firm_lock_directory_the_sandbox_can_lock(system):
    from firm_sandbox.locking import lifecycle_locked

    runtime, box, _ = system
    with host(system):
        assert box.config.locks.stat().st_mode & 0o777 == 0o700
        with lifecycle_locked(box.config.locks, exclusive=True):
            pass


def test_ready_admission_and_http_gate_do_not_wait_for_unrelated_file_provision(
    system, monkeypatch
):
    from starlette.testclient import TestClient

    from firm_runtime.mcp_http import build_http_app
    from firm_runtime.workspaces import provision_runtime_role

    runtime, box, _ = system
    files = box.file_server
    entered, release, timed_out = (threading.Event() for _ in range(3))
    original = files.run

    def delayed(request):
        if any("org/unrelated/work" in step.get("directories", []) for step in request["steps"]):
            entered.set()
            if not release.wait(3):
                timed_out.set()
        return original(request)

    errors = []

    def unrelated_provision():
        try:
            files.provision("r-unrelated", Organization("unrelated"))
        except BaseException as exc:
            errors.append(exc)

    with host(system) as dispatcher:
        dispatcher.start()
        provision_runtime_role(runtime.store, box.config.root, "founder", files=files)
        monkeypatch.setattr(files, "run", delayed)
        thread = threading.Thread(target=unrelated_provision)
        thread.start()
        try:
            assert entered.wait(2)
            (invocation,) = dispatcher.tick()
            app = build_http_app(
                runtime, allowed_hosts=["testserver"], allowed_origins=["http://testserver"]
            )
            with TestClient(app) as client:
                response = client.post(
                    "/activation/start", headers={"Authorization": f"Bearer {invocation.token}"}
                )
            assert response.status_code == 200
            assert not timed_out.is_set()
            assert not release.is_set()
        finally:
            release.set()
            thread.join(timeout=2)
            assert not thread.is_alive()
            for future in dispatcher._launches.values():
                future.result(timeout=2)
        assert not errors


@pytest.mark.parametrize("mixed", [False, True])
def test_start_prepares_existing_workspaces_before_the_first_guest_gate(system, monkeypatch, mixed):
    from starlette.testclient import TestClient

    from firm_runtime.mcp_http import build_http_app
    from firm_runtime.workspaces import provision_runtime_role

    runtime, box, provider = system
    manager = runtime.lifecycle.hire(
        "founder", "engineering", "Build", "codex", request_id="eng"
    )["employee_id"]
    child = runtime.lifecycle.hire(
        manager, "api", "Build API", "codex", request_id="api"
    )["employee_id"]
    if mixed:
        provision_runtime_role(runtime.store, box.config.root, "founder", files=box.file_server)
    entered, release = threading.Event(), threading.Event()
    provisioned, errors = [], []
    original = box.file_server.run

    def delayed(request):
        for step in request["steps"]:
            if step["action"] == "provision":
                provisioned.extend(step["directories"])
                if "org/founder/engineering/api/work" in step["directories"]:
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError("test did not release workspace preparation")
        return original(request)

    monkeypatch.setattr(box.file_server, "run", delayed)
    with host(system) as dispatcher:
        thread = threading.Thread(target=lambda: _record_error(errors, dispatcher.start))
        thread.start()
        try:
            assert entered.wait(2)
            assert not box.invocations
            assert not provider.requests
            with runtime.store.read() as db:
                infrastructure = db.execute(
                    "SELECT infrastructure_state FROM execution_host"
                ).fetchone()[0]
                assert infrastructure == "starting"
            release.set()
            thread.join(timeout=3)
            assert not thread.is_alive()
            assert not errors
            assert box.file_server._ready_roles == {"r-founder", sandbox_role_id(manager),
                                                    sandbox_role_id(child)}
            before = list(provisioned)
            invocations = dispatcher.tick()
            assert len(invocations) == 2
            app = build_http_app(
                runtime, allowed_hosts=["testserver"], allowed_origins=["http://testserver"]
            )
            with TestClient(app) as client:
                for invocation in invocations:
                    response = client.post(
                        "/activation/start", headers={"Authorization": f"Bearer {invocation.token}"}
                    )
                    assert response.status_code == 200
            assert provisioned == before
        finally:
            release.set()
            thread.join(timeout=3)
            assert not thread.is_alive()
            for future in dispatcher._launches.values():
                future.result(timeout=2)


def test_restarting_ready_workspaces_does_not_provision_them_again(system, monkeypatch):
    runtime, box, _ = system
    runtime.lifecycle.hire("founder", "engineering", "Build", "codex", request_id="eng")
    with host(system) as dispatcher:
        dispatcher.start()
        dispatcher.stop(force=True)
        dispatcher.tick()

        def unexpected(*args, **kwargs):
            raise AssertionError("ready startup workspaces must not be reprovisioned")

        monkeypatch.setattr(box.file_server, "provision", unexpected)
        dispatcher.start()
        assert len(dispatcher.tick()) == 2


def test_startup_reconciles_retired_runs_before_replacement_and_skips_inactive_roles(
    system, monkeypatch
):
    runtime, box, provider = system
    old = runtime.lifecycle.hire(
        "founder", "engineering", "Build", "codex", request_id="old"
    )["employee_id"]
    with host(system) as dispatcher:
        dispatcher.start()
        invocations = dispatcher.tick()
        for future in dispatcher._launches.values():
            future.result(timeout=2)
        for invocation in invocations:
            runtime.begin_execution(invocation.token)
        old_workspace = box.file_server.tree / box.file_server.workspace_path(sandbox_role_id(old))
        saved = old_workspace / "work.txt"
        saved.write_text("preserved work")
    runtime.lifecycle.fire("founder", old, reason="Replace", request_id="fire-old")
    replacement = runtime.lifecycle.hire(
        "founder", "engineering", "Build again", "codex", request_id="new"
    )["employee_id"]
    paused = runtime.lifecycle.hire(
        "founder", "paused", "Wait", "codex", request_id="paused"
    )["employee_id"]
    runtime.owner.stop_role(OWNER, paused, "pause")
    retired = runtime.lifecycle.hire(
        "founder", "retired", "Finished", "codex", request_id="retired"
    )["employee_id"]
    runtime.lifecycle.fire("founder", retired, reason="Finished", request_id="fire-retired")
    reopened = Runtime(Store.scratch(runtime.store.path))
    provisioned = []
    original = box.file_server.provision

    def record(role_id, *args, **kwargs):
        provisioned.append(role_id)
        return original(role_id, *args, **kwargs)

    monkeypatch.setattr(box.file_server, "provision", record)
    with host((reopened, box, provider)) as dispatcher:
        dispatcher.start()
        assert provisioned == [sandbox_role_id(replacement)]
        assert reopened.status()["active"] == []
        with reopened.store.read() as db:
            for invocation in invocations:
                activation = reopened.activation(db, invocation.activation_id)
                assert activation["state"] == "interrupted"
                expected = "owner_stop" if invocation.employee_id == old else "host_restart"
                assert activation["failure_category"] == expected
        archived = box.file_server.workspace_path(sandbox_role_id(old))
        assert archived.startswith("org/.retired/")
        assert (box.file_server.tree / archived / "work.txt").read_text() == "preserved work"
        assert box.file_server.workspace_path(sandbox_role_id(replacement)) == (
            "org/founder/engineering/work"
        )
        assert box.file_server.workspace_path(sandbox_role_id(paused)) is None
        assert box.file_server.workspace_path(sandbox_role_id(retired)) is None


@pytest.mark.parametrize("already_running", [False, True])
def test_startup_workspace_failure_closes_admission(system, monkeypatch, already_running):
    runtime, box, provider = system
    if already_running:
        runtime.start()

    def fail(*args, **kwargs):
        raise SandboxUnavailable("workspace guest is unreachable")

    monkeypatch.setattr(box.file_server, "provision", fail)
    with host(system) as dispatcher:
        with pytest.raises(FirmError, match="workspace guest is unreachable"):
            dispatcher.start()
        assert runtime.status()["state"] == "stopping"
        assert not provider.requests
        assert not box.invocations
        assert dispatcher.tick() == []
        assert runtime.status()["state"] == "stopped"


def test_a_start_that_fails_after_the_vms_booted_is_one_failed_step_of_the_host(
    system, monkeypatch, capsys
):
    """A locked database in start is the start's one named failure, never the host's: the
    host stays up with the booted VMs, shows the failure and forces a stop."""
    import sqlite3

    from firm_runtime.foreground import HostControl, _HostLoop
    from firm_runtime.sandbox_dispatcher import HostStepFailed

    runtime, box, _ = system
    with host(system) as dispatcher:
        def locked():
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(dispatcher, "reconcile", locked)
        started = dispatcher.start
        failures = []

        def start(**options):
            try:
                return started(**options)
            except HostStepFailed as exc:
                failures.append(exc)
                raise

        monkeypatch.setattr(dispatcher, "start", start)
        control = HostControl(dispatcher.stop)
        loop = _HostLoop(runtime, box, dispatcher, SimpleNamespace(sample=lambda: None),
                         control, wait_for_resume=True)
        with runtime.store.transaction() as db:  # the host's own start, as it launches
            db.execute("INSERT INTO start_request VALUES(1,0)")
        loop._step()
        assert [str(failure) for failure in failures] == ["OperationalError: database is locked"]
        assert box.live, "the VMs booted before the start failed"
        assert loop.startup_failure == "Firm startup failed: OperationalError: database is locked"
        assert "VM shutdown before allowing retry" in control.startup_error()
        assert "Firm startup failed: OperationalError" in capsys.readouterr().out
        assert runtime.status()["state"] == "stopping"
        monkeypatch.undo()
        dispatcher.tick()
        assert runtime.status()["state"] == "stopped" and not box.live


def test_a_stop_that_cannot_be_recorded_is_the_stops_one_named_failure(system, monkeypatch):
    import sqlite3

    from firm_runtime.sandbox_dispatcher import HostStepFailed

    runtime, _, _ = system
    with host(system) as dispatcher:
        dispatcher.start()

        def locked(force=False):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(runtime, "stop", locked)
        with pytest.raises(HostStepFailed, match="OperationalError: database is locked"):
            dispatcher.stop(force=True)
        monkeypatch.undo()
        assert runtime.status()["state"] == "running"
        dispatcher.stop(force=True)
        dispatcher.tick()


@pytest.mark.parametrize("settle_stop", [False, True])
def test_stop_during_workspace_preparation_never_reopens_admission(
    system, monkeypatch, settle_stop
):
    from firm_runtime import sandbox_dispatcher

    runtime, box, provider = system
    entered, release = threading.Event(), threading.Event()
    errors = []
    original = sandbox_dispatcher.ensure_runtime_role

    def delayed(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        if not release.wait(5):
            raise TimeoutError("test did not release workspace preparation")
        return result

    monkeypatch.setattr(sandbox_dispatcher, "ensure_runtime_role", delayed)
    with host(system) as dispatcher:
        thread = threading.Thread(target=lambda: _record_error(errors, dispatcher.start))
        thread.start()
        try:
            assert entered.wait(2)
            dispatcher.stop(force=True)
            if settle_stop:
                dispatcher.tick()
                assert runtime.status()["state"] == "stopped"
            release.set()
            thread.join(timeout=3)
            assert not thread.is_alive()
            assert len(errors) == 1
            assert isinstance(errors[0], FirmError)
            assert "startup was interrupted" in str(errors[0])
            assert runtime.status()["state"] != "running"
            assert not provider.requests
            assert not box.invocations
            assert dispatcher.tick() == []
            assert runtime.status()["state"] == "stopped"
        finally:
            release.set()
            thread.join(timeout=3)
            assert not thread.is_alive()


@pytest.mark.parametrize("force", [False, True])
def test_unknown_infrastructure_state_never_settles_execution_as_stopped(system, force):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        box.infrastructure_status = lambda: {"running": None, "state": "recovery_required"}
        if force:
            dispatcher.stop(force=True)
        with pytest.raises(FirmError, match="recovery|shutdown is not confirmed"):
            dispatcher.tick()
        with runtime.store.read() as db:
            assert (
                db.execute(
                    "SELECT state FROM activations WHERE activation_id=?",
                    (invocation.activation_id,),
                ).fetchone()[0]
                == "running"
            )
        assert runtime.status()["state"] != "stopped"


def test_a_healthy_probe_clears_the_unknown_state_a_failed_one_recorded(system):
    runtime, box, _ = system

    def recorded():
        with runtime.store.read() as db:
            return db.execute("SELECT infrastructure_state FROM execution_host").fetchone()[0]

    with host(system) as dispatcher:
        dispatcher.start()
        healthy = box.infrastructure_status
        box.infrastructure_status = lambda: {"running": None, "state": "recovery_required"}
        with pytest.raises(FirmError, match="recovery"):
            dispatcher.tick()
        assert recorded() == "unknown"
        box.infrastructure_status = healthy
        dispatcher.tick()
        assert recorded() == "running"


def test_start_marks_vm_starting_before_slow_sandbox_up_and_stop_wins(system):
    runtime, box, _ = system
    box.block_up = True
    errors = []
    try:
        with host(system) as dispatcher:
            thread = threading.Thread(target=lambda: _record_error(errors, dispatcher.start))
            thread.start()
            assert box.up_started.wait(timeout=2)
            with runtime.store.read() as db:
                state = db.execute("SELECT infrastructure_state FROM execution_host").fetchone()[0]
                assert state == "starting"
            runtime.stop()
            assert runtime.status()["state"] == "draining"
            box.release_up.set()
            thread.join(timeout=2)
            assert len(errors) == 1
            assert isinstance(errors[0], FirmError)
            assert runtime.status()["state"] != "running"
            dispatcher.tick()
            assert runtime.status()["state"] == "stopped"
    finally:
        box.release_up.set()


def _record_error(errors, function):
    try:
        function()
    except BaseException as exc:
        errors.append(exc)


def test_single_host_covers_database_and_sandbox(system, tmp_path):
    runtime, box, provider = system
    with host(system), pytest.raises(FirmError, match="another"):
        with host(system):
            pass


def test_rejected_second_host_preserves_live_workspace_storage(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        founder = launch(dispatcher, runtime)
        with pytest.raises(FirmError, match="another"):
            with host(system):
                pass
        assert runtime.discovery.files is box.file_server
        child = runtime.tools(founder.token).hire("new-report", "Do work", "hire")
        assert child["employee_id"] == "e1"
        assert (box.file_server.tree / box.file_server.workspace_path("r-e1")).is_dir()
    assert runtime.lifecycle.provision_role is None
    assert runtime.discovery.files is None


def _hooks(runtime):
    return {
        "provision_role": runtime.lifecycle.provision_role,
        "layout_for": runtime.lifecycle.layout_for,
        "discovery": runtime.discovery.files,
        "messaging": runtime.messaging.files,
        "hosts": runtime.hosts.sandbox,
        "summaries": runtime.summary_service.provider,
    }


def test_closing_the_host_restores_every_runtime_hook_and_offline_hiring(system):
    runtime, box, provider = system
    before = _hooks(runtime)
    runner = SimpleNamespace(close=lambda: None, pending_launches=set)
    with SandboxDispatcher(
        runtime,
        box,
        MappingProviderPool(runtime, {"codex": provider}, summary_runner=runner),
        mcp_url="http://127.0.0.1:9000/mcp",
    ) as dispatcher:
        during = _hooks(runtime)
        assert all(during[name] is not before[name] for name in before)
        assert during["summaries"] is runner
    after = _hooks(runtime)
    assert all(after[name] is before[name] for name in before)
    assert dispatcher._pool is None and dispatcher._summary_runner is None
    assert dispatcher._subscription_events == {} and dispatcher._hooks == []
    # The offline default layout is back, so hiring works with no host open.
    hired = runtime.lifecycle.hire("founder", "offline", "Work", request_id="offline")
    assert hired["employee_id"]


def test_a_failed_open_restores_hooks_and_releases_pool_and_locks(system, monkeypatch):
    from firm_runtime import sandbox_dispatcher

    runtime, box, provider = system
    before = _hooks(runtime)

    def broken(_runtime):
        raise RuntimeError("catalog unavailable")

    monkeypatch.setattr(sandbox_dispatcher, "role_tool_catalog", broken)
    failing = host(system)
    with pytest.raises(RuntimeError, match="catalog unavailable"):
        failing.__enter__()
    assert _hooks(runtime) == before
    assert failing._pool is None and failing._host_lock is None and failing._hooks == []
    monkeypatch.undo()
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
