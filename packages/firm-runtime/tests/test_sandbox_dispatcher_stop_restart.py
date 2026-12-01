"""Stopping, draining, host restart and reconciling runs the host did not see finish."""

import dispatcher_test_support
import pytest
from dispatcher_test_support import host, launch
from runtime_test_support import provider_error

from firm_runtime.errors import FirmError
from firm_runtime.provider_contract import ProviderResult
from firm_runtime.runtime import Runtime
from firm_runtime.sandbox_dispatcher import HostStepFailed
from firm_runtime.store import OWNER, Store
from firm_sandbox import RequestRefused, RunSpec, SandboxUnavailable

# The shared fixture, bound here so pytest collects it for this module.
system = dispatcher_test_support.system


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
            activation = runtime.activation(db, reserved.activation_id)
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
            activation = runtime.activation(db, reserved.activation_id)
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
        with pytest.raises(HostStepFailed, match="engine unavailable") as raised:
            dispatcher.tick()
        assert type(raised.value.__cause__) is SandboxUnavailable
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
            row = reopened.activation(db, first.activation_id)
            assert row["state"] == "interrupted"
            assert row["failure_category"] == "host_restart"


def test_grants_that_cannot_be_applied_at_restart_power_off_surviving_runs(system):
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
    reopened = Runtime(Store.scratch(runtime.store.path))

    def refuse(hosts):
        raise SandboxUnavailable("Allowed hosts change incomplete: linux: not confirmed")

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
        with pytest.raises(HostStepFailed, match="unavailable") as raised:
            dispatcher.tick()
        assert type(raised.value.__cause__) is SandboxUnavailable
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
            with pytest.raises(SandboxUnavailable):
                future.result(timeout=2)
        runtime.begin_execution(invocation.token)
        dispatcher.tick()
        assert len(runtime.status()["active"]) == 1
        assert len(box.invocations) == 1
        dispatcher.stop(force=True)
        dispatcher.tick()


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


def test_stop_role_before_the_workspace_grant_is_an_owner_stop_not_a_setup_failure(
    system, monkeypatch
):
    runtime, box, _ = system
    layout = box.layout

    def stopped(role_id):
        # Between provisioning and the grant, which refuses an employee no longer active.
        runtime.owner.stop_role(OWNER, "founder", "stop-before-grant")
        return layout(role_id)

    monkeypatch.setattr(box, "layout", stopped)
    with host(system) as dispatcher:
        dispatcher.start()
        assert dispatcher.tick() == []
        assert box.invocations == {}
        assert runtime.status()["state"] == "running"
        assert runtime.status()["active"] == []
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0
            (row,) = db.execute("SELECT state,failure_category FROM activations").fetchall()
        assert tuple(row) == ("interrupted", "owner_stop")


def test_a_log_read_that_gets_no_reply_ends_the_pass_without_asking_again(system, monkeypatch):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        founder = launch(dispatcher, runtime)
        runtime.tools(founder.token).hire("analyst", "Work", "hire")
        launch(dispatcher, runtime)
        for state in box.invocations.values():
            state[2] = b"new output\n"  # Both logs have something to fetch.
        asked = []

        def logs(run, *, offset=0, until=None):
            asked.append(run.run_id)
            raise SandboxUnavailable("Guest controller reply deadline exceeded")

        monkeypatch.setattr(box, "logs", logs)
        with pytest.raises(HostStepFailed, match="deadline exceeded") as raised:
            dispatcher.tick()
        assert type(raised.value.__cause__) is SandboxUnavailable
        # One reply deadline is spent, not one per run: nothing more can be learned.
        assert len(asked) == 1
        assert len(runtime.status()["active"]) == 2
        monkeypatch.undo()
        dispatcher.stop(force=True)
        dispatcher.tick()


@pytest.mark.parametrize("terminal", [False, True])
def test_a_refused_log_keeps_reservation_and_allows_other_roles_to_reconcile(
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
                raise RequestRefused("Existing run journal is incomplete")
            return original(run, offset=offset, until=until)

        monkeypatch.setattr(box, "logs", logs)
        with runtime.store.read() as db:
            deadline = db.execute(
                "SELECT deadline FROM sandbox_runs WHERE activation_id=?", (founder.activation_id,)
            ).fetchone()[0]
        dispatcher.tick()
        with runtime.store.read() as db:
            assert runtime.activation(db, founder.activation_id)["state"] == "running"
            assert runtime.activation(db, analyst.activation_id)["state"] == "completed"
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
                    runtime.activation(db, founder.activation_id)["failure"]
                    == "execution inactivity timeout expired"
                )
        else:
            monkeypatch.setattr(box, "logs", original)
            dispatcher.tick()
            with runtime.store.read() as db:
                assert runtime.activation(db, founder.activation_id)["state"] == "completed"


def test_host_restart_stops_owned_execution_without_reading_tokens(system, monkeypatch):
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
    run = next(iter(box.invocations.values()))[0]
    monkeypatch.setattr(
        box, "logs",
        lambda _run, offset=0, until=None: (_ for _ in ()).throw(SandboxUnavailable("lost")),
    )
    reopened = Runtime(Store.scratch(runtime.store.path))
    with host((reopened, box, provider)) as dispatcher:
        dispatcher.start()
        assert box.stops == [run]
        assert not box.invocations[run.run_id][1]
        with reopened.store.read() as db:
            row = reopened.activation(db, invocation.activation_id)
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
            assert reopened.activation(db, invocation.activation_id)["state"] == "interrupted"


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


def test_activation_gate_settlement_keeps_a_stop_cause_claimed_since_the_snapshot(system):
    runtime, box, provider = system
    provider.parse_result = lambda *_: ProviderResult(
        None, False, None, provider_error("activation_gate", 70)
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
