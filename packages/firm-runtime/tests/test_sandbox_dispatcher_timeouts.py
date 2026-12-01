"""Run deadlines and the role activity that refreshes them."""

import json

import dispatcher_test_support
import pytest
from dispatcher_test_support import host, launch
from runtime_test_support import provider_error

from firm_runtime.errors import FirmError
from firm_runtime.provider_contract import ProviderResult
from firm_runtime.runtime import Runtime
from firm_runtime.sandbox_dispatcher import SandboxDispatcher
from firm_runtime.store import OWNER, Store

# The shared fixture, bound here so pytest collects it for this module.
system = dispatcher_test_support.system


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
            result = runtime.activation(db, invocation.activation_id)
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
            result = runtime.activation(db, invocation.activation_id)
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
            activation = runtime.activation(db, invocation.activation_id)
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
            result = runtime.activation(db, invocation.activation_id)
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
            assert runtime.activation(db, invocation.activation_id)["state"] == "running"
        # The next tick sees the passed deadline, refreshes, and settles it by its own exit.
        dispatcher.tick()
        with runtime.store.read() as db:
            assert runtime.activation(db, invocation.activation_id)["state"] == "completed"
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
            result = runtime.activation(db, invocation.activation_id)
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
        provider.parse_result = lambda logs, exit_code: ProviderResult(
            None, False, None, provider_error("process_exit", exit_code)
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
            result = runtime.activation(db, invocation.activation_id)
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
            assert runtime.activation(db, founder.activation_id)["state"] == "failed"
            assert runtime.activation(db, analyst.activation_id)["state"] == "running"
        assert len(box.stops) == 1
