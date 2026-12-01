"""Usage, tool tallies, allowances and incremental log reads, including hostile logs."""

import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import dispatcher_test_support
import pytest
from dispatcher_test_support import host, launch, usage_row
from runtime_test_support import FakeProvider, FakeSandbox, make_runtime

from firm_runtime import claude_provider
from firm_runtime.errors import FirmError
from firm_runtime.provider_contract import ProviderUsage, SubscriptionObservation
from firm_runtime.sandbox_dispatcher import SandboxDispatcher
from firm_runtime.store import OWNER, Store
from firm_runtime.workspaces import sandbox_run_id

# The shared fixture, bound here so pytest collects it for this module.
system = dispatcher_test_support.system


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
        assert runtime.activation(db, invocation.activation_id)["state"] == "completed"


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
        assert runtime.activation(db, invocation.activation_id)["state"] == "completed"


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
            assert runtime.activation(db, invocation.activation_id)["state"] == "completed"
        dispatcher.stop(force=True)
        dispatcher.tick()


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
        assert runtime.activation(db, invocation.activation_id)["state"] == "completed"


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
            result = runtime.activation(db, invocation.activation_id)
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
        assert runtime.activation(db, invocation.activation_id)["state"] == "interrupted"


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
