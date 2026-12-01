"""Settlement receipts, unresolved cleanup and run journal pruning."""

import json
import sqlite3
from types import SimpleNamespace

import dispatcher_test_support
import pytest
from dispatcher_test_support import host, launch, usage_row

from firm_runtime.errors import FirmError
from firm_runtime.provider_contract import ProviderUsage
from firm_runtime.runtime import Runtime
from firm_runtime.sandbox_dispatcher import HostStepFailed
from firm_runtime.store import Store
from firm_runtime.workspaces import sandbox_run_id
from firm_sandbox import RequestRefused, Run, SandboxUnavailable

# The shared fixture, bound here so pytest collects it for this module.
system = dispatcher_test_support.system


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
        with pytest.raises(FirmError, match="cleanup"):
            dispatcher.reconcile()
        with runtime.store.read() as db:
            assert runtime.activation(db, healthy.activation_id)["state"] == "completed"
            assert runtime.activation(db, stuck.activation_id)["state"] == "running"
        monkeypatch.setattr(box, "_status", original_status)
        dispatcher.reconcile()
        assert runtime.status()["active"] == []


def test_a_stuck_run_still_releases_what_the_runs_that_ended_held(system, monkeypatch):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        stuck = launch(dispatcher, runtime)
        runtime.lifecycle.hire("founder", "engineering", "Build", "codex", request_id="eng")
        healthy = launch(dispatcher, runtime)
        stuck_run = sandbox_run_id(stuck.activation_id)
        box.complete(stuck_run)
        box.complete(sandbox_run_id(healthy.activation_id))
        original_status = box._status
        monkeypatch.setattr(box, "_status", lambda state: {
            **original_status(state), "unresolved": state[0].run_id == stuck_run,
        })
        released = []

        def release(kind):
            with runtime.store.read() as db:
                released.append((kind, runtime.activation(db, healthy.activation_id)["state"]))

        monkeypatch.setattr(runtime.mac, "refresh", lambda: release("mac"))
        monkeypatch.setattr(runtime.github, "settle", lambda: release("github"))
        with pytest.raises(FirmError, match="cleanup"):
            dispatcher.tick()
        assert released == [("mac", "completed"), ("github", "completed")]
        monkeypatch.undo()
        dispatcher.stop(force=True)
        dispatcher.tick()


def two_runs(dispatcher, runtime):
    """The founder's run and then an engineer's, polled in that order."""
    first = launch(dispatcher, runtime)
    runtime.lifecycle.hire("founder", "engineering", "Build", "codex", request_id="eng")
    second = launch(dispatcher, runtime)
    assert [row["activation_id"] for row in dispatcher._records()] == [
        first.activation_id, second.activation_id,
    ]
    return first, second


def released_after(runtime, monkeypatch, activation_id):
    """Record each firm-wide release with the state ``activation_id`` had by then."""
    released = []

    def release(kind):
        with runtime.store.read() as db:
            released.append((kind, runtime.activation(db, activation_id)["state"]))

    monkeypatch.setattr(runtime.mac, "refresh", lambda: release("mac"))
    monkeypatch.setattr(runtime.github, "settle", lambda: release("github"))
    return released


