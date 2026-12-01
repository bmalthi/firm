import json
import sqlite3
import subprocess
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from runtime_test_support import (
    AGY_FIXTURES,
    AGY_QUOTA_SENTENCE,
    FakeProvider,
    FakeSandbox,
    agy_quota_stream,
    agy_stream,
    encode,
    make_runtime,
)

from firm_runtime import claude_provider
from firm_runtime.errors import FirmError
from firm_runtime.provider_contract import (
    ProviderSetupError,
    ProviderUsage,
    SubscriptionObservation,
)
from firm_runtime.runtime import Runtime
from firm_runtime.sandbox_dispatcher import (
    SandboxDispatcher,
    _MappingProviderPool,
    _offered_catalog,
)
from firm_runtime.store import OWNER, Store
from firm_runtime.workspaces import grants_for, sandbox_role_id, sandbox_run_id
from firm_sandbox import Layout, Organization, Run, RunSpec


@pytest.fixture
def system(tmp_path):
    runtime = make_runtime(
        tmp_path,
        {
            "max_active": 2,
            "staffing": False,
            "founder_profile": "codex",
            "profiles": {"codex": {}},
        },
        mandate="Do useful work",
        store=Store.scratch(tmp_path / "runtime" / "firm.sqlite3"),
    )
    box = FakeSandbox(tmp_path / "sandbox")
    provider = FakeProvider()
    return runtime, box, provider


def host(system):
    runtime, box, provider = system
    return SandboxDispatcher(runtime, box, {"codex": provider}, mcp_url="http://127.0.0.1:9000/mcp")


def launch(dispatcher, runtime):
    (invocation,) = dispatcher.tick()
    for future in dispatcher._launches.values():
        future.result(timeout=2)
    # Simulate the guest launcher's authenticated handshake, not an owner-side start guess.
    runtime.begin_execution(invocation.token)
    dispatcher.tick()
    return invocation


def test_agy_missing_catalog_consumes_bounded_attempts_and_names_mcp_hold(system):
    runtime, box, provider = system
    provider.name = "agy"
    now = [runtime.store.clock()]
    runtime.store.clock = lambda: now[0]
    with host(system) as dispatcher:
        dispatcher.start()
        for attempt in range(1, 5):
            invocation = launch(dispatcher, runtime)
            box.complete(sandbox_run_id(invocation.activation_id))
            assert dispatcher.tick() == []
            with runtime.store.read() as db:
                result = runtime._activation(db, invocation.activation_id)
                role = runtime.store.role(db, invocation.employee_id)
            assert result["state"] == "failed"
            assert result["failure_category"] == "transient"
            assert result["failure"] == "provider: mcp_connection_unavailable"
            assert role["attempt_count"] == attempt
            if attempt < 4:
                assert role["retry_at"] > now[0]
                now[0] = role["retry_at"]
        assert role["hold_reason"] == "attempts_exhausted"
        with runtime.store.read() as db:
            notices = db.execute(
                "SELECT body FROM messages "
                "WHERE body LIKE 'Employee work requires manager action\n\n%'"
            ).fetchall()
        assert len(notices) == 1 and "Firm MCP connection" in notices[0][0]


def test_agy_resume_requires_this_activations_catalog_receipt(system):
    runtime, box, provider = system
    provider.name = "agy"
    with host(system) as dispatcher:
        dispatcher.start()
        first = launch(dispatcher, runtime)
        runtime.record_mcp_catalog(first.token)
        box.complete(sandbox_run_id(first.activation_id))
        assert dispatcher.tick() == []
        with runtime.store.read() as db:
            assert runtime._activation(db, first.activation_id)["state"] == "completed"
        runtime.owner.send_mail(OWNER, [first.employee_id], "Continue", request_id="resume-catalog")
        second = launch(dispatcher, runtime)
        assert second.session_id == first.session_id
        box.complete(sandbox_run_id(second.activation_id))
        assert dispatcher.tick() == []
        with runtime.store.read() as db:
            assert runtime._activation(db, second.activation_id)["state"] == "failed"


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
                activation = reopened._activation(db, invocation.activation_id)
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
        raise OSError("workspace guest is unreachable")

    monkeypatch.setattr(box.file_server, "provision", fail)
    with host(system) as dispatcher:
        with pytest.raises(FirmError, match="workspace guest is unreachable"):
            dispatcher.start()
        assert runtime.status()["state"] == "stopping"
        assert not provider.requests
        assert not box.invocations
        assert dispatcher.tick() == []
        assert runtime.status()["state"] == "stopped"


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


def test_launch_handoff_shutdown_and_real_session_resume(system):
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        first = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.complete(run_id)
        dispatcher.tick()
        runtime.owner.send_mail(OWNER, ["founder"], "New work", request_id="mail")
        second = launch(dispatcher, runtime)
        assert provider.resumed == [None, "native-session"]
        assert second.session_id == first.session_id
        runtime.tools(second.token).handoff("Next task", "continue", "handoff")
        dispatcher.stop()
        second_run = list(box.invocations)[-1]
        box.complete(second_run)
        dispatcher.tick()
        assert runtime.status()["state"] == "stopped"
        assert not box.live
        assert dispatcher.tick() == []
        dispatcher.start()
        third = launch(dispatcher, runtime)
        assert third.session_id != second.session_id
        assert provider.resumed[-1] is None
        dispatcher.stop(force=True)
        dispatcher.tick()
        assert not box.live


def test_role_launch_request_carries_catalog_and_llm_capabilities(system):
    runtime, box, provider = system
    with runtime.store.transaction() as db:
        config = runtime.store.config(db)
        config["llm"]["max_concurrent"] = 4
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
    with host(system) as dispatcher:
        dispatcher.start()
        call = launch(dispatcher, runtime)
        (request,) = provider.requests
        assert request.invocation is call
        assert request.role_id == sandbox_role_id(call.employee_id)
        assert request.run_id == sandbox_run_id(call.activation_id)
        assert request.mcp_url == "http://127.0.0.1:9000/mcp"
        assert request.provider_session_id is None
        expected = tuple(
            tool["name"]
            for tool in _offered_catalog(
                dispatcher._tool_catalog, {"mac": False, "github": False}
            )
        )
        assert request.offered_tools == expected
        assert "task" not in request.offered_tools
        assert "request_access" in request.offered_tools
        assert "create_repository" not in request.offered_tools
        assert not any(t.startswith(("mac_", "desktop_")) for t in request.offered_tools)
        assert call.context["capabilities"]["llm"] == []
        assert call.context["capabilities"]["llm_max_concurrent"] == 4


def usage_row(runtime):
    with runtime.store.read() as db:
        return dict(
            db.execute("SELECT memory_peak_bytes,cpu_usec,oom_kills FROM sandbox_runs").fetchone()
        )