@pytest.mark.parametrize("failure", ["completed_but_running", "refused"])
def test_a_run_that_cannot_settle_for_any_reason_does_not_starve_the_runs_after_it(
    system, monkeypatch, failure
):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        stuck, healthy = two_runs(dispatcher, runtime)
        box.complete(sandbox_run_id(healthy.activation_id))
        if failure == "completed_but_running":
            with runtime.store.transaction() as db:
                db.execute("UPDATE activations SET state='completed' WHERE activation_id=?",
                           (stuck.activation_id,))
            expected = FirmError
        else:
            # A stop is due, and the guest refuses the status refresh that precedes it.
            with runtime.store.transaction() as db:
                db.execute("UPDATE sandbox_runs SET stop_cause='owner_stop' "
                           "WHERE activation_id=?", (stuck.activation_id,))
            original = box.status

            def status(run):
                if run.run_id == sandbox_run_id(stuck.activation_id):
                    raise RequestRefused("Existing run journal is incomplete")
                return original(run)

            monkeypatch.setattr(box, "status", status)
            expected = RequestRefused
        released = released_after(runtime, monkeypatch, healthy.activation_id)
        with pytest.raises(HostStepFailed) as raised:
            dispatcher.tick()
        assert type(raised.value.__cause__) is expected
        with runtime.store.read() as db:
            assert runtime.activation(db, healthy.activation_id)["state"] == "completed"
        assert released == [("mac", "completed"), ("github", "completed")]
        monkeypatch.undo()
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_a_sandbox_that_stops_answering_ends_the_polling_but_never_the_releases(
    system, monkeypatch
):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        first, second = two_runs(dispatcher, runtime)
        with runtime.store.transaction() as db:
            db.execute("UPDATE sandbox_runs SET stop_cause='owner_stop'")
        asked = []

        def status(run):
            asked.append(run.run_id)
            raise SandboxUnavailable("Guest controller reply deadline exceeded")

        monkeypatch.setattr(box, "status", status)
        released = released_after(runtime, monkeypatch, second.activation_id)
        with pytest.raises(SandboxUnavailable, match="deadline"):
            dispatcher.reconcile()
        # Nothing more of any run could be learned, so the second was not asked.
        assert asked == [sandbox_run_id(first.activation_id)]
        assert released == [("mac", "running"), ("github", "running")]
        monkeypatch.undo()
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_vms_that_stopped_settle_every_run_even_when_one_settlement_fails(
    system, monkeypatch, capsys
):
    """The host loop's own pass: a locked database in one run's settlement fails that
    pass, never the host, and the next pass settles what this one could not."""
    from firm_runtime.foreground import _HostLoop

    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        first, second = two_runs(dispatcher, runtime)
        finish = runtime.finish
        failed = []

        def flaky(activation_id, *args, **kwargs):
            if activation_id == first.activation_id and not failed:
                failed.append(activation_id)
                raise sqlite3.OperationalError("database is locked")
            return finish(activation_id, *args, **kwargs)

        monkeypatch.setattr(runtime, "finish", flaky)
        released = released_after(runtime, monkeypatch, second.activation_id)
        box.live = False
        loop = _HostLoop(runtime, box, dispatcher, SimpleNamespace(sample=lambda: None),
                         host_control=None, wait_for_resume=True)
        loop._step()
        assert "Execution host: OperationalError: database is locked" in capsys.readouterr().out
        with runtime.store.read() as db:
            assert runtime.activation(db, second.activation_id)["state"] == "interrupted"
            assert runtime.activation(db, first.activation_id)["state"] == "running"
        assert released == [("github", "interrupted")]
        loop._step()
        assert "stopped unexpectedly" in capsys.readouterr().out
        with runtime.store.read() as db:
            assert runtime.activation(db, first.activation_id)["state"] == "interrupted"


def test_a_mac_release_that_fails_is_one_failed_pass_of_the_host(system, monkeypatch, capsys):
    from firm_runtime.foreground import _HostLoop

    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)

        def release():
            raise OSError("relay socket closed")

        monkeypatch.setattr(runtime.mac, "refresh", release)
        loop = _HostLoop(runtime, box, dispatcher, SimpleNamespace(sample=lambda: None),
                         host_control=None, wait_for_resume=True)
        loop._step()
        assert "Execution host: OSError: relay socket closed" in capsys.readouterr().out
        monkeypatch.undo()
        loop._step()
        assert loop.last_error is None
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_a_hard_stop_settles_every_run_even_when_one_settlement_fails(system, monkeypatch):
    """A hard stop settles its runs the way stopped VMs do: one that raises holds back
    neither the others nor the closing duties, and the next pass finishes the stop."""
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        first, second = two_runs(dispatcher, runtime)
        missing = dispatcher._missing
        failed = []

        def flaky(row):
            if row["activation_id"] == first.activation_id and not failed:
                failed.append(row["activation_id"])
                raise sqlite3.OperationalError("database is locked")
            return missing(row)

        monkeypatch.setattr(dispatcher, "_missing", flaky)
        released = released_after(runtime, monkeypatch, second.activation_id)
        dispatcher.stop(force=True)
        with pytest.raises(HostStepFailed, match="database is locked"):
            dispatcher.tick()
        with runtime.store.read() as db:
            assert runtime.activation(db, second.activation_id)["state"] == "interrupted"
            assert runtime.activation(db, first.activation_id)["state"] == "running"
        # The GitHub tokens of what did end are revoked in the failed pass too.
        assert released == [("github", "interrupted")]
        assert runtime.status()["state"] == "stopping"
        dispatcher.tick()
        assert runtime.status()["state"] == "stopped"
        with runtime.store.read() as db:
            assert runtime.activation(db, first.activation_id)["state"] == "interrupted"


def test_vms_that_stopped_under_running_roles_still_revoke_their_github_tokens(
    system, monkeypatch
):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        settled = []

        def settle():
            with runtime.store.read() as db:
                settled.append(runtime.activation(db, invocation.activation_id)["state"])

        monkeypatch.setattr(runtime.github, "settle", settle)
        box.live = False
        with pytest.raises(FirmError, match="stopped unexpectedly"):
            dispatcher.tick()
        assert settled == ["interrupted"]


@pytest.mark.parametrize("loss", [
    "The VM runtime cannot be vouched for: Linux VM record exists but its VM is missing",
    "Guest control connection failed",
    "Guest controller reply deadline exceeded",
    "VM network boundary is unavailable; stop the VM",
])
def test_a_stop_that_loses_the_vm_or_its_connection_is_not_a_stuck_run(
    system, monkeypatch, loss
):
    runtime, box, _ = system
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.complete(run_id)
        original_status = box._status
        monkeypatch.setattr(
            box, "_status", lambda state: {**original_status(state), "unresolved": True}
        )

        def stop(run, timeout=0):
            raise SandboxUnavailable(loss)

        monkeypatch.setattr(box, "stop", stop)
        with pytest.raises(SandboxUnavailable) as raised:
            dispatcher.reconcile()
        # The owner reads what failed, never that this one run's cleanup is unconfirmed.
        assert str(raised.value) == loss
        assert runtime.status()["active"]
        box.live = True
        monkeypatch.undo()
        dispatcher.stop(force=True)
        dispatcher.tick()


@pytest.mark.parametrize("condition", [
    "eligible", "recent_host", "recent_guest", "active_host", "active_guest",
    "unresolved", "wrong_generation", "wrong_role", "unknown", "lost_log", "short_log",
    "remove_failed", "boot_interrupted", "record_failed", "tool_write_failed",
    "usage_write_failed",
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
            monkeypatch.setattr(
                box, "logs", lambda *a, **kw: (_ for _ in ()).throw(SandboxUnavailable("lost"))
            )
        if condition == "short_log":
            monkeypatch.setattr(box, "logs", lambda *a, **kw: b"short")
        if condition == "record_failed":
            def fail_record(*args):
                raise sqlite3.OperationalError("host database unavailable")
            monkeypatch.setattr(dispatcher, "_record_settlement", fail_record)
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
                raise SandboxUnavailable("disconnected")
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
            def refused(*args, **kwargs):
                raise RequestRefused("log unavailable at completion")
            patch.setattr(box, "logs", refused)
            dispatcher._finish_run(row, run, info)
        with runtime.store.read() as db:
            assert runtime.activation(db, invocation.activation_id)["finished_at"] is not None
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
            assert reopened.activation(db, invocation.activation_id)["state"] == "interrupted"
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