def test_a_completed_run_stores_what_its_slice_used(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.usage = {"memory_peak_bytes": 734003200, "cpu_usec": 9500000, "oom_kills": 0}
        box.complete(run_id)
        dispatcher.tick()
    assert usage_row(runtime) == box.usage


def test_settlement_stores_usage_without_reclaim(system):
    runtime, box, _ = system
    box.usage = {"cpu_usec": 500}
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.complete(run_id)
        dispatcher.tick()
    with runtime.store.read() as db:
        row = db.execute("SELECT * FROM sandbox_run_settlements").fetchone()
        assert row["run_id"] == run_id
        assert json.loads(row["usage_json"]) == box.usage
        assert "reclaim_json" not in row.keys()


def test_unresolved_slice_keeps_admission_until_cleanup_retries_successfully(system, monkeypatch):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.complete(run_id)
        original_status = box._status
        monkeypatch.setattr(
            box, "_status", lambda state: {**original_status(state), "unresolved": True}
        )
        monkeypatch.setattr(box, "stop", lambda run: box.status(run))
        with pytest.raises(FirmError, match="cleanup"):
            dispatcher.reconcile()
        assert runtime.status()["active"][0]["activation_id"] == invocation.activation_id
        with runtime.store.read() as db:
            assert json.loads(db.execute("SELECT usage_json FROM sandbox_run_settlements")
                              .fetchone()[0]) == box.usage
        monkeypatch.setattr(box, "_status", original_status)
        dispatcher.reconcile()
        assert runtime.status()["active"] == []


def test_a_run_whose_cleanup_is_unresolved_does_not_starve_the_runs_after_it(
    system, monkeypatch
):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        stuck = launch(dispatcher, runtime)
        runtime.lifecycle.hire("founder", "engineering", "Build", "codex", request_id="eng")
        healthy = launch(dispatcher, runtime)
        stuck_run, healthy_run = (
            sandbox_run_id(stuck.activation_id), sandbox_run_id(healthy.activation_id)
        )
        # The stuck run is registered first, so reconciliation polls it first.
        assert [row["run_id"] for row in dispatcher._records()] == [stuck_run, healthy_run]
        box.complete(stuck_run)
        box.complete(healthy_run)
        original_status = box._status
        monkeypatch.setattr(box, "_status", lambda state: {
            **original_status(state), "unresolved": state[0].run_id == stuck_run,
        })
        monkeypatch.setattr(box, "stop", lambda run: box.status(run))
        with pytest.raises(FirmError, match="cleanup"):
            dispatcher.reconcile()
        with runtime.store.read() as db:
            assert runtime._activation(db, healthy.activation_id)["state"] == "completed"
            assert runtime._activation(db, stuck.activation_id)["state"] == "running"
        monkeypatch.setattr(box, "_status", original_status)
        dispatcher.reconcile()
        assert runtime.status()["active"] == []


@pytest.mark.parametrize("condition", [
    "eligible", "recent_host", "recent_guest", "active_host", "active_guest",
    "unresolved", "wrong_generation", "wrong_role", "unknown", "lost_log", "short_log",
    "remove_failed", "boot_interrupted", "record_failed",
    "tool_parse_failed", "tool_write_failed", "usage_parse_failed", "usage_write_failed",
])
def test_journal_pruning_requires_recorded_finished_execution(system, monkeypatch, condition):
    from firm_runtime.sandbox_dispatcher import RUN_JOURNAL_RETENTION

    runtime, box, provider = system
    removed = []
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.complete(run_id)
        dispatcher.tick()
        provider.parse_tool_calls = lambda logs: {"Bash": 3}
        provider.parse_usage = lambda logs: ProviderUsage(input_tokens=120, source="journal")
        old = runtime.store.clock() - RUN_JOURNAL_RETENTION - 1
        box.ended[run_id] = old
        box.usage = {"memory_peak_bytes": 500, "cpu_usec": 200, "oom_kills": 0}
        with runtime.store.transaction() as db:
            if condition != "recent_host":
                db.execute("UPDATE activations SET finished_at=? WHERE activation_id=?",
                           (old, invocation.activation_id))
            if condition == "active_host":
                db.execute("UPDATE activations SET state='running' WHERE activation_id=?",
                           (invocation.activation_id,))
            if condition in {"wrong_generation", "wrong_role"}:
                column = "vm_generation" if condition == "wrong_generation" else "role_id"
                db.execute(f"UPDATE sandbox_runs SET {column}='other'")
        inventory = box.inventory()
        run, info = inventory[run_id]
        if condition == "recent_guest":
            info["ended"] = runtime.store.clock()
        if condition == "active_guest":
            info["running"] = True
        if condition == "unresolved":
            info["unresolved"] = True
        if condition == "boot_interrupted":
            info.pop("ended")
            info["interrupted"] = True
        if condition == "unknown":
            inventory = {"unknown": (Run(run.role_id, "unknown", run.vm_generation), info)}
        if condition == "lost_log":
            monkeypatch.setattr(box, "logs", lambda *a, **kw: (_ for _ in ()).throw(OSError()))
        if condition == "short_log":
            monkeypatch.setattr(box, "logs", lambda *a, **kw: b"short")
        if condition == "record_failed":
            def fail_record(*args):
                raise sqlite3.OperationalError("host database unavailable")
            monkeypatch.setattr(dispatcher, "_record_settlement", fail_record)
        if condition in {"tool_parse_failed", "usage_parse_failed"}:
            def fail_parse(logs):
                raise ValueError("unexpected provider event")
            attribute = "parse_tool_calls" if condition == "tool_parse_failed" else "parse_usage"
            monkeypatch.setattr(provider, attribute, fail_parse)
        if condition in {"tool_write_failed", "usage_write_failed"}:
            def fail_write(*args, **kwargs):
                raise sqlite3.OperationalError("host database unavailable")
            attribute = ("record_tool_calls" if condition == "tool_write_failed"
                         else "record_usage")
            monkeypatch.setattr(runtime, attribute, fail_write)

        def remove(run):
            # Nothing guest-side disappears until the host transaction commits.
            assert usage_row(runtime) == box.usage
            with runtime.store.read() as db:
                receipt = db.execute("SELECT * FROM sandbox_run_settlements WHERE run_id=?",
                                     (run.run_id,)).fetchone()
                assert json.loads(receipt["usage_json"]) == box.usage
                assert db.execute("SELECT calls FROM activation_tool_calls").fetchone()[0] == 3
                assert db.execute("SELECT input_tokens FROM activation_usage").fetchone()[0] == 120
            removed.append(run.run_id)
            if condition == "remove_failed":
                raise OSError("disconnected")
            del box.invocations[run.run_id]

        monkeypatch.setattr(box, "remove", remove, raising=False)
        dispatcher._next_journal_sweep = 0
        dispatcher._prune_run_journals(inventory)
        assert removed == (
            [run_id] if condition in {"eligible", "remove_failed", "boot_interrupted"} else []
        )
        dispatcher._prune_run_journals(inventory)
        assert len(removed) <= 1  # Sweep is hourly, not on every scheduler tick.
        assert invocation.activation_id not in dispatcher._logs


@pytest.mark.parametrize("cause", ["host_restart", "owner_stop", "timeout"])
def test_journal_backfills_logless_completion_without_changing_live_state(
    system, monkeypatch, cause,
):
    from firm_runtime.sandbox_dispatcher import RUN_JOURNAL_RETENTION

    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.complete(run_id)
        row = {**dispatcher._records(active_only=True)[0], "stop_cause": cause}
        run, info = box.inventory()[run_id]
        with monkeypatch.context() as patch:
            def unavailable(*args, **kwargs):
                raise OSError("log unavailable at completion")
            patch.setattr(box, "logs", unavailable)
            dispatcher._finish_run(row, run, info)
        with runtime.store.read() as db:
            assert runtime._activation(db, invocation.activation_id)["finished_at"] is not None
            assert db.execute("SELECT COUNT(*) FROM activation_usage").fetchone()[0] == 0
        provider.parse_tool_calls = lambda logs: {"Bash": 7}
        provider.parse_usage = lambda logs: ProviderUsage(input_tokens=321, source="journal")
        provider.parse_subscription = lambda logs: pytest.fail("historical subscription replay")
        old = runtime.store.clock() - RUN_JOURNAL_RETENTION - 1
        box.ended[run_id] = old
        with runtime.store.transaction() as db:
            db.execute("UPDATE activations SET finished_at=? WHERE activation_id=?",
                       (old, invocation.activation_id))
            db.execute("UPDATE context_sessions SET current_context_tokens=999,observed_at=?",
                       (runtime.store.clock(),))
        with runtime.store.read() as db:
            before = [dict(r) for r in db.execute("SELECT * FROM context_sessions")]
            sessions = [dict(r) for r in db.execute("SELECT * FROM provider_sessions")]
        removed = []
        monkeypatch.setattr(box, "remove", removed.append, raising=False)
        dispatcher._next_journal_sweep = 0
        dispatcher._prune_run_journals(box.inventory())
        assert removed == [run]
        with runtime.store.read() as db:
            observed = db.execute("SELECT * FROM activation_usage").fetchone()
            assert observed["input_tokens"] == 321 and observed["observed_at"] == old
            assert db.execute("SELECT calls FROM activation_tool_calls").fetchone()[0] == 7
            assert [dict(r) for r in db.execute("SELECT * FROM context_sessions")] == before
            assert [dict(r) for r in db.execute("SELECT * FROM provider_sessions")] == sessions


def test_host_restart_collects_usage_without_replaying_subscription(system):
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
    run_id = next(iter(box.invocations))
    box.invocations[run_id][2] = b"old usage and allowance events"
    provider.parse_usage = lambda logs: ProviderUsage(input_tokens=123, source="journal")
    provider.parse_subscription = lambda logs: pytest.fail("old allowance refreshed after restart")
    reopened = Runtime(Store.scratch(runtime.store.path))
    with host((reopened, box, provider)) as dispatcher:
        assert dispatcher._subscription_events == {}
        dispatcher.reconcile()
        with reopened.store.read() as db:
            assert reopened._activation(db, invocation.activation_id)["state"] == "interrupted"
            assert db.execute("SELECT input_tokens FROM activation_usage").fetchone()[0] == 123


def test_journal_sweep_includes_recorded_summaries_but_protects_inflight(system, monkeypatch):
    from firm_runtime.sandbox_dispatcher import RUN_JOURNAL_RETENTION
    from firm_runtime.summaries import summary_role_id

    runtime, box, _ = system
    old = runtime.store.clock() - RUN_JOURNAL_RETENTION - 1
    run = Run(summary_role_id("summary-one"), "summary-one", "generation")
    with runtime.store.transaction() as db:
        db.execute("INSERT INTO summary_runs(run_id,started_at,finished_at,state,input_bytes) "
                   "VALUES(?,?,?,'summarized',10)", (run.run_id, old - 20, old))
    inventory = {run.run_id: (run, {"running": False, "ended": old, "usage": {"cpu_usec": 10}})}
    removed = []
    monkeypatch.setattr(box, "remove", removed.append, raising=False)
    with host(system) as dispatcher:
        monkeypatch.setattr(runtime.summary_service, "inflight", lambda: {run.run_id})
        dispatcher._prune_run_journals(inventory)
        assert removed == []
        monkeypatch.setattr(runtime.summary_service, "inflight", set)
        dispatcher._next_journal_sweep = 0
        dispatcher._prune_run_journals(inventory)
        assert removed == [run]
        with runtime.store.read() as db:
            assert db.execute("SELECT usage_json FROM sandbox_run_settlements").fetchone()[0] == (
                '{"cpu_usec": 10}'
            )


def test_a_stopped_run_stores_the_usage_the_stop_read(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        box.usage = {"memory_peak_bytes": 1048576, "cpu_usec": 42, "oom_kills": 1}
        runtime.owner.stop_role(OWNER, invocation.employee_id, "stop-role")
        dispatcher.tick()
    assert usage_row(runtime) == box.usage


def test_a_run_without_a_reading_stores_nothing(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        box.complete(next(iter(box.invocations)))
        dispatcher.tick()
    assert usage_row(runtime) == {"memory_peak_bytes": None, "cpu_usec": None, "oom_kills": None}


def test_running_provider_logs_update_context_before_completion(system):
    runtime, box, provider = system
    provider.parse_usage = lambda logs: (
        ProviderUsage(
            current_context_tokens=7_000,
            high_water_context_tokens=7_000,
            provider_context_window=10_000,
            input_tokens=100,
            output_tokens=20,
            native_compactions=0,
            source="fake_live_stream",
            resolved_model="reported-model",
        )
        if logs
        else None
    )
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.invocations[run_id][2] = b'{"type":"structured-usage"}\n'
        dispatcher.tick()
        assert box.status(box.invocations[run_id][0])["running"]
        observed = runtime.usage_diagnostics()["activations"]
        assert observed[0]["activation_id"] == invocation.activation_id
        assert observed[0]["current_context_tokens"] == 7_000
        assert observed[0]["source"] == "fake_live_stream"
        assert observed[0]["resolved_model"] == "reported-model"
        dispatcher.stop(force=True)
        dispatcher.tick()


def tool_calls(runtime):
    with runtime.store.read() as db:
        return {
            row["activation_id"]: (row["tool"], row["calls"])
            for row in db.execute("SELECT * FROM activation_tool_calls")
        }


def test_terminal_collection_tallies_the_tools_the_work_period_called(system):
    runtime, box, provider = system
    seen = []
    provider.parse_tool_calls = lambda logs: seen.append(logs) or {"Bash": 4, "Edit": 1}
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        # A running period is not collected yet, so nothing is tallied from a partial log.
        dispatcher.tick()
        assert tool_calls(runtime) == {}
        box.complete(next(iter(box.invocations)))
        dispatcher.tick()
    with runtime.store.read() as db:
        assert dict(db.execute("SELECT tool,calls FROM activation_tool_calls")) == {
            "Bash": 4,
            "Edit": 1,
        }
        assert {r[0] for r in db.execute("SELECT activation_id FROM activation_tool_calls")} == {
            invocation.activation_id
        }
    assert seen


def test_a_changed_provider_log_shape_leaves_the_period_untallied(system):
    runtime, box, provider = system

    def broken(logs):
        raise ValueError("unexpected event shape")

    provider.parse_tool_calls = broken
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        box.complete(next(iter(box.invocations)))
        dispatcher.tick()
    assert tool_calls(runtime) == {}
    with runtime.store.read() as db:
        assert runtime._activation(db, invocation.activation_id)["state"] == "completed"


def test_a_failed_tally_write_leaves_the_period_untallied_and_the_tick_whole(system, monkeypatch):
    runtime, box, provider = system
    provider.parse_tool_calls = lambda logs: {"Bash": 1}

    def refuse(activation_id, tally):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(runtime, "record_tool_calls", refuse)
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        box.complete(next(iter(box.invocations)))
        dispatcher.tick()
    assert tool_calls(runtime) == {}
    with runtime.store.read() as db:
        assert runtime._activation(db, invocation.activation_id)["state"] == "completed"


def test_streamed_allowance_is_recorded_once_per_event_for_the_bound_account(system, monkeypatch):
    runtime, box, provider = system
    provider.parse_subscription = lambda logs: (
        SubscriptionObservation(logs.decode(), ({"window": "five_hour"},)) if logs else None
    )
    recorded = []
    bound = {"account_id": "acct", "profile": "codex", "provider": None, "settings_json": "{}"}
    monkeypatch.setattr(runtime.accounts, "binding", lambda db, session: bound)
    monkeypatch.setattr(
        runtime.accounts,
        "record_subscription",
        lambda *args, **kwargs: recorded.append((args, kwargs)),
    )
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        # Naming a session on the first event stops the no-session-yet path from
        # re-parsing later ticks, so appending the second event (a run's log only
        # ever grows) does not hand it an invalid, concatenated JSON document.
        box.invocations[run_id][2] = b'{"event": 1, "session": "native-session"}'
        dispatcher.tick()
        dispatcher.tick()
        box.invocations[run_id][2] += b'{"event": 2}'
        dispatcher.tick()
        assert [record[0] for record in recorded] == [
            ("acct", [{"window": "five_hour"}]),
            ("acct", [{"window": "five_hour"}]),
        ]
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_an_allowance_the_store_refuses_does_not_fail_the_tick(system, monkeypatch):
    runtime, box, provider = system
    provider.parse_subscription = lambda logs: (
        SubscriptionObservation("line:0", ({"window": "five_hour"},)) if logs else None
    )
    bound = {"account_id": "acct", "profile": "codex", "provider": None, "settings_json": "{}"}
    monkeypatch.setattr(runtime.accounts, "binding", lambda db, session: bound)

    def refuse(*args, **kwargs):
        "\ud800".encode()

    monkeypatch.setattr(runtime.accounts, "record_subscription", refuse)
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        box.complete(next(iter(box.invocations)))
        dispatcher.tick()
        with runtime.store.read() as db:
            assert runtime._activation(db, invocation.activation_id)["state"] == "completed"
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_default_timeout_stops_silent_role_after_30_minutes(system):
    runtime, box, _ = system
    now = [runtime.store.clock()]
    runtime.store.clock = lambda: now[0]
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        now[0] += 1799
        dispatcher.tick()
        assert not box.stops
        now[0] += 1
        dispatcher.tick()
        assert len(box.stops) == 1
        with runtime.store.read() as db:
            result = runtime._activation(db, invocation.activation_id)
        assert result["state"] == "failed"
        assert result["failure"] == "execution inactivity timeout expired"


def test_a_run_that_completes_between_inventory_and_polling_finishes_completed(system):
    runtime, box, _ = system
    now = [runtime.store.clock()]
    runtime.store.clock = lambda: now[0]
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        row = dispatcher._records(active_only=True)[0]
        # The snapshot this poll works from is taken while the run is still going.
        run, stale_info = box.inventory()[run_id]
        now[0] = row["deadline"]
        box.complete(run_id)  # It writes its last output and exits right after that.
        box.status_calls = 0
        dispatcher._poll_run(row, run, stale_info)
        assert box.status_calls == 1  # One extra call, only on this rare path.
        with runtime.store.read() as db:
            result = runtime._activation(db, invocation.activation_id)
        assert result["state"] == "completed"
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_output_arriving_between_inventory_and_polling_refreshes_the_deadline(system):
    runtime, box, _ = system
    now = [runtime.store.clock()]
    runtime.store.clock = lambda: now[0]
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        row = dispatcher._records(active_only=True)[0]
        run, stale_info = box.inventory()[run_id]
        now[0] = row["deadline"]
        # New output was written after the snapshot but before this poll reads it.
        box.invocations[run_id][2] = b'{"progress": "still working"}'
        box.status_calls = 0
        dispatcher._poll_run(row, run, stale_info)
        assert box.status_calls == 1
        with runtime.store.read() as db:
            activation = runtime._activation(db, invocation.activation_id)
            refreshed_deadline = db.execute(
                "SELECT deadline FROM sandbox_runs WHERE activation_id=?",
                (invocation.activation_id,),
            ).fetchone()[0]
        assert activation["state"] == "running"
        assert refreshed_deadline > row["deadline"]
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_a_genuinely_silent_run_past_its_deadline_still_times_out(system):
    runtime, box, _ = system
    now = [runtime.store.clock()]
    runtime.store.clock = lambda: now[0]
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        row = dispatcher._records(active_only=True)[0]
        run, stale_info = box.inventory()[run_id]
        now[0] = row["deadline"]
        dispatcher._poll_run(row, run, stale_info)
        assert len(box.stops) == 1
        with runtime.store.read() as db:
            result = runtime._activation(db, invocation.activation_id)
        assert result["state"] == "failed"
        assert result["failure"] == "execution inactivity timeout expired"


def test_a_deadline_the_clock_crosses_mid_poll_is_not_claimed_without_a_refresh(system):
    """One clock reading decides the poll, so the claim never runs ahead of the refresh."""
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        row = dispatcher._records(active_only=True)[0]
        run, stale_info = box.inventory()[run_id]
        # Before the deadline when the poll starts, past it on every later reading.
        readings = iter([row["deadline"] - 1])
        runtime.store.clock = lambda: next(readings, row["deadline"] + 60)
        box.complete(run_id)  # It finished after the snapshot; only a refresh would see that.
        box.status_calls = 0
        dispatcher._poll_run(row, run, stale_info)
        assert box.status_calls == 0 and not box.stops
        with runtime.store.read() as db:
            assert runtime._activation(db, invocation.activation_id)["state"] == "running"
        # The next tick sees the passed deadline, refreshes, and settles it by its own exit.
        dispatcher.tick()
        with runtime.store.read() as db:
            assert runtime._activation(db, invocation.activation_id)["state"] == "completed"
        assert not box.stops
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_a_run_that_completes_between_the_refresh_and_the_stop_is_not_a_timeout(system):
    runtime, box, _ = system
    now = [runtime.store.clock()]
    runtime.store.clock = lambda: now[0]
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        row = dispatcher._records(active_only=True)[0]
        run, stale_info = box.inventory()[run_id]
        now[0] = row["deadline"]

        def stop(run, timeout=0):
            # The guest finds the run already exited by itself and reports that exit.
            box.stops.append(run)
            box.complete(run_id)
            return box.status(run)

        box.stop = stop
        dispatcher._poll_run(row, run, stale_info)
        assert len(box.stops) == 1
        with runtime.store.read() as db:
            result = runtime._activation(db, invocation.activation_id)
        assert result["state"] == "completed"
        dispatcher.stop(force=True)
        dispatcher.tick()


@pytest.mark.parametrize("activity", ["output", "peek", "read"])
def test_role_activity_allows_work_beyond_total_timeout(system, monkeypatch, activity):
    runtime, box, provider = system
    if activity == "output":
        # A run's log only ever grows, so each step below appends rather than
        # replaces it; by the last step that is no longer one valid JSON
        # document, and only its size matters here, not its content.
        provider.parse_result = lambda logs, exit_code: SimpleNamespace(
            provider_session_id=None, success=False, error=SimpleNamespace(kind="process_exit")
        )
    now = [runtime.store.clock()]
    runtime.store.clock = lambda: now[0]
    monkeypatch.setattr(runtime.messaging, "read", lambda *args, **kwargs: {})
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        for step in range(4):
            now[0] += 1700
            if activity == "output":
                box.invocations[run_id][2] += json.dumps({"step": step}).encode()
            elif activity == "peek":
                runtime.tools(invocation.token).peek()
            else:
                runtime.tools(invocation.token).read("m1", summarize=True)
            dispatcher.tick()
            assert not box.stops
        # Over 113 minutes of work, then 30 minutes of silence.
        now[0] += 1800
        dispatcher.tick()
        assert len(box.stops) == 1


def test_activity_digest_catches_same_length_different_content(system):
    """record_activity hashes content rather than length; exercised directly,

    since a tick reads a log only from its remembered offset, so two
    same-length readings it could observe are never anything but identical.
    """
    from firm_runtime.execution_activity import record_activity

    runtime, box, _ = system
    now = [runtime.store.clock()]
    runtime.store.clock = lambda: now[0]
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)

        def deadline():
            with runtime.store.read() as db:
                return db.execute(
                    "SELECT deadline FROM sandbox_runs WHERE activation_id=?",
                    (invocation.activation_id,),
                ).fetchone()[0]

        first = deadline()
        now[0] += 100
        record_activity(runtime.store, invocation.activation_id, output=b"aaaa")
        second = deadline()
        assert second > first
        now[0] += 100
        # Same length, different content: a length-only check would miss this.
        record_activity(runtime.store, invocation.activation_id, output=b"bbbb")
        assert deadline() > second
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_polling_incoming_mail_and_invalid_tokens_do_not_refresh_activity(system):
    runtime, box, _ = system
    now = [runtime.store.clock()]
    runtime.store.clock = lambda: now[0]
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.invocations[run_id][2] = b'{"session":"native-session"}'
        dispatcher.tick()
        for step in range(1, 4):
            now[0] += 600
            runtime.status()
            runtime.authenticate(invocation.token)  # Authorization inspection is not a tool call.
            runtime.owner.send_mail(OWNER, ["founder"], "Update", request_id=f"mail-{step}")
            with pytest.raises(FirmError, match="invalid"):
                runtime.tools("invalid-token").peek()
            dispatcher.tick()
        assert len(box.stops) == 1


def test_host_restart_preserves_activity_history_without_resuming_role(system):
    runtime, box, provider = system
    now = [runtime.store.clock()]
    runtime.store.clock = lambda: now[0]
    with SandboxDispatcher(
        runtime,
        box,
        {"codex": provider},
        mcp_url="http://127.0.0.1:9000/mcp",
        execution_timeout=60,
    ) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        now[0] += 50
        box.invocations[run_id][2] = b'{"session":"native-session"}'
        dispatcher.tick()
    with runtime.store.read() as db:
        before = dict(
            db.execute(
                "SELECT activation_id,idle_timeout,output_digest FROM sandbox_runs"
            ).fetchone()
        )
        deadline = db.execute("SELECT deadline FROM sandbox_runs").fetchone()["deadline"]
    recovered = Runtime(Store.scratch(runtime.store.path, clock=runtime.store.clock))
    with host((recovered, box, provider)) as dispatcher:
        dispatcher.reconcile()
        assert len(box.stops) == 1
        with recovered.store.read() as db:
            assert (
                dict(
                    db.execute(
                        "SELECT activation_id,idle_timeout,output_digest FROM sandbox_runs"
                    ).fetchone()
                )
                == before
            )
            row = db.execute("SELECT deadline,stop_cause FROM sandbox_runs").fetchone()
            assert row["deadline"] == deadline
            assert row["stop_cause"] == "host_restart"


def test_recent_activity_does_not_prevent_owner_hard_stop(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        runtime.tools(invocation.token).peek()
        dispatcher.stop(force=True)
        dispatcher.tick()
        assert not box.live
        with runtime.store.read() as db:
            result = runtime._activation(db, invocation.activation_id)
        assert result["state"] == "interrupted"
        assert result["failure_category"] == "owner_stop"


def test_firm_stopping_keeps_a_timeout_already_claimed(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        with runtime.store.transaction() as db:
            db.execute(
                "UPDATE sandbox_runs SET stop_cause='timeout' WHERE activation_id=?",
                (invocation.activation_id,),
            )
        # Reconciliation that sees the firm stopping does not rewrite the claimed cause.
        runtime.stop(force=True)
        dispatcher.reconcile()
        with runtime.store.read() as db:
            row = db.execute(
                "SELECT stop_cause FROM sandbox_runs WHERE activation_id=?",
                (invocation.activation_id,),
            ).fetchone()
        assert row["stop_cause"] == "timeout"
        assert len(box.stops) == 1


def test_activity_refreshes_only_the_calling_role(system):
    runtime, box, _ = system
    now = [runtime.store.clock()]
    runtime.store.clock = lambda: now[0]
    with host(system) as dispatcher:
        dispatcher.start()
        founder = launch(dispatcher, runtime)
        runtime.tools(founder.token).hire("analyst", "Do useful work", "hire")
        analyst = launch(dispatcher, runtime)
        now[0] += 1790
        runtime.tools(analyst.token).peek()
        now[0] += 10
        dispatcher.tick()
        with runtime.store.read() as db:
            assert runtime._activation(db, founder.activation_id)["state"] == "failed"
            assert runtime._activation(db, analyst.activation_id)["state"] == "running"
        assert len(box.stops) == 1


def test_stop_rejects_guest_start_during_inflight_launch(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        (reserved,) = dispatcher.tick()
        dispatcher.stop(force=True)
        with pytest.raises(FirmError, match="closed"):
            runtime.begin_execution(reserved.token)
        for future in dispatcher._launches.values():
            future.result(timeout=2)
        dispatcher.tick()
        assert runtime.status()["state"] == "stopped"
        assert box.force_downs
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["birth_delivered"] == 0
            assert runtime.store.role(db, "founder")["attempt_count"] == 0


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


def test_already_exited_gate_refusal_during_drain_is_owner_stop(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        (reserved,) = dispatcher.tick()
        for future in dispatcher._launches.values():
            future.result(timeout=2)
        dispatcher.stop()
        box.gate_refused(next(iter(box.invocations)))
        dispatcher.tick()

        assert runtime.status()["state"] == "stopped"
        with runtime.store.read() as db:
            activation = runtime._activation(db, reserved.activation_id)
            assert activation["failure_category"] == "owner_stop"
            assert runtime.store.role(db, "founder")["attempt_count"] == 0


def test_non_gate_prestart_exit_during_drain_remains_a_failure(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        (reserved,) = dispatcher.tick()
        for future in dispatcher._launches.values():
            future.result(timeout=2)
        dispatcher.stop()
        box.complete(next(iter(box.invocations)), success=False, session=None)
        dispatcher.tick()

        with runtime.store.read() as db:
            activation = runtime._activation(db, reserved.activation_id)
            assert activation["failure_category"] == "unknown"
            assert runtime.store.role(db, "founder")["attempt_count"] == 1


def test_hard_stop_stops_inventoried_launch_before_future_resolves(system):
    runtime, box, _ = system
    box.block_start = True
    box.resurrect_on_release = True
    try:
        with host(system) as dispatcher:
            dispatcher.start()
            (reserved,) = dispatcher.tick()
            assert box.start_created.wait(timeout=2)
            assert not dispatcher._launches[reserved.activation_id].done()

            dispatcher.stop(force=True)
            dispatcher.tick()

            assert box.force_downs
            assert len(runtime.status()["active"]) == 1
            assert runtime.status()["state"] == "stopping"
            assert not box.live  # VM is off, but the unresolved launch retains its reservation.
            with pytest.raises(FirmError, match="pending launch"):
                dispatcher.start()

            box.release_start.set()
            dispatcher._launches[reserved.activation_id].result(timeout=2)
            dispatcher.tick()
            assert runtime.status()["state"] == "stopped"
            assert not box.live
            assert box.force_downs >= 3
    finally:
        box.release_start.set()


def test_provider_setup_failure_closes_admission_without_spending_attempt(system):
    runtime, box, provider = system
    provider.setup_error = "credential contents must never reach the owner error"
    with host(system) as dispatcher:
        dispatcher.start()
        with pytest.raises(FirmError, match="provider setup failed") as failure:
            dispatcher.tick()
        assert "credential contents" not in str(failure.value)
        assert runtime.status()["state"] == "draining"
        assert runtime.status()["active"] == []
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0

        assert dispatcher.tick() == []
        assert runtime.status()["state"] == "stopped"
        assert not box.live


def with_account(runtime):
    with runtime.store.transaction() as db:
        config = runtime.store.config(db)
        config["accounts"] = {
            "main": {"provider": "codex", "max_active": 1, "auth_file": "/missing/main"}
        }
        config["profiles"]["codex"] = {
            "provider": "codex", "model": "test", "effort": "low", "accounts": ["main"],
        }
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))


def auth_failure(code):
    error = SimpleNamespace(kind="result_error", category="auth", code=code)
    return lambda *_: SimpleNamespace(provider_session_id="native-1", success=False, error=error)


def activations(runtime):
    with runtime.store.read() as db:
        return [dict(r) for r in db.execute("SELECT * FROM activations ORDER BY rowid")]


def finish_run(dispatcher, box):
    box.complete(next(reversed(box.invocations)))
    assert dispatcher.tick() == []


def test_setup_auth_error_opens_an_account_incident_with_its_code_and_keeps_attempts(system):
    runtime, box, provider = system
    with_account(runtime)

    def refuse(*args, **kwargs):
        raise ProviderSetupError(
            category="auth", code="credential_refresh_rejected", message="refresh was rejected"
        )

    provider.build_spec = refuse
    with host(system) as dispatcher:
        dispatcher.start()
        assert dispatcher.tick() == []
        (incident,) = runtime.accounts.status()["incidents"]
        assert (incident["scope"], incident["dependency"]) == ("account", "main")
        assert incident["code"] == "credential_refresh_rejected"
        assert incident["repair"] == "sign_in"
        (activation,) = activations(runtime)
        assert activation["failure"] == "setup: credential_refresh_rejected"
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0
        assert dispatcher.tick() == [] and len(activations(runtime)) == 1


def test_cleared_auth_incident_lets_the_same_session_and_account_finish_the_work(system):
    runtime, box, provider = system
    with_account(runtime)
    provider.parse_result = auth_failure("invalid_api_key")
    with host(system) as dispatcher:
        dispatcher.start()
        first = launch(dispatcher, runtime)
        finish_run(dispatcher, box)
        (incident,) = runtime.accounts.status()["incidents"]
        assert incident["code"] == "invalid_api_key" and incident["dependency"] == "main"
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0
            account = runtime.accounts.binding(db, first.session_id)["account_id"]
        for _ in range(2):
            assert dispatcher.tick() == [] and len(activations(runtime)) == 1
        runtime.accounts.clear(OWNER, incident["incident_id"])
        provider.parse_result = lambda *_: SimpleNamespace(
            provider_session_id=None, success=True, error=None
        )
        second = launch(dispatcher, runtime)
        assert second.session_id == first.session_id and provider.resumed[-1] == "native-1"
        with runtime.store.read() as db:
            assert runtime.accounts.binding(db, second.session_id)["account_id"] == account
        finish_run(dispatcher, box)
        states = [a["state"] for a in activations(runtime)]
        assert states[-1] == "completed"
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0
            rows = db.execute("SELECT resolved_by FROM execution_incidents").fetchall()
        assert [r["resolved_by"] for r in rows] == ["owner"]


def test_a_still_broken_account_pauses_again_with_a_new_incident(system):
    runtime, box, provider = system
    with_account(runtime)
    provider.parse_result = auth_failure("invalid_api_key")
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        finish_run(dispatcher, box)
        (first,) = runtime.accounts.status()["incidents"]
        runtime.accounts.clear(OWNER, first["incident_id"])
        provider.parse_result = auth_failure("oauth_org_not_allowed")
        launch(dispatcher, runtime)
        finish_run(dispatcher, box)
        (second,) = runtime.accounts.status()["incidents"]
        assert second["incident_id"] != first["incident_id"]
        assert second["code"] == "oauth_org_not_allowed" and second["repair"] == "organization"
        count = len(activations(runtime))
        for _ in range(2):
            assert dispatcher.tick() == []
        assert len(activations(runtime)) == count == 2
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0


def test_setup_failure_names_firm_errors_and_only_the_kind_of_others(system):
    # A Firm error is written for the owner, so it is repeated; anything else may
    # hold credential material and only its type is named.
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()

        def fail(*args, **kwargs):
            raise FirmError("workspace provisioning failed: drive is unreachable")

        provider.build_spec = fail
        with pytest.raises(FirmError, match="drive is unreachable") as failure:
            dispatcher.tick()
        assert "provider setup failed (workspace provisioning failed" in str(failure.value)


def test_missing_execution_profile_uses_safe_setup_failure_path(system):
    runtime, box, _ = system
    dispatcher = SandboxDispatcher(runtime, box, {}, mcp_url="http://127.0.0.1:9000/mcp")
    with dispatcher:
        dispatcher.start()
        with pytest.raises(FirmError, match="provider setup failed"):
            dispatcher.tick()
        assert runtime.status()["state"] == "draining"
        assert runtime.status()["active"] == []
        dispatcher.tick()
        assert runtime.status()["state"] == "stopped"


def test_hard_stop_with_dead_network_waits_for_host_confirmation(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        box.unavailable = True
        box.refuse_down = True
        dispatcher.stop(force=True)
        with pytest.raises(FirmError, match="VM shutdown"):
            dispatcher.tick()
        assert runtime.status()["state"] == "stopping"
        assert len(runtime.status()["active"]) == 1
        box.refuse_down = False
        dispatcher.tick()
        assert runtime.status()["state"] == "stopped"
        assert not box.live
        assert box.force_downs == 2


def test_dead_network_during_drain_never_forces_vm_down(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        box.unavailable = True
        dispatcher.stop()
        with pytest.raises(OSError, match="engine unavailable"):
            dispatcher.tick()
        assert runtime.status()["state"] == "draining"
        assert box.live
        assert box.force_downs == 0
        box.unavailable = False
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_graceful_shutdown_requires_mac_cleanup_but_force_stop_does_not(system, monkeypatch):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()

        def unclean():
            assert box.live
            raise FirmError("Mac release is not confirmed")

        monkeypatch.setattr(runtime.mac, "drain", unclean)
        dispatcher.stop()
        with pytest.raises(FirmError, match="Mac release"):
            dispatcher.tick()
        assert box.live and box.force_downs == 0
        dispatcher.stop(force=True)
        dispatcher.tick()
        assert not box.live and box.force_downs == 1


def test_force_stop_does_not_query_an_unreachable_mac_station(system, monkeypatch):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        dispatcher.stop(force=True)

        def unreachable():
            raise AssertionError("Mac lease housekeeping must not run before forced VM shutdown")

        monkeypatch.setattr(runtime.mac, "refresh", unreachable)
        dispatcher.tick()
        assert not box.live and box.force_downs == 1


def test_mac_lease_reaches_the_sandbox_by_role_id_and_the_relay_by_lease_id(system):
    """Captures land in the role's workspace through the sandbox's file server."""
    runtime, box, _ = system
    acquired, connected = [], []

    class Connection:
        def usable(self):
            return True

        def request(self, op, **arguments):
            if op == "capture_window":
                return {"status": "ok", "png_base64": "iVBORw0K", **arguments}
            if op == "list_apps":
                return {"status": "ok", "apps": [{"pid": 7, "name": "TextEdit"}]}
            return {"status": "ok", "ready": True}

        def close(self):
            pass

    def mac_acquire(role_id, activation_id):
        acquired.append((role_id, activation_id))
        return {"lease_id": "lease-1", "station": 2, "ssh_host": "127.0.0.1",
                "ssh_port": 2223, "user": "firmstation2",
                "drive": "/Users/firmstation2/drive",
                "project_dir": "/Users/firmstation2/drive/org/founder/work",
                "scratch": "/Users/firmstation2/scratch"}

    def mac_connect(lease_id):
        connected.append(lease_id)
        return Connection()

    box.mac_acquire, box.mac_connect = mac_acquire, mac_connect
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        granted = runtime.mac.acquire(invocation.token)
        assert granted["status"] == "granted" and granted["station"] == 2
        assert runtime.mac.call(invocation.token, "status")["ready"] is True
        assert acquired == [(sandbox_role_id(invocation.employee_id), invocation.activation_id)]
        assert sandbox_role_id(invocation.employee_id) != invocation.employee_id
        assert connected == ["lease-1"]
        captured = runtime.mac.call(invocation.token, "capture_window", pid=7, window_id=3)
        workspace = box.file_server.workspace_path(sandbox_role_id(invocation.employee_id))
        assert captured["drive_path"].startswith(workspace + "/captures/")
        assert captured["drive_path"].endswith("-textedit.png")
        assert captured["mac_path"] == "/Users/firmstation2/drive/" + captured["drive_path"]
        assert (box.file_server.tree / captured["drive_path"]).read_bytes() == b"\x89PNG\r\n"
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_host_restart_interrupts_owned_execution_before_new_admission(system):
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        first = launch(dispatcher, runtime)
    reopened = Runtime(Store.scratch(runtime.store.path))
    with host((reopened, box, provider)) as dispatcher:
        dispatcher.start()
        assert len(box.invocations) == 1
        assert len(box.stops) == 1
        with reopened.store.read() as db:
            row = reopened._activation(db, first.activation_id)
            assert row["state"] == "interrupted"
            assert row["failure_category"] == "host_restart"


def test_grants_that_cannot_be_applied_at_restart_power_off_surviving_runs(system):
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
    reopened = Runtime(Store.scratch(runtime.store.path))

    def refuse(hosts):
        raise RuntimeError("Allowed hosts change incomplete: linux: not confirmed")

    box.set_allowed_hosts = refuse
    assert any(state[1] for state in box.invocations.values())  # survived the old host
    with host((reopened, box, provider)) as dispatcher:
        with pytest.raises(FirmError, match="could not be applied.*powered off"):
            dispatcher.start()
    assert box.live is False and box.force_downs == 1
    assert not any(state[1] for state in box.invocations.values())
    with reopened.store.read() as db:
        assert db.execute("SELECT infrastructure_state FROM execution_host").fetchone()[0] == (
            "unknown"
        )


def test_unavailable_engine_does_not_release_slots_or_kill_other_execution(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        box.unavailable = True
        with pytest.raises(OSError, match="unavailable"):
            dispatcher.tick()
        assert len(runtime.status()["active"]) == 1
        assert not box.stops
        box.unavailable = False
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_lost_start_response_is_reconciled_by_immutable_run_id(system):
    runtime, box, _ = system
    box.start_error_after_create = True
    with host(system) as dispatcher:
        dispatcher.start()
        (invocation,) = dispatcher.tick()
        for future in dispatcher._launches.values():
            with pytest.raises(OSError):
                future.result(timeout=2)
        runtime.begin_execution(invocation.token)
        dispatcher.tick()
        assert len(runtime.status()["active"]) == 1
        assert len(box.invocations) == 1
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_grants_separate_private_workspace_and_name_no_other_line(system):
    runtime, _, _ = system
    manager = runtime.lifecycle.hire("founder", "engineering", "Build", "codex", request_id="eng")
    peer = runtime.lifecycle.hire("founder", "finance", "Bill", "codex", request_id="fin")
    analyst = runtime.lifecycle.hire(
        manager["employee_id"], "api", "Build API", "codex", request_id="api"
    )
    grants = grants_for(runtime.store, analyst["employee_id"], Layout())
    assert grants.organization.address == "founder/engineering/api"
    assert grants.references["workspace"] == (
        "/home/firmrole/drive/org/founder/engineering/api/work"
    )
    assert peer["address"] not in str(grants.references)
    assert grants.references["private"] == Layout().private


@pytest.mark.parametrize("configured", [False, True])
def test_launch_adds_github_helper_and_identity_only_with_github(system, monkeypatch, configured):
    from firm_runtime import github

    runtime, box, provider = system
    if configured:
        monkeypatch.setattr(
            github,
            "connect",
            lambda settings: {
                "app_id": 1,
                "organization": "firmery",
                "installation_id": 42,
                "bot_login": "firmery-roles[bot]",
                "bot_user_id": 777,
            },
        )
        with runtime.store.read() as db:
            config = runtime.store.config(db)
        runtime.owner.configure(
            OWNER,
            {**config, "github": {"organization": "firmery"}},
        )
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
    spec = box.specs[sandbox_run_id(invocation.activation_id)]
    assert ("github-credential" in spec.secrets) is configured
    assert invocation.context["capabilities"]["github"] is configured
    offered = provider.requests[-1].offered_tools
    assert ("create_repository" in offered) is configured
    assert "request_access" in offered
    provenance_path = (
        runtime.store.path.parent
        / "inputs/activations"
        / invocation.activation_id
        / "provenance.json"
    )
    provenance = json.loads(provenance_path.read_text())
    assert tuple(t["name"] for t in provenance["offered_role_tools"]) == offered
    if configured:
        assert spec.env["FIRM_GITHUB_URL"] == "http://127.0.0.1:9000/github/token"
        assert spec.env["GIT_AUTHOR_NAME"] == spec.env["GIT_COMMITTER_NAME"] == "founder"
        assert spec.env["GIT_COMMITTER_EMAIL"] == "777+firmery-roles[bot]@users.noreply.github.com"
    else:
        assert not {"FIRM_GITHUB_URL", "GIT_AUTHOR_NAME"} & set(spec.env)


@pytest.mark.parametrize("mac_source", ["none", "image", "durable_vm"])
def test_launch_describes_the_mac_available_to_the_sandbox(system, mac_source):
    from dataclasses import replace

    runtime, box, provider = system
    configured = mac_source != "none"
    box.config = replace(
        box.config, mac_image=str(box.config.root / "image") if mac_source == "image" else None
    )
    box.mac = object() if configured else None
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
    assert invocation.context["capabilities"]["mac"] is configured
    offered = provider.requests[-1].offered_tools
    assert ("mac_acquire" in offered) is configured
    assert ("desktop_capture" in offered) is configured
    assert any(t.startswith(("mac_", "desktop_")) for t in offered) is configured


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


def test_role_stop_terminates_inflight_run_before_launch_call_resolves(system):
    runtime, box, _ = system
    box.block_start = True
    try:
        with host(system) as dispatcher:
            dispatcher.start()
            (reserved,) = dispatcher.tick()
            assert box.start_created.wait(timeout=2)
            runtime.owner.stop_role(OWNER, reserved.employee_id, "stop-role")
            dispatcher.tick()
            assert box.stops
            assert len(runtime.status()["active"]) == 1
            assert runtime.status()["state"] == "running"
            with pytest.raises(FirmError, match="confirm.*stopped"):
                runtime.owner.route(OWNER, reserved.employee_id, "codex", "premature-route")
            with pytest.raises(FirmError):
                runtime.begin_execution(reserved.token)
            box.release_start.set()
            dispatcher._launches[reserved.activation_id].result(timeout=2)
            dispatcher.tick()
            assert runtime.status()["active"] == []
            with runtime.store.read() as db:
                assert runtime.store.role(db, reserved.employee_id)["attempt_count"] == 0
                assert runtime.store.role(db, reserved.employee_id)["employment"] == "paused"
    finally:
        box.release_start.set()


def test_stop_during_provider_setup_cancels_unlaunched_reservation(system):
    runtime, box, provider = system
    build = provider.build_spec

    def stopped(*args, **kwargs):
        spec = build(*args, **kwargs)
        runtime.owner.stop_role(OWNER, "founder", "stop-during-setup")
        return spec

    provider.build_spec = stopped
    with host(system) as dispatcher:
        dispatcher.start()
        assert dispatcher.tick() == []
        assert box.invocations == {}
        assert runtime.status()["active"] == []
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0


@pytest.mark.parametrize("terminal", [False, True])
def test_log_timeout_keeps_reservation_and_allows_other_roles_to_reconcile(
    system, monkeypatch, terminal
):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        founder = launch(dispatcher, runtime)
        runtime.tools(founder.token).hire("analyst", "Work", "hire")
        analyst = launch(dispatcher, runtime)
        first_run, second_run = list(box.invocations)
        # Give the founder's log something new to fetch, so the read below is
        # genuinely attempted (and fails) instead of being skipped as unchanged.
        box.invocations[first_run][2] = b"partial output\n"
        box.complete(second_run)
        if terminal:
            box.complete(first_run)
        original = box.logs

        def logs(run, *, offset=0, until=None):
            if run.run_id == first_run:
                raise subprocess.TimeoutExpired("guest logs", 10)
            return original(run, offset=offset, until=until)

        monkeypatch.setattr(box, "logs", logs)
        with runtime.store.read() as db:
            deadline = db.execute(
                "SELECT deadline FROM sandbox_runs WHERE activation_id=?", (founder.activation_id,)
            ).fetchone()[0]
        dispatcher.tick()
        with runtime.store.read() as db:
            assert runtime._activation(db, founder.activation_id)["state"] == "running"
            assert runtime._activation(db, analyst.activation_id)["state"] == "completed"
            assert (
                db.execute(
                    "SELECT deadline FROM sandbox_runs WHERE activation_id=?",
                    (founder.activation_id,),
                ).fetchone()[0]
                == deadline
            )
        # Missing logs do not reset inactivity; confirmed stop can still settle it.
        if not terminal:
            runtime.store.clock = lambda: deadline + 1
            dispatcher.tick()
            with runtime.store.read() as db:
                assert (
                    runtime._activation(db, founder.activation_id)["failure"]
                    == "execution inactivity timeout expired"
                )
        else:
            monkeypatch.setattr(box, "logs", original)
            dispatcher.tick()
            with runtime.store.read() as db:
                assert runtime._activation(db, founder.activation_id)["state"] == "completed"


def test_idle_running_roles_cost_no_extra_calls_per_tick(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        founder = launch(dispatcher, runtime)
        runtime.tools(founder.token).hire("analyst", "Work", "hire")
        launch(dispatcher, runtime)
        box.status_calls = box.inventory_calls = 0
        box.log_calls.clear()
        dispatcher.tick()
        # One inventory call carries both roles' status; neither one is idle-polled
        # again, and neither has produced anything new for a log call to fetch.
        assert box.inventory_calls == 1
        assert box.status_calls == 0
        assert box.log_calls == []
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_a_role_with_new_output_is_read_from_its_remembered_offset(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        # A session established up front keeps later, non-JSON growth from being
        # eagerly re-parsed as a session probe.
        first_chunk = b'{"session": "native-session"}'
        box.invocations[run_id][2] = first_chunk
        box.log_calls.clear()
        dispatcher.tick()
        assert box.log_calls == [(run_id, 0)]
        box.invocations[run_id][2] += b"more output, not itself valid json"
        box.log_calls.clear()
        dispatcher.tick()
        assert box.log_calls == [(run_id, len(first_chunk))]
        box.log_calls.clear()
        dispatcher.tick()
        assert box.log_calls == []
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_accumulated_log_across_ticks_equals_the_full_log(system):
    runtime, box, provider = system
    seen = []

    def parse_result(logs, exit_code):
        seen.append(logs)
        return SimpleNamespace(provider_session_id=None, success=exit_code == 0, error=None)

    provider.parse_result = parse_result
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.invocations[run_id][2] = b"chunk one "
        dispatcher.tick()
        box.invocations[run_id][2] += b"chunk two "
        dispatcher.tick()
        full_log = box.invocations[run_id][2] + b"chunk three"
        box.invocations[run_id][1] = False
        box.invocations[run_id][2] = full_log
        box.invocations[run_id][3] = 0
        dispatcher.tick()
    assert seen[-1] == full_log
    with runtime.store.read() as db:
        assert runtime._activation(db, invocation.activation_id)["state"] == "completed"


def test_a_fresh_dispatcher_reads_an_established_log_from_zero_once(system):
    runtime, box, _ = system
    dispatcher = host(system)
    with dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.invocations[run_id][2] = b'{"partial": true}'
        dispatcher.tick()
        assert invocation.activation_id in dispatcher._logs
    # The process closed without a clean stop; the offset it had buffered must
    # not survive into the next time this same dispatcher opens.
    assert dispatcher._logs == {}
    box.log_calls.clear()
    with dispatcher:
        row = dispatcher._records(active_only=True)[0]
        run, info = box.inventory()[run_id]
        logs = dispatcher._read_logs(row, run, info)
        assert logs == box.invocations[run_id][2]
        assert box.log_calls == [(run_id, 0)]
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_log_buffer_is_dropped_on_host_restart_without_closing(system):
    """The same cleanup the fresh-dispatcher case relies on also runs on its own:

    a row already carrying ``host_restart`` (as a real reopen would leave it)
    is settled, and its buffer forgotten, without the dispatcher ever closing.
    """
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.invocations[run_id][2] = b'{"partial": true}'
        dispatcher.tick()
        assert invocation.activation_id in dispatcher._logs
        with runtime.store.transaction() as db:
            db.execute(
                "UPDATE sandbox_runs SET stop_cause='host_restart' WHERE activation_id=?",
                (invocation.activation_id,),
            )
        dispatcher.reconcile()
        assert invocation.activation_id not in dispatcher._logs
        with runtime.store.read() as db:
            result = runtime._activation(db, invocation.activation_id)
        assert result["failure_category"] == "host_restart"


def test_log_buffer_is_dropped_once_the_run_finishes(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        assert invocation.activation_id in dispatcher._logs
        box.complete(run_id)
        dispatcher.tick()
        assert invocation.activation_id not in dispatcher._logs


def test_log_buffer_is_dropped_when_a_run_goes_missing_from_inventory(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        assert invocation.activation_id in dispatcher._logs
        del box.invocations[run_id]
        dispatcher.reconcile()
        assert invocation.activation_id not in dispatcher._logs
    with runtime.store.read() as db:
        assert runtime._activation(db, invocation.activation_id)["state"] == "interrupted"


def test_malformed_codex_message_finishes_as_safe_failure(system, monkeypatch):
    from firm_runtime.codex_provider import parse_result

    runtime, box, provider = system
    monkeypatch.setattr(provider, "parse_result", parse_result)
    with host(system) as dispatcher:
        dispatcher.start()
        actor = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.complete(run_id)
        box.invocations[run_id][2] = "\n".join(
            json.dumps(event)
            for event in [
                {"type": "thread.started", "thread_id": str(uuid4())},
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": {"private": "secret"}},
                },
                {"type": "turn.completed"},
            ]
        ).encode()
        dispatcher.tick()
        with runtime.store.read() as db:
            result = runtime._activation(db, actor.activation_id)
        assert result["state"] == "failed"
        assert result["failure"] == "provider: invalid_output"


def test_host_restart_stops_owned_execution_without_reading_tokens(system, monkeypatch):
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
    run = next(iter(box.invocations.values()))[0]
    monkeypatch.setattr(
        box, "logs", lambda _run, offset=0: (_ for _ in ()).throw(OSError("unavailable"))
    )
    reopened = Runtime(Store.scratch(runtime.store.path))
    with host((reopened, box, provider)) as dispatcher:
        dispatcher.start()
        assert box.stops == [run]
        assert not box.invocations[run.run_id][1]
        with reopened.store.read() as db:
            row = reopened._activation(db, invocation.activation_id)
            assert row["state"] == "interrupted"
            assert row["failure_category"] == "host_restart"
        assert len(box.invocations) == 1


def test_restart_stop_keeps_reservation_until_cleanup_is_confirmed(system):
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
    reopened = Runtime(Store.scratch(runtime.store.path))
    with host((reopened, box, provider)) as dispatcher:
        box.refuse_stop = True
        with pytest.raises(FirmError, match="has not confirmed cleanup"):
            dispatcher.reconcile()
        assert len(reopened.status()["active"]) == 1
        with reopened.store.read() as db:
            row = db.execute(
                "SELECT stop_cause FROM sandbox_runs WHERE activation_id=?",
                (invocation.activation_id,),
            ).fetchone()
            assert row["stop_cause"] == "host_restart"
        box.refuse_stop = False
        dispatcher.reconcile()
        with reopened.store.read() as db:
            assert reopened._activation(db, invocation.activation_id)["state"] == "interrupted"


@pytest.mark.parametrize("cause", ["owner_stop", "timeout"])
def test_host_restart_preserves_existing_stop_cause(system, cause):
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        with runtime.store.transaction() as db:
            db.execute(
                "UPDATE sandbox_runs SET stop_cause=? WHERE activation_id=?",
                (cause, invocation.activation_id),
            )
    reopened = Runtime(Store.scratch(runtime.store.path))
    with host((reopened, box, provider)):
        with reopened.store.read() as db:
            row = db.execute(
                "SELECT stop_cause FROM sandbox_runs WHERE activation_id=?",
                (invocation.activation_id,),
            ).fetchone()
            assert row["stop_cause"] == cause


def test_restart_refuses_unknown_execution_before_stopping_owned_runs(system):
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
    unknown = box.start(RunSpec("unregistered", ("analyst",), run_id="unknown-run"))
    reopened = Runtime(Store.scratch(runtime.store.path))
    with host((reopened, box, provider)) as dispatcher:
        with pytest.raises(FirmError, match="not registered"):
            dispatcher.reconcile()
        assert not box.stops
        assert box.invocations[unknown.run_id][1]
        assert len(reopened.status()["active"]) == 1


def test_dispatcher_hard_stop_settles_running_llm_runs_after_vm_proof(system, monkeypatch):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        caller = launch(dispatcher, runtime)
        with runtime.store.transaction() as db:
            db.execute(
                "INSERT INTO summary_runs(run_id,started_at,state,input_bytes,kind,"
                "caller_activation_id) VALUES('llm-orphan',?,'running',0,'llm',?)",
                (runtime.store.clock(), caller.activation_id),
            )
        observed = box.infrastructure_status
        monkeypatch.setattr(box, "infrastructure_status", lambda: {"running": None})
        dispatcher.stop(force=True)
        with pytest.raises(FirmError, match="shutdown is not confirmed"):
            dispatcher.tick()
        with runtime.store.read() as db:
            assert db.execute("SELECT state FROM summary_runs").fetchone()[0] == "running"
        monkeypatch.setattr(box, "infrastructure_status", observed)
        dispatcher.tick()
        with runtime.store.read() as db:
            assert tuple(db.execute("SELECT state,reason FROM summary_runs").fetchone()) == (
                "unavailable", "cancelled",
            )


def test_dispatcher_settles_llm_runs_when_vms_stopped(system, monkeypatch):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        caller = launch(dispatcher, runtime)
        with runtime.store.transaction() as db:
            db.execute(
                "INSERT INTO summary_runs(run_id,started_at,state,input_bytes,kind,"
                "caller_activation_id) VALUES('llm-orphan',?,'running',0,'llm',?)",
                (runtime.store.clock(), caller.activation_id),
            )
        monkeypatch.setattr(box, "infrastructure_status", lambda: {"running": False})
        with pytest.raises(FirmError, match="stopped unexpectedly"):
            dispatcher.tick()
        with runtime.store.read() as db:
            assert tuple(db.execute("SELECT state,reason FROM summary_runs").fetchone()) == (
                "unavailable", "cancelled",
            )


def test_provider_yield_uses_retained_interruption_path(system):
    from firm_runtime.agy_provider import parse_result

    runtime, box, provider = system
    events = agy_stream()
    events[-1]["result"]["finished_reason"] = "print_timeout"
    provider.parse_result = lambda *_: parse_result(encode(events), 0)
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run = next(iter(box.invocations))
        box.complete(run)
        dispatcher.tick()
        with runtime.store.read() as db:
            activation = runtime._activation(db, invocation.activation_id)
            assert activation["state"] == "interrupted"
            assert activation["failure_category"] == "transient"
            assert runtime.store.role(db, "founder")["attempt_count"] <= 1


def test_agy_model_quota_refusal_pauses_the_profile_until_the_stated_reset(system, monkeypatch):
    from firm_runtime.agy_provider import parse_result

    runtime, box, provider = system
    with_account(runtime)
    clock = [runtime.store.clock()]
    monkeypatch.setattr(runtime.store, "clock", lambda: clock[0])
    logs = encode(agy_quota_stream())
    provider.parse_result = lambda *_: parse_result(logs, 0)
    started = clock[0]
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        finish_run(dispatcher, box)
        (incident,) = runtime.accounts.status()["incidents"]
        assert (incident["scope"], incident["dependency"], incident["kind"]) == (
            "profile",
            "codex",
            "quota",
        )
        assert incident["code"] == "model_quota_reached"
        assert incident["until_at"] == started + 381717
        with runtime.store.read() as db:
            role = runtime.store.role(db, "founder")
        assert role["hold_reason"] is None and role["attempt_count"] == 0
        count = len(activations(runtime))
        clock[0] = started + 381716
        for _ in range(2):
            assert dispatcher.tick() == []
        assert len(activations(runtime)) == count
        assert len(runtime.accounts.status()["incidents"]) == 1
        clock[0] = started + 381717
        provider.parse_result = lambda *_: SimpleNamespace(
            provider_session_id=None, success=True, error=None
        )
        launch(dispatcher, runtime)
        assert len(activations(runtime)) == count + 1
        assert runtime.accounts.status()["incidents"] == []


def test_agy_model_quota_refused_again_after_its_reset_pauses_again_at_no_cost(
    system, monkeypatch
):
    from firm_runtime.agy_provider import parse_result

    runtime, box, provider = system
    with_account(runtime)
    clock = [runtime.store.clock()]
    monkeypatch.setattr(runtime.store, "clock", lambda: clock[0])
    logs = encode(agy_quota_stream(AGY_QUOTA_SENTENCE.format(wait="5m0s")))
    provider.parse_result = lambda *_: parse_result(logs, 0)
    seen = []
    with host(system) as dispatcher:
        dispatcher.start()
        for _ in range(3):
            # A reset permits one more attempt, not a guaranteed allowance: each refusal
            # is a new timed pause until the reset it states, and costs the role nothing.
            launch(dispatcher, runtime)
            finish_run(dispatcher, box)
            (incident,) = runtime.accounts.status()["incidents"]
            assert (incident["scope"], incident["kind"]) == ("profile", "quota")
            assert incident["until_at"] == clock[0] + 300
            seen.append(incident["incident_id"])
            with runtime.store.read() as db:
                role = runtime.store.role(db, "founder")
            assert role["hold_reason"] is None and role["attempt_count"] == 0
            clock[0] = incident["until_at"]
    assert len(set(seen)) == 3


def test_poisoned_agy_result_error_discards_session_for_fresh_retry(system, monkeypatch):
    from firm_runtime.agy_provider import parse_result
    from firm_runtime.provider_contract import ProviderResult

    runtime, box, provider = system
    clock = [runtime.store.clock()]
    monkeypatch.setattr(runtime.store, "clock", lambda: clock[0])
    fixture = json.loads((AGY_FIXTURES / "captured_expiry_resume_stale_error.json").read_text())
    logs = encode(fixture["events"])
    parsed = parse_result(logs, 0)
    assert not parsed.success and not parsed.interrupted
    assert parsed.provider_session_id and parsed.error.category == "unknown"
    provider.name = "agy"
    provider.parse_result = lambda *_: parse_result(logs, 0)
    sessions = []
    with host(system) as dispatcher:
        dispatcher.start()
        for attempt in range(2):
            invocation = launch(dispatcher, runtime)
            sessions.append(invocation.session_id)
            run = next(reversed(box.invocations))
            if attempt == 1:
                with runtime.store.transaction() as db:
                    db.execute(
                        "UPDATE activations SET mcp_catalog_listed_at=? WHERE activation_id=?",
                        (clock[0], invocation.activation_id),
                    )
                provider.parse_result = lambda *_: ProviderResult(
                    parsed.provider_session_id, True, "recovered", None
                )
            box.complete(run)
            assert dispatcher.tick() == []
            with runtime.store.read() as db:
                activation = runtime._activation(db, invocation.activation_id)
                role = runtime.store.role(db, "founder")
                if attempt == 0:
                    assert activation["state"] == "failed"
                    assert role["attempt_count"] == 1
                    assert role["session_id"] is None
                    assert role["hold_reason"] is None
                    clock[0] = role["retry_at"]
                else:
                    assert activation["state"] == "completed"
                    assert role["attempt_count"] == 0
                    assert role["hold_reason"] is None
        assert len(set(sessions)) == 2
        assert provider.resumed == [None, None]
        assert dispatcher.tick() == []
        assert runtime.accounts.status()["incidents"] == []


def launched_spec(dispatcher, box, invocation):
    dispatcher._launches[invocation.activation_id].result(timeout=2)
    return box.specs[sandbox_run_id(invocation.activation_id)]


@pytest.mark.parametrize("clean_up", [False, True])
def test_completed_handoff_cleanup_is_consumed_by_next_started_period(system, clean_up):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        actor = launch(dispatcher, runtime)
        runtime.tools(actor.token).handoff("Continue", "continue", "handoff", clean_up=clean_up)
        box.complete(sandbox_run_id(actor.activation_id))
        (next_period,) = dispatcher.tick()
        assert launched_spec(dispatcher, box, next_period).clean_up is False
        assert box.disposals == (["r-founder"] if clean_up else [])
        runtime.begin_execution(next_period.token)
        box.complete(sandbox_run_id(next_period.activation_id))
        assert dispatcher.tick() == []
        runtime.owner.send_mail(OWNER, ["founder"], "More work", request_id="wake-again")
        (following,) = dispatcher.tick()
        assert launched_spec(dispatcher, box, following).clean_up is False


def test_idle_handoff_cleanup_does_not_repeat_after_dispatcher_reopen(system, monkeypatch):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        actor = launch(dispatcher, runtime)
        runtime.tools(actor.token).handoff("Continue", "continue", "handoff", clean_up=True)
        box.complete(sandbox_run_id(actor.activation_id))
        with monkeypatch.context() as patch:
            patch.setattr(runtime, "admit", lambda: None)
            dispatcher.tick()
    with host(system) as reopened:
        (next_period,) = reopened.tick()
        assert launched_spec(reopened, box, next_period).clean_up is False
        assert box.disposals == ["r-founder"]


def test_prestart_failure_keeps_handoff_cleanup_obligation(system, monkeypatch):
    runtime, box, _ = system
    now = [runtime.store.clock()]
    monkeypatch.setattr(runtime.store, "clock", lambda: now[0])
    monkeypatch.setattr(box, "dispose", lambda _: (_ for _ in ()).throw(RuntimeError("busy")))
    with host(system) as dispatcher:
        dispatcher.start()
        actor = launch(dispatcher, runtime)
        runtime.tools(actor.token).handoff("Continue", "continue", "handoff", clean_up=True)
        box.complete(sandbox_run_id(actor.activation_id))
        (unstarted,) = dispatcher.tick()
        assert launched_spec(dispatcher, box, unstarted).clean_up is True
        # No begin_execution handshake: the failed launch cannot consume the notes.
        box.complete(sandbox_run_id(unstarted.activation_id), success=False)
        dispatcher.tick()
        now[0] += 3600
        (retry,) = dispatcher.tick()
        assert launched_spec(dispatcher, box, retry).clean_up is True


@pytest.mark.parametrize("cause", ["owner_stop", "timeout", "interrupted", "host_restart"])
def test_unapplied_handoff_does_not_request_next_launch_cleanup(system, monkeypatch, cause):
    runtime, box, _ = system
    now = [runtime.store.clock()]
    monkeypatch.setattr(runtime.store, "clock", lambda: now[0])
    with host(system) as dispatcher:
        dispatcher.start()
        actor = launch(dispatcher, runtime)
        runtime.tools(actor.token).handoff("Continue", "continue", "handoff", clean_up=True)
        box.complete(sandbox_run_id(actor.activation_id), success=False)
        row = next(r for r in dispatcher._records() if r["activation_id"] == actor.activation_id)
        run, info = box.inventory()[row["run_id"]]
        parsed = SimpleNamespace(success=False, interrupted=True, provider_session_id=None)
        dispatcher._finish_run(
            {**row, "stop_cause": None if cause == "interrupted" else cause}, run, info,
            parsed=parsed, logs=box.logs(run),
        )
        now[0] += 3600
        (next_period,) = dispatcher.tick()
        assert launched_spec(dispatcher, box, next_period).clean_up is False
        assert box.disposals == []


def test_retired_employee_disposes_then_retires_once_and_ledger_survives_reopen(
    system, monkeypatch,
):
    runtime, box, _ = system
    calls = []
    dispose, retire = box.dispose, box.retire
    monkeypatch.setattr(box, "dispose",
                        lambda role: (calls.append(("dispose", role)), dispose(role)))
    monkeypatch.setattr(box, "retire", lambda role: (calls.append(("retire", role)), retire(role)))
    with host(system) as dispatcher:
        dispatcher.start()
        child = runtime.lifecycle.hire("founder", "analyst", "Work", "codex", request_id="hire")
        expected = {"r-founder", sandbox_role_id(child["employee_id"])}
        with runtime.store.transaction() as db:
            db.execute("UPDATE roles SET employment='retired'")
        dispatcher.tick()
        assert len(calls) == 2
        assert calls == [("dispose", calls[0][1]), ("retire", calls[0][1])]
        dispatcher.tick()
        assert len(calls) == 4
        assert calls[2:] == [("dispose", calls[2][1]), ("retire", calls[2][1])]
        assert {calls[0][1], calls[2][1]} == expected
        dispatcher.tick()
        assert len(calls) == 4
    with host(system) as reopened:
        reopened.tick()
        assert len(calls) == 4


@pytest.mark.parametrize("failure", ["dispose", "retire"])
def test_retirement_failure_waits_fifteen_minutes_and_does_not_escape_tick(
    system, monkeypatch, failure, caplog,
):
    runtime, box, _ = system
    attempts = []
    now = [runtime.store.clock()]
    monkeypatch.setattr(runtime.store, "clock", lambda: now[0])

    def fail(role):
        attempts.append(role)
        raise RuntimeError("cleanup unavailable")

    monkeypatch.setattr(box, failure, fail)
    with host(system) as dispatcher:
        dispatcher.start()
        with runtime.store.transaction() as db:
            db.execute("UPDATE roles SET employment='retired'")
        dispatcher.tick()
        now[0] += 899
        dispatcher.tick()
        assert attempts == ["r-founder"]
        now[0] += 1
        dispatcher.tick()
        assert attempts == ["r-founder", "r-founder"]
        assert "Idle-role cleanup failed for r-founder" in caplog.text
        if failure == "dispose":
            assert not box.retirements


@pytest.mark.parametrize("gate", ["running", "admitted", "launching", "unresolved"])
def test_retirement_skips_execution_reservations(system, gate):
    from concurrent.futures import Future

    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        actor = launch(dispatcher, runtime)
        with runtime.store.transaction() as db:
            db.execute("UPDATE roles SET employment='retired'")
            db.execute("UPDATE activations SET state=? WHERE activation_id=?",
                       (gate if gate in {"running", "admitted"} else "completed",
                        actor.activation_id))
        if gate == "launching":
            dispatcher._launches[actor.activation_id] = Future()
        inventory = box.inventory() if gate == "unresolved" else {}
        if gate == "unresolved":
            entry = inventory[sandbox_run_id(actor.activation_id)][1]
            entry.update(running=False, unresolved=True)
        dispatcher._clean_idle_roles(inventory)
        assert not box.disposals and not box.retirements
        dispatcher._launches.clear()


@pytest.mark.parametrize("partial", [False, True])
def test_waiting_handoff_is_cleaned_once_without_another_period(
    system, monkeypatch, caplog, partial,
):
    runtime, box, _ = system
    dispose = box.dispose

    def cleanup(role):
        receipt = dispose(role)
        if partial:
            receipt["reclaim"]["categories"] = {"scratch": {"completed": False}}
        return receipt

    monkeypatch.setattr(box, "dispose", cleanup)
    caplog.set_level("INFO")
    with host(system) as dispatcher:
        dispatcher.start()
        actor = launch(dispatcher, runtime)
        runtime.tools(actor.token).handoff("Finished", "wait", "handoff", clean_up=True)
        box.complete(sandbox_run_id(actor.activation_id))
        assert dispatcher.tick() == []
        assert box.disposals == ["r-founder"]
        with runtime.store.read() as db:
            assert runtime._activation(db, actor.activation_id)["cleaned_up_at"] is not None
        assert "Idle-role cleanup for r-founder" in caplog.text
        assert "reclaim" in caplog.text
        dispatcher.tick()
        assert box.disposals == ["r-founder"]
        runtime.owner.send_mail(OWNER, ["founder"], "New work", request_id="wake")
        (next_period,) = dispatcher.tick()
        assert launched_spec(dispatcher, box, next_period).clean_up is False


def test_handoff_disposal_exception_backs_off_but_next_start_still_cleans(system, monkeypatch):
    runtime, box, _ = system
    now = [runtime.store.clock()]
    monkeypatch.setattr(runtime.store, "clock", lambda: now[0])
    attempts = []

    def fail(role):
        attempts.append(role)
        raise RuntimeError("unavailable")

    monkeypatch.setattr(box, "dispose", fail)
    with host(system) as dispatcher:
        dispatcher.start()
        actor = launch(dispatcher, runtime)
        runtime.tools(actor.token).handoff("Finished", "wait", "handoff", clean_up=True)
        box.complete(sandbox_run_id(actor.activation_id))
        dispatcher.tick()
        assert dispatcher._retire_not_before["r-founder"] == now[0] + 900
        now[0] += 899
        dispatcher.tick()
        assert attempts == ["r-founder"]
        now[0] += 1
        dispatcher.tick()
        assert attempts == ["r-founder", "r-founder"]
        with runtime.store.read() as db:
            assert runtime._activation(db, actor.activation_id)["cleaned_up_at"] is None
        runtime.owner.send_mail(OWNER, ["founder"], "New work", request_id="wake")
        (next_period,) = dispatcher.tick()
        assert launched_spec(dispatcher, box, next_period).clean_up is True
        assert len(attempts) == 2


def test_one_cleanup_attempt_per_tick_across_retirement_and_handoff_with_start_fallback(
    system, monkeypatch,
):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        founder = launch(dispatcher, runtime)
        child = runtime.tools(founder.token).hire("analyst", "Work", "hire")
        analyst = launch(dispatcher, runtime)
        runtime.tools(analyst.token).handoff("Done", "continue", "handoff", clean_up=True)
        # Candidate ORDER BY rowid puts the earlier founder before the analyst.
        # Reverse unordered scans so the test cannot pass by relying on SQLite's default order.
        connect = runtime.store._connect

        @contextmanager
        def reversed_scans():
            with connect() as db:
                db.execute("PRAGMA reverse_unordered_selects=ON")
                yield db

        monkeypatch.setattr(runtime.store, "_connect", reversed_scans)
        with runtime.store.transaction() as db:
            db.execute("UPDATE roles SET employment='retired' WHERE employee_id='founder'")
            assert [row[0] for row in db.execute(
                "SELECT employee_id FROM roles ORDER BY rowid")] == [
                    "founder", child["employee_id"]]
        box.complete(sandbox_run_id(founder.activation_id))
        box.complete(sandbox_run_id(analyst.activation_id))
        (next_period,) = dispatcher.tick()
        assert box.disposals == box.retirements == ["r-founder"]
        assert next_period.employee_id == child["employee_id"]
        assert launched_spec(dispatcher, box, next_period).clean_up is True


@pytest.mark.parametrize("clean_up", [False, True])
def test_idle_loop_skips_retirement_ledger_without_pending_cleanup(system, monkeypatch, clean_up):
    runtime, box, _ = system
    ledger_calls = []
    retired_roles = box.file_server.retired_roles

    def ledger():
        ledger_calls.append(True)
        return retired_roles()

    with host(system) as dispatcher:
        dispatcher.start()
        actor = launch(dispatcher, runtime)
        runtime.tools(actor.token).handoff("Done", "wait", "handoff", clean_up=clean_up)
        box.complete(sandbox_run_id(actor.activation_id))
        monkeypatch.setattr(box.file_server, "retired_roles", ledger)
        assert dispatcher.tick() == []
        assert len(ledger_calls) == int(clean_up)
        assert dispatcher.tick() == []
        assert len(ledger_calls) == int(clean_up)


@pytest.mark.parametrize("partial", [False, True])
def test_expired_appointment_disposes_once_keeps_identity_and_can_expire_again(
    system, monkeypatch, partial,
):
    runtime, box, _ = system
    dispose = box.dispose

    def cleanup(role):
        receipt = dispose(role)
        if partial:
            receipt["reclaim"]["categories"] = {"scratch": {"completed": False}}
        return receipt

    monkeypatch.setattr(box, "dispose", cleanup)
    with host(system) as dispatcher:
        dispatcher.start()
        founder = launch(dispatcher, runtime)
        tools = runtime.tools(founder.token)
        hired = tools.hire("analyst", "Work", "hire", temporary_periods=1)
        analyst = launch(dispatcher, runtime)
        role_id = sandbox_role_id(hired["employee_id"])
        box.complete(sandbox_run_id(analyst.activation_id))
        assert dispatcher.tick() == []
        assert dispatcher.tick() == []
        assert box.disposals == [role_id] and box.retirements == []
        with runtime.store.read() as db:
            assert runtime._activation(db, analyst.activation_id)["cleaned_up_at"] is not None
            role = runtime.store.role(db, analyst.employee_id)
            assert role["employment"] == "active" and role["session_id"] == analyst.session_id
            assert runtime.appointments.terms(db, analyst.employee_id)["remaining_periods"] == 0
        assert tools.renew_temporary(analyst.employee_id, 1, "renew")["employee_id"] == (
            analyst.employee_id)
        (next_period,) = dispatcher.tick()
        assert next_period.session_id == analyst.session_id
        assert launched_spec(dispatcher, box, next_period).clean_up is False
        runtime.begin_execution(next_period.token)
        box.complete(sandbox_run_id(next_period.activation_id))
        assert dispatcher.tick() == []
        assert box.disposals == [role_id, role_id]
        with runtime.store.read() as db:
            assert runtime._activation(db, next_period.activation_id)["cleaned_up_at"] is not None
    with host(system) as reopened:
        assert reopened.tick() == []
        assert box.disposals == [role_id] * 2
        assert box.retirements == []


@pytest.mark.parametrize("outcome,category,stop_cause,disposes", [
    ("failed", "unknown", None, True), ("failed", "refusal", None, True),
] + [
    ("interrupted", category, None, False) for category in (
        "unknown", "refusal", "transient", "owner_stop", "host_restart", "auth", "config", "quota"
    )
] + [
    ("failed", category, None, False) for category in (
        "transient", "owner_stop", "host_restart", "auth", "config", "quota"
    )
] + [
    ("failed", "unknown", cause, False) for cause in ("timeout", "owner_stop", "host_restart")
])
def test_expiry_disposal_requires_latest_finished_periods_own_result(
    system, monkeypatch, outcome, category, stop_cause, disposes,
):
    runtime, box, _ = system
    # These tests classify the result; account incident handling is covered separately.
    monkeypatch.setattr(runtime.accounts, "record_failure", lambda *_, **__: {})
    with host(system) as dispatcher:
        dispatcher.start()
        founder = launch(dispatcher, runtime)
        tools = runtime.tools(founder.token)
        tools.hire("analyst", "Work", "hire", temporary_periods=2)
        first = launch(dispatcher, runtime)
        box.complete(sandbox_run_id(first.activation_id))
        assert dispatcher.tick() == []
        assert box.disposals == []
        tools.send([first.employee_id], [], "Next period")
        final = launch(dispatcher, runtime)
        runtime.finish(final.activation_id, outcome, category=category)
        with runtime.store.transaction() as db:
            db.execute("UPDATE sandbox_runs SET stop_cause=? WHERE activation_id=?",
                       (stop_cause, final.activation_id))
        box.complete(sandbox_run_id(final.activation_id), success=False)
        dispatcher.tick()
        assert box.disposals == ([sandbox_role_id(final.employee_id)] if disposes else [])
        assert box.retirements == []
        with runtime.store.read() as db:
            assert runtime.store.role(db, final.employee_id)["employment"] == "active"


@pytest.mark.parametrize("temporary", [False, True])
def test_durable_or_renewed_during_final_period_does_not_expire(system, temporary):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        founder = launch(dispatcher, runtime)
        tools = runtime.tools(founder.token)
        tools.hire("analyst", "Work", "hire", temporary_periods=1 if temporary else None)
        analyst = launch(dispatcher, runtime)
        if temporary:
            tools.renew_temporary(analyst.employee_id, 1, "renew")
        box.complete(sandbox_run_id(analyst.activation_id))
        dispatcher.tick()
        assert box.disposals == [] and box.retirements == []


def test_expiry_exception_backs_off_and_does_not_add_next_launch_fallback(system, monkeypatch):
    runtime, box, _ = system
    now, attempts = [runtime.store.clock()], []
    monkeypatch.setattr(runtime.store, "clock", lambda: now[0])

    def fail(role):
        attempts.append(role)
        raise RuntimeError("unavailable")

    monkeypatch.setattr(box, "dispose", fail)
    with host(system) as dispatcher:
        dispatcher.start()
        founder = launch(dispatcher, runtime)
        tools = runtime.tools(founder.token)
        tools.hire("analyst", "Work", "hire", temporary_periods=1)
        analyst = launch(dispatcher, runtime)
        role_id = sandbox_role_id(analyst.employee_id)
        box.complete(sandbox_run_id(analyst.activation_id))
        dispatcher.tick()
        assert dispatcher._retire_not_before[role_id] == now[0] + 900
        now[0] += 899
        dispatcher.tick()
        assert attempts == [role_id]
        now[0] += 1
        dispatcher.tick()
        assert attempts == [role_id, role_id]
        with runtime.store.read() as db:
            assert runtime._activation(db, analyst.activation_id)["cleaned_up_at"] is None
        tools.renew_temporary(analyst.employee_id, 1, "renew")
        (next_period,) = dispatcher.tick()
        assert launched_spec(dispatcher, box, next_period).clean_up is False
        assert attempts == [role_id, role_id]


def test_one_attempt_per_tick_across_retirement_handoff_and_expiry(system):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        founder = runtime.admit()
        runtime.mark_started(founder.activation_id)
        tools = runtime.tools(founder.token)
        hired = tools.hire("analyst", "Work", "hire")
        temporary = tools.hire("temporary", "Work", "temp", temporary_periods=1)
        runtime.finish(founder.activation_id)
        analyst = runtime.admit()
        assert analyst.employee_id == hired["employee_id"]
        runtime.mark_started(analyst.activation_id)
        runtime.tools(analyst.token).handoff("Done", "wait", "handoff", clean_up=True)
        runtime.finish(analyst.activation_id)
        final = runtime.admit()
        assert final.employee_id == temporary["employee_id"]
        runtime.mark_started(final.activation_id)
        runtime.finish(final.activation_id)
        with runtime.store.transaction() as db:
            db.execute("UPDATE roles SET employment='retired' WHERE employee_id='founder'")
        expected = ["r-founder", sandbox_role_id(analyst.employee_id),
                    sandbox_role_id(final.employee_id)]
        for count in range(1, 4):
            assert dispatcher.tick() == []
            assert box.disposals == expected[:count]
            assert box.retirements == ["r-founder"]
        assert dispatcher.tick() == []
        assert box.disposals == expected


def test_renewal_after_expiry_selection_skips_disposal(system, monkeypatch):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        founder = launch(dispatcher, runtime)
        tools = runtime.tools(founder.token)
        tools.hire("analyst", "Work", "hire", temporary_periods=1)
        analyst = launch(dispatcher, runtime)
        box.complete(sandbox_run_id(analyst.activation_id))
        retired_roles = box.file_server.retired_roles

        def renew_after_selection():
            tools.renew_temporary(analyst.employee_id, 1, "renew")
            return retired_roles()

        monkeypatch.setattr(box.file_server, "retired_roles", renew_after_selection)
        (next_period,) = dispatcher.tick()
        assert next_period.employee_id == analyst.employee_id
        assert launched_spec(dispatcher, box, next_period).clean_up is False
        assert box.disposals == [] and box.retirements == []
        with runtime.store.read() as db:
            assert runtime._activation(db, analyst.activation_id)["cleaned_up_at"] is None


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
        _MappingProviderPool(runtime, {"codex": provider}, summary_runner=runner),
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
    assert failing._pool is None and failing._locks == [] and failing._hooks == []
    monkeypatch.undo()
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)


def test_a_failed_launch_record_on_a_managed_role_holds_no_shared_dependency(
    system, monkeypatch, caplog
):
    from firm_runtime import sandbox_dispatcher

    runtime, box, _ = system
    with_account(runtime)

    def full_disk(*args, **kwargs):
        raise OSError("No space left on device: /secret/path")

    monkeypatch.setattr(sandbox_dispatcher, "record_inputs", full_disk)
    with host(system) as dispatcher:
        dispatcher.start()
        assert dispatcher.tick() == []
        assert runtime.accounts.status()["incidents"] == []
        assert runtime.status()["state"] == "running"
        (activation,) = activations(runtime)
        assert (activation["state"], activation["failure_category"]) == (
            "interrupted", "transient",
        )
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 1
    assert "OSError" in caplog.text and "/secret/path" not in caplog.text


def test_activation_gate_settlement_keeps_a_stop_cause_claimed_since_the_snapshot(system):
    runtime, box, provider = system
    provider.parse_result = lambda *_: SimpleNamespace(
        provider_session_id=None,
        success=False,
        error=SimpleNamespace(kind="activation_gate", category="unknown"),
    )
    with host(system) as dispatcher:
        dispatcher.start()
        (invocation,) = dispatcher.tick()
        for future in dispatcher._launches.values():
            future.result(timeout=2)
        dispatcher.tick()
        runtime.stop()
        (row,) = dispatcher._records(active_only=True)
        assert (row["state"], row["stop_cause"]) == ("admitted", None)
        with runtime.store.transaction() as db:
            db.execute(
                "UPDATE sandbox_runs SET stop_cause='timeout' WHERE activation_id=?",
                (invocation.activation_id,),
            )
        settled = []
        dispatcher._finish_run = lambda row, *args, **kwargs: settled.append(row["stop_cause"])
        run, info = box.inventory()[row["run_id"]]
        dispatcher._finish_exited_run(row, run, info, b"gate closed")
        assert settled == ["timeout"]
        with runtime.store.read() as db:
            assert db.execute(
                "SELECT stop_cause FROM sandbox_runs WHERE activation_id=?",
                (invocation.activation_id,),
            ).fetchone()[0] == "timeout"


def test_failed_launch_calls_are_logged_and_reconciled_once_per_tick(system, caplog):
    runtime, box, _ = system
    runtime.lifecycle.hire("founder", "analyst", "Work", request_id="analyst")
    box.start_error_after_create = True
    with host(system) as dispatcher:
        dispatcher.start()
        launched = dispatcher.tick()
        assert len(launched) == 2
        for future in dispatcher._launches.values():
            with pytest.raises(OSError):
                future.result(timeout=2)
        calls = []
        reconcile = dispatcher.reconcile
        dispatcher.reconcile = lambda: calls.append(1) or reconcile()
        dispatcher.tick()
        assert calls == [1]
        assert caplog.text.count("Sandbox launch call for") == 2
        assert len(runtime.status()["active"]) == 2
        dispatcher.stop(force=True)
        dispatcher.tick()


class _ClaudeParsing(FakeProvider):
    """The fake's launch side with the real Claude parsers, which read role-written logs."""

    def parse_usage(self, logs):
        return claude_provider.parse_usage(logs)

    def parse_tool_calls(self, logs):
        return claude_provider.parse_tool_calls(logs)

    def parse_subscription(self, logs):
        return claude_provider.parse_subscription(logs)

    def parse_result(self, logs, exit_code):
        return claude_provider.parse_result(logs, exit_code)


class _UnreadablePoison(FakeProvider):
    """Every parser raises on a log that contains the poison marker."""

    def __init__(self, error):
        super().__init__()
        self.error = error

    def _check(self, logs):
        if b"poison" in logs:
            raise self.error

    def parse_usage(self, logs):
        self._check(logs)
        return super().parse_usage(logs)

    def parse_tool_calls(self, logs):
        self._check(logs)
        return super().parse_tool_calls(logs)

    def parse_subscription(self, logs):
        self._check(logs)
        return super().parse_subscription(logs)

    def parse_result(self, logs, exit_code):
        self._check(logs)
        return super().parse_result(logs, exit_code)


def _claude_success_log():
    session = str(uuid4())
    return ("\n".join(json.dumps(event) for event in (
        {"type": "system", "subtype": "init", "session_id": session},
        {"type": "result", "subtype": "success", "is_error": False, "session_id": session,
         "result": "ok"},
    )) + "\n").encode()


HOSTILE_ROLE_LINES = {
    "deep_nesting": (
        '{"type":"assistant","message":{"content":[{"type":"tool_use","input":'
        + "[" * 20000 + "]" * 20000 + "}]}}\n"
    ).encode(),
    "long_integer": ('{"type":"assistant","n":' + "9" * 5000 + "}\n").encode(),
    "overflowing_retry": (
        '{"type":"error","code":"x","retry_after":1' + "0" * 400 + "}\n"
    ).encode(),
    "numeric_session": b'{"type":"system","session_id":5}\n',
    "oversized_counter": (
        json.dumps({"type": "assistant", "message": {
            "id": "m1", "model": "claude-x", "usage": {"input_tokens": 10**20},
        }}) + "\n"
    ).encode(),
}


def _three_role_host(tmp_path, provider):
    runtime = make_runtime(
        tmp_path,
        {"max_active": 3, "staffing": False, "founder_profile": "codex",
         "profiles": {"codex": {}}},
        mandate="Do useful work",
        store=Store.scratch(tmp_path / "runtime" / "firm.sqlite3"),
    )
    box = FakeSandbox(tmp_path / "sandbox")
    dispatcher = SandboxDispatcher(
        runtime, box, {"codex": provider}, mcp_url="http://127.0.0.1:9000/mcp"
    )
    return runtime, box, dispatcher


def _activation_states(runtime):
    with runtime.store.read() as db:
        return {
            row["employee_id"]: (row["state"], row["failure"])
            for row in db.execute("SELECT employee_id,state,failure FROM activations")
        }


def _one_poisoned_run(runtime, box, dispatcher, poisoned_log, healthy_log):
    """Two running roles, the founder's log poisoned and the other's turn complete."""
    first = launch(dispatcher, runtime)
    second_id = runtime.lifecycle.hire(
        "founder", "engineering", "Build", "codex", request_id="eng"
    )["employee_id"]
    second = launch(dispatcher, runtime)
    assert second.employee_id == second_id
    box.invocations[sandbox_run_id(first.activation_id)][2] = poisoned_log
    box.invocations[sandbox_run_id(second.activation_id)][1:] = [False, healthy_log, 0]
    third_id = runtime.lifecycle.hire(
        "founder", "ops", "Operate", "codex", request_id="ops"
    )["employee_id"]
    return first, second, third_id


@pytest.mark.parametrize("line", HOSTILE_ROLE_LINES.values(), ids=HOSTILE_ROLE_LINES)
def test_a_hostile_line_in_one_role_log_cannot_stop_the_tick(tmp_path, line):
    runtime, box, dispatcher = _three_role_host(tmp_path, _ClaudeParsing())
    with dispatcher:
        dispatcher.start()
        first, second, third_id = _one_poisoned_run(
            runtime, box, dispatcher, line, _claude_success_log()
        )
        for _ in range(2):
            dispatcher.tick()
        states = _activation_states(runtime)
        assert states[second.employee_id][0] == "completed"
        assert states[first.employee_id][0] == "running"
        assert states[third_id][0] in {"admitted", "running"}
        # The poisoned run exits with nothing but its hostile line: it fails alone.
        box.invocations[sandbox_run_id(first.activation_id)][1:] = [False, line, 0]
        dispatcher.tick()
        state, failure = _activation_states(runtime)[first.employee_id]
        assert state == "failed" and failure.startswith("provider: ")
        dispatcher.stop(force=True)
        dispatcher.tick()


@pytest.mark.parametrize("error", [
    RecursionError("maximum recursion depth exceeded"),
    ValueError("Exceeds the limit (4300 digits) for integer string conversion"),
    OverflowError("int too large to convert to float"),
    AttributeError("'int' object has no attribute 'replace'"),
    KeyError("missing"),
], ids=lambda error: type(error).__name__)
def test_a_parser_that_raises_fails_only_the_run_whose_log_it_read(tmp_path, error):
    runtime, box, dispatcher = _three_role_host(tmp_path, _UnreadablePoison(error))
    with dispatcher:
        dispatcher.start()
        healthy = json.dumps({"success": True, "session": "native-session"}).encode()
        first, second, third_id = _one_poisoned_run(
            runtime, box, dispatcher, b"poison", healthy
        )
        dispatcher.tick()
        states = _activation_states(runtime)
        assert states[second.employee_id][0] == "completed"
        assert states[third_id][0] in {"admitted", "running"}
        assert states[first.employee_id][0] == "running"
        box.invocations[sandbox_run_id(first.activation_id)][1:] = [False, b"poison", 0]
        dispatcher.tick()
        state, failure = _activation_states(runtime)[first.employee_id]
        assert (state, failure) == ("failed", "provider: invalid_output")
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_a_stuck_run_still_lets_orphans_settle_and_journals_prune(tmp_path, monkeypatch):
    runtime, box, dispatcher = _three_role_host(tmp_path, FakeProvider())
    with dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        runtime.lifecycle.hire("founder", "engineering", "Build", "codex", request_id="eng")
        orphan = runtime.admit()  # admitted, but the crash came before its launch record
        pruned = []

        def stuck(row, run, info):
            raise FirmError("cleanup is not confirmed yet")

        monkeypatch.setattr(dispatcher, "_poll_run", stuck)
        monkeypatch.setattr(dispatcher, "_prune_run_journals", pruned.append)
        with pytest.raises(FirmError, match="not confirmed"):
            dispatcher.tick()
        assert _activation_states(runtime)[orphan.employee_id][0] == "interrupted"
        assert len(pruned) == 1
        monkeypatch.undo()
        dispatcher.stop(force=True)
        dispatcher.tick()


@pytest.mark.parametrize("attribute", ["record_usage", "record_tool_calls"])
def test_a_firm_error_from_recording_telemetry_still_fails_the_tick(
    system, monkeypatch, attribute
):
    runtime, box, provider = system
    provider.parse_usage = lambda logs: ProviderUsage(input_tokens=1, source="test")
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)

        def refuse(*args, **kwargs):
            raise FirmError("activation is not this firm's")

        monkeypatch.setattr(runtime, attribute, refuse)
        box.complete(next(iter(box.invocations)))
        with pytest.raises(FirmError, match="not this firm's"):
            dispatcher.tick()
        monkeypatch.undo()
        dispatcher.stop(force=True)
        dispatcher.tick()
