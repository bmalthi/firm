"""Analysis events, timeline and usage sections (``analysis_activity``)."""

import json

import pytest
from runtime_test_support import analysis_read as read
from runtime_test_support import analysis_system
from runtime_test_support import start_and_admit as start
from runtime_test_support import store_dump as dump
from starlette.testclient import TestClient

from firm_runtime import analysis_history
from firm_runtime.analysis import SECTIONS, AnalysisQueryError
from firm_runtime.console import build_console_app
from firm_runtime.provider_contract import ProviderUsage
from firm_runtime.store import OWNER
from firm_runtime.summaries import SummaryOutput
from firm_runtime.summary_context import ContextSnapshot


@pytest.fixture
def system(tmp_path):
    return analysis_system(tmp_path)


def test_usage_and_timeline_label_sessions_with_current_public_names(system):
    runtime, _, reader = system
    invocation = start(runtime)
    with runtime.store.transaction() as db:
        db.execute(
            "UPDATE roles SET public_profile=? WHERE employee_id='founder'",
            ("# Profile\n\n**Public name:** Wren Calloway\nPrivate profile detail",),
        )
    before = dump(runtime)
    for section in ("usage", "timeline"):
        data = read(reader, section)
        assert data["role_labels"] == {
            "founder": {"address": "founder", "identity": "Wren Calloway", "employment": "active"}
        }
        assert "Private profile detail" not in json.dumps(data)
        if section == "usage":
            session = next(row for row in data["rows"] if row["type"] == "session")
            assert session["employee_id"] == "founder"
            assert session["session_id"] == invocation.session_id
    assert dump(runtime) == before


def test_usage_resumed_session_partial_counters_and_identity(system):
    runtime, now, reader = system
    first = start(runtime)
    usage = ProviderUsage(
        input_tokens=100,
        output_tokens=30,
        cached_input_tokens=20,
        session_input_tokens=700,
        source="test",
    )
    runtime.record_usage(first.activation_id, usage)
    runtime.record_usage(first.activation_id, usage)
    now[0] = 1010
    runtime.finish(first.activation_id)
    runtime.owner.send_mail(OWNER, ["founder"], "More", request_id="more")
    now[0] = 1100
    second = runtime.admit()
    runtime.mark_started(second.activation_id)
    assert second.session_id == first.session_id
    runtime.record_usage(second.activation_id, ProviderUsage(input_tokens=50, source="test"))
    with runtime.store.transaction() as db:
        config = json.loads(db.execute("SELECT config_json FROM firm").fetchone()[0])
        config["profiles"]["main"]["model"] = "new-model"
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
    data = read(reader, "usage")
    assert data["totals"]["input_tokens"]["value"] == 150
    assert data["totals"]["output_tokens"] == {
        "value": 30,
        "eligible": 2,
        "measured": 1,
        "complete": False,
    }
    model = next(r for r in data["rows"] if r["type"] == "model")
    assert model["label"] == ["codex", "captured-model"]
    assert model["resolved_models"] == [None]
    assert model["missing_resolved_model_identity"] == 2
    session = next(r for r in data["rows"] if r["type"] == "session")
    assert session["cumulative_input_tokens"] == 750
    later = reader.read("usage", from_at=1050, until=1200)
    assert later["sessions_used"] == 1 and later["sessions_first_admitted"] == 0
    assert later["totals"]["input_tokens"]["value"] == 50


def test_usage_resolved_models_follow_execution_evidence_and_window(system):
    from firm_runtime.claude_provider import parse_usage

    runtime, now, reader = system
    # Use a captured Claude alias, with real parser output flowing into storage.
    with runtime.store.transaction() as db:
        config = runtime.store.config(db)
        config["accounts"]["a"]["provider"] = "claude"
        config["profiles"]["main"].update(provider="claude", model="opus")
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
    first = start(runtime)
    current = first
    for index, model in enumerate(("claude-opus-4-1", "claude-opus-4-6", None)):
        if index:
            runtime.finish(current.activation_id)
            runtime.owner.send_mail(OWNER, ["founder"], "More", request_id=f"more-{index}")
            now[0] += 100
            current = runtime.admit()
            runtime.mark_started(current.activation_id)
            assert current.session_id == first.session_id
        event = {"type": "result", "model": model, "usage": {"input_tokens": 10}}
        runtime.record_usage(current.activation_id, parse_usage(json.dumps(event)))
    # An execution without any usage evidence is also unknown.
    runtime.finish(current.activation_id)
    runtime.owner.send_mail(OWNER, ["founder"], "More", request_id="unmeasured")
    now[0] += 100
    current = runtime.admit()
    runtime.mark_started(current.activation_id)
    before = dump(runtime)
    report = read(reader, "usage")
    assert report["missing_model_identity"] == 0
    assert report["missing_resolved_model_identity"] == 2
    for row in report["rows"]:
        if row["type"] in {"role", "model", "session", "workload"}:
            assert row["resolved_models"] == ["claude-opus-4-1", "claude-opus-4-6", None]
            assert row["missing_resolved_model_identity"] == 2
    model = next(r for r in report["rows"] if r["type"] == "model")
    assert model["label"] == ["claude", "opus"]
    session = next(r for r in report["rows"] if r["type"] == "session")
    assert session["model"] == "opus" and session["execution_profile"] == "main"
    assert session["employee_id"] == "founder"
    later = reader.read("usage", from_at=1050, until=1400, row_type="session", limit=1)
    assert later["rows"][0]["resolved_models"] == ["claude-opus-4-6", None]
    assert later["missing_resolved_model_identity"] == 2
    assert later["role_labels"]["founder"]["address"] == "founder"
    assert any("last non-empty" in limit for limit in later["coverage"]["limits"])
    assert dump(runtime) == before


def test_first_start_is_counted_even_when_reservation_precedes_window(system):
    runtime, now, reader = system
    runtime.start()
    invocation = runtime.admit()
    now[0] = 1010
    runtime.mark_started(invocation.activation_id)
    data = reader.read("usage", from_at=1005, until=1020)
    assert data["sessions_first_admitted"] == 0
    assert data["sessions_first_started"] == 1
    assert data["sessions_used"] == 0  # Usage still selects admissions, not starts.


@pytest.mark.parametrize(
    "failure",
    ["execution inactivity timeout expired", "provider: process_exit", "provider: result_error"],
)
def test_timeline_recorded_failure_reason_is_read_only(system, failure):
    runtime, now, reader = system
    invocation = start(runtime)
    now[0] = 1010
    runtime.finish(invocation.activation_id, "failed", failure=failure)
    before = dump(runtime)

    data = read(reader, "timeline", row_type="activation")

    assert data["rows"][0]["failure_category"] == "unknown"
    assert data["rows"][0]["failure"] == failure
    assert dump(runtime) == before


def test_timeline_overlap_handoff_failure_and_clock_anomaly(system):
    runtime, now, reader = system
    first = start(runtime)
    assert reader.read("timeline", from_at=9000, until=10000)["rows"] == []
    child = runtime.lifecycle.hire("founder", "analyst", "Work", "main", request_id="hire")[
        "employee_id"
    ]
    now[0] = 1010
    second = runtime.admit()
    runtime.mark_started(second.activation_id)
    runtime.tools(first.token).handoff("secret notes", "wait", "handoff")
    now[0] = 1020
    runtime.finish(first.activation_id)
    now[0] = 1030
    runtime.finish(second.activation_id, "interrupted", category="host_restart")
    data = reader.read("timeline", from_at=1005, until=1040)
    assert data["peak_observed_concurrency"] == 2
    assert any(r.get("kind") == "activation.handoff_saved" for r in data["rows"])
    first_row = next(r for r in data["rows"] if r["id"] == "activation:" + first.activation_id)
    assert first_row["clipped_from"] == 1005 and first_row["started_at"] == 1000
    assert "secret notes" not in json.dumps(data)
    second_row = next(
        r for r in data["rows"] if r.get("employee_id") == child and r["type"] == "activation"
    )
    assert second_row["time_quality"] == "observed"
    with runtime.store.transaction() as db:
        db.execute(
            "UPDATE activations SET finished_at=999 WHERE activation_id=?", (first.activation_id,)
        )
    data = read(reader, "timeline")
    first_row = next(r for r in data["rows"] if r["id"] == "activation:" + first.activation_id)
    assert first_row["duration_seconds"] is None


def test_console_reads_the_tool_breakdown_and_the_conversation_facts(system):
    runtime, now, reader = system
    invocation = start(runtime)
    tally(runtime, invocation.activation_id, {"Bash": 5, "mcp__firm__peek": 2})
    host = "127.0.0.1:8765"
    app = build_console_app(runtime, allowed_host=host)
    with TestClient(app, base_url="http://" + host) as client:
        client.get(f"/unlock/{app.state.console_key}")
        before = dump(runtime)
        usage = client.get("/api/analysis/usage?from=0&row_type=tool").json()
        assert {r["label"]: r["calls"] for r in usage["rows"]} == {"Bash": 5, "mcp__firm__peek": 2}
        assert {r["group"] for r in usage["rows"]} == {"guest", "firm"}
        assert usage["tool_calls"]["by_group"] == {"guest": 5, "firm": 2}
        timeline = client.get("/api/analysis/timeline?from=0&row_type=activation").json()
        assert timeline["rows"][0]["tool_calls"] == {"Bash": 5, "mcp__firm__peek": 2}
        assert timeline["rows"][0]["wake_reasons"]
        conversations = client.get("/api/analysis/conversations?from=0").json()
        assert conversations["undeliverable_reasons"] == {}
        assert "unresolved_reply_confirmations" not in conversations
        assert client.get("/api/analysis/mac?row_type=tool").status_code == 400
        assert dump(runtime) == before


def test_summary_usage_captures_caller_configured_and_reported_model(system):
    runtime, now, reader = system
    invocation = start(runtime)

    class Runner:
        def start(self, request):
            return request.run_id

        def wait(self, handle, timeout):
            return SummaryOutput(
                "Short text", output_tokens=3,
                usage={"input_tokens": 200, "output_tokens": 40, "resolved_model": "reported-luna"},
            )

        def stop(self, handle):
            return True

    runtime.summary_service.provider = Runner()
    snapshot = ContextSnapshot("c1", (), ("m1",), (), 100, 1)
    result = runtime.summary_service.summarize(snapshot, caller_session_id=invocation.session_id)
    assert result["status"] == "summarized"
    report = read(reader, "usage", employee_id="founder")
    assert report["summary_totals"]["output_tokens"]["value"] == 40
    model = next(
        r for r in report["rows"] if r["type"] == "model" and r["label"][1] != "captured-model"
    )
    assert model["label"] == ["codex", "gpt-6.1-terra"]
    assert model["resolved_models"] == ["reported-luna"]
    assert model["missing_resolved_model_identity"] == 0
    with runtime.store.transaction() as db:
        db.execute("DELETE FROM analysis_events WHERE kind='summary.bound'")
    report = read(reader, "usage")
    # summary_runs.model keeps the configured model even when summary.bound events are absent.
    assert report["missing_model_identity"] == 0
    assert report["resolved_models"] == ["reported-luna", None]
    assert report["missing_resolved_model_identity"] == 1
    assert report["summary_totals"]["output_tokens"]["value"] == 40


def test_llm_usage_is_separate_attributed_and_keeps_unknowns(system):
    runtime, _, reader = system
    invocation = start(runtime)
    runtime.record_usage(invocation.activation_id, ProviderUsage(input_tokens=100, source="test"))
    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO summary_runs(run_id,started_at,state,input_bytes,input_tokens) "
            "VALUES('summary',1001,'summarized',0,20)"
        )
        for run_id, at, state, reason, tokens, model in (
            ("worker-ok", 1002, "summarized", None, 30, "reported-worker"),
            ("worker-failed", 1003, "unavailable", "timeout", None, None),
        ):
            db.execute(
                "INSERT INTO summary_runs(run_id,started_at,finished_at,state,reason,input_bytes,"
                "input_tokens,resolved_model,kind,caller_activation_id,provider,account_id) "
                "VALUES(?,?,1010,?,?,0,?,?,'llm',?,'codex','a')",
                (run_id, at, state, reason, tokens, model, invocation.activation_id),
            )
            analysis_history.summary_bound(
                db, at, run_id, invocation.session_id,
                {"account_id": "a", "provider": "codex", "model": "worker-model"},
                activation_id=invocation.activation_id,
            )
    before = dump(runtime)
    report = read(reader, "usage")
    assert report["totals"]["input_tokens"] == {
        "value": 150, "measured": 3, "eligible": 4, "complete": False,
    }
    assert report["role_totals"]["input_tokens"]["value"] == 100
    assert report["summary_totals"]["input_tokens"]["value"] == 20
    assert report["llm_totals"]["input_tokens"] == {
        "value": 30, "measured": 1, "eligible": 2, "complete": False,
    }
    llms = read(reader, "usage", row_type="llm", employee_id="founder")
    assert llms["total_rows"] == 2
    assert llms["role_labels"]["founder"]["address"] == "founder"
    assert llms["coverage"]["limits"]
    assert all(row["activation_id"] == invocation.activation_id for row in llms["rows"])
    succeeded = next(row for row in llms["rows"] if row["run_id"] == "worker-ok")
    assert succeeded["model"] == "worker-model"
    assert succeeded["resolved_model"] == "reported-worker"
    assert dump(runtime) == before
    # Missing best-effort binding history loses configured model, not durable caller identity.
    with runtime.store.transaction() as db:
        db.execute("DELETE FROM analysis_events WHERE kind='summary.bound'")
    llms = reader.read("usage", from_at=1001, until=1020, row_type="llm", employee_id="founder")
    assert llms["total_rows"] == 2  # Caller admission is outside this window.
    assert llms["llm_totals"]["input_tokens"]["value"] == 30
    assert llms["role_totals"]["input_tokens"]["eligible"] == 0
    assert all(row["model"] is None for row in llms["rows"])
    assert llms["role_labels"]["founder"]["address"] == "founder"


def test_llm_timeline_outcomes_overlap_and_unconfirmed_cleanup(system):
    runtime, now, reader = system
    invocation = start(runtime)
    now[0] = 1030
    with runtime.store.transaction() as db:
        for run_id, finished, state, reason in (
            ("complete", 1020, "summarized", None),
            ("timeout", 1020, "unavailable", "timeout"),
            ("unconfirmed", None, "running", "cancelled_unconfirmed"),
        ):
            db.execute(
                "INSERT INTO summary_runs(run_id,started_at,finished_at,state,reason,input_bytes,"
                "kind,caller_activation_id) VALUES(?,1002,?,?,?,0,'llm',?)",
                (run_id, finished, state, reason, invocation.activation_id),
            )
    before = dump(runtime)
    report = reader.read(
        "timeline", from_at=1010, until=1025, row_type="llm", employee_id="founder"
    )
    rows = {row["run_id"]: row for row in report["rows"]}
    assert report["activation_count"] == 1 and report["llm_count"] == 3
    assert rows["complete"]["outcome"] == "completed"
    assert rows["timeout"]["reason"] == "timeout"
    assert rows["timeout"]["outcome"] == "unavailable"
    assert rows["unconfirmed"]["reason"] == "cancelled_unconfirmed"
    assert rows["unconfirmed"]["open"] is True
    assert rows["unconfirmed"]["outcome"] == "unavailable"
    assert rows["unconfirmed"]["state"] == "running"
    assert all(row["caller_activation_id"] == invocation.activation_id for row in rows.values())
    assert all(row["employee_id"] == "founder" for row in rows.values())
    assert report["role_labels"]["founder"]["address"] == "founder"
    assert report["coverage"]["limits"]
    assert "instruction" not in json.dumps(report)
    assert "answer" not in json.dumps(report)
    page = read(reader, "timeline", row_type="llm", limit=1)
    rest = read(reader, "timeline", row_type="llm", limit=2, cursor=page["next_cursor"])
    assert {r["id"] for r in page["rows"]}.isdisjoint({r["id"] for r in rest["rows"]})
    assert len(rest["rows"]) == 2
    assert "include guest LLM CLI processes" in read(reader, "resources")["semantics"]
    assert dump(runtime) == before


def test_pressure_changes_distinguish_policy_and_usage_without_double_compactions(system):
    runtime, now, reader = system
    invocation = start(runtime)
    for current, compactions in ((1000, 0), (5500, 1), (5500, 1), (1000, 1)):
        now[0] += 1
        runtime.record_usage(
            invocation.activation_id,
            ProviderUsage(
                current_context_tokens=current,
                high_water_context_tokens=current,
                native_compactions=compactions,
                source="test",
            ),
        )
    with runtime.store.read() as db:
        config = json.loads(db.execute("SELECT config_json FROM firm").fetchone()[0])
    config["profiles"]["main"]["context_window"] = 6000
    runtime.owner.configure(OWNER, config)
    events = [r for r in read(reader, "timeline")["rows"] if r["type"] == "event"]
    pressure = [r["evidence"] for r in events if r["kind"] == "context.pressure_changed"]
    assert [p["value"] for p in pressure] == [
        "normal",
        "handoff_required",
        "normal",
        "handoff_required",
    ]
    assert pressure[-1]["cause"] == "policy"
    assert len([r for r in events if r["kind"] == "context.compaction_observed"]) == 1
    session = next(r for r in read(reader, "usage")["rows"] if r["type"] == "session")
    assert session["native_compactions"] == 1
    assert session["observed_threshold_entries"] == 1


def test_llm_calls_page_newest_first(system):
    runtime, _, reader = system
    invocation = start(runtime)
    with runtime.store.transaction() as db:
        # Run ids sort against start order, so only an explicit sort reads newest first.
        for run_id, started in (("a-latest", 1030), ("b-middle", 1020), ("c-earliest", 1010)):
            db.execute(
                "INSERT INTO summary_runs(run_id,started_at,finished_at,state,input_bytes,"
                "kind,caller_activation_id) VALUES(?,?,?,'summarized',0,'llm',?)",
                (run_id, started, started + 1, invocation.activation_id),
            )
    page = read(reader, "timeline", row_type="llm", limit=2)
    rest = read(reader, "timeline", row_type="llm", limit=2, cursor=page["next_cursor"])
    assert [r["run_id"] for r in page["rows"] + rest["rows"]] == [
        "a-latest", "b-middle", "c-earliest"
    ]


def test_a_work_period_without_a_session_does_not_form_one(system):
    runtime, _, reader = system
    invocation = start(runtime)
    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO activations(activation_id,employee_id,session_id,state,"
            "wake_snapshot,context_json,created_at,started_at) "
            "SELECT 'no-session',employee_id,'','completed',wake_snapshot,context_json,"
            "1001,1001 FROM activations WHERE activation_id=?",
            (invocation.activation_id,),
        )
    data = read(reader, "usage")
    assert data["sessions_first_admitted"] == 1
    assert data["sessions_first_started"] == 1


def tally(runtime, activation_id, counts):
    with runtime.store.transaction() as db:
        db.executemany(
            "INSERT INTO activation_tool_calls VALUES(?,?,?)",
            [(activation_id, tool, calls) for tool, calls in counts.items()],
        )


def test_work_period_shows_why_it_woke_what_it_called_and_what_it_changed(system):
    runtime, now, reader = system
    invocation = start(runtime)
    tally(runtime, invocation.activation_id, {"Bash": 12, "mcp__firm__send": 2})
    runtime.tools(invocation.token).handoff("secret notes", "wait", "handoff")
    data = read(reader, "timeline", row_type="activation")
    row = next(r for r in data["rows"] if r["activation_id"] == invocation.activation_id)
    assert "wake_snapshot" not in row
    assert [w["reason"] for w in row["wake_reasons"]] == ["birth"]
    assert all({"priority", "ready_at", "source_id"} <= set(w) for w in row["wake_reasons"])
    assert row["tool_calls"] == {"Bash": 12, "mcp__firm__send": 2}
    assert row["operations"] == {"handoff": 1}
    assert data["work_period_contents"]["tallied_work_periods"] == 1
    assert data["work_period_contents"]["eligible_work_periods"] == 1


def test_untallied_work_period_reads_as_unmeasured_not_as_calling_nothing(system):
    runtime, now, reader = system
    invocation = start(runtime)
    data = read(reader, "timeline", row_type="activation")
    row = next(r for r in data["rows"] if r["activation_id"] == invocation.activation_id)
    assert row["tool_calls"] == {} and row["operations"] == {}
    assert data["work_period_contents"]["tallied_work_periods"] == 0
    assert data["work_period_contents"]["eligible_work_periods"] == 1
    assert any("not measured" in limit for limit in data["coverage"]["limits"])


def test_usage_groups_tool_calls_by_tool_and_by_mcp_server(system):
    runtime, now, reader = system
    first = start(runtime)
    runtime.lifecycle.hire("founder", "analyst", "Work", "main", request_id="hire")
    second = runtime.admit()
    tally(runtime, first.activation_id, {"Bash": 12, "mcp__firm__send": 2})
    tally(runtime, second.activation_id, {"Bash": 3, "mcp__firm__peek": 9})
    data = read(reader, "usage", row_type="tool")
    assert {r["label"]: r["calls"] for r in data["rows"]} == {
        "Bash": 15,
        "mcp__firm__send": 2,
        "mcp__firm__peek": 9,
    }
    assert next(r for r in data["rows"] if r["label"] == "Bash")["executions"] == 2
    assert next(r for r in data["rows"] if r["label"] == "Bash")["group"] == "guest"
    assert data["tool_calls"]["by_group"] == {"guest": 15, "firm": 11}
    assert data["tool_calls"]["tallied_executions"] == 2
    assert data["tool_calls"]["eligible_executions"] == 2
    with pytest.raises(AnalysisQueryError):
        read(reader, "timeline", row_type="tool")


def test_tallies_page_under_the_work_period_cutoff(system):
    runtime, now, reader = system
    first = start(runtime)
    tally(runtime, first.activation_id, {"Bash": 1})
    runtime.lifecycle.hire("founder", "analyst", "Work", "main", request_id="hire")
    now[0] = 1010
    second = runtime.admit()
    tally(runtime, second.activation_id, {"Read": 2})
    page = read(reader, "timeline", row_type="activation", limit=1)
    assert page["next_cursor"] and page["total_rows"] == 2
    # A work period admitted after the page was taken is outside its pinned cutoff.
    runtime.lifecycle.hire("founder", "later", "Work", "main", request_id="hire2")
    now[0] = 1020
    late = runtime.admit()
    tally(runtime, late.activation_id, {"Edit": 4})
    remaining = read(
        reader, "timeline", row_type="activation", limit=1, cursor=page["next_cursor"]
    )
    shown = [r["activation_id"] for r in page["rows"] + remaining["rows"]]
    assert shown == [second.activation_id, first.activation_id]
    assert late.activation_id not in shown and remaining["next_cursor"] is None
    assert "Edit" not in json.dumps(page) + json.dumps(remaining)


def test_new_evidence_never_carries_bodies_notes_or_tool_arguments(system):
    runtime, now, reader = system
    invocation = start(runtime)
    analyst = runtime.lifecycle.hire(
        "founder", "analyst", "Keep this mandate", "main", request_id="hire"
    )["employee_id"]
    runtime.owner.send_mail(
        OWNER, ["founder", analyst], "message body", subject="Plan", request_id="note",
    )
    runtime.tools(invocation.token).handoff("secret notes", "wait", "handoff")
    tally(runtime, invocation.activation_id, {"Bash": 3, "mcp__firm__send": 1})
    with runtime.store.read() as db:
        ledger = db.execute(
            "SELECT payload_json FROM requests WHERE operation='handoff'"
        ).fetchone()
    assert "secret notes" in ledger["payload_json"]
    whole = json.dumps(read(reader))
    for secret in ("secret notes", "message body", "payload_json", "result_json", "rm -rf"):
        assert secret not in whole
    for section in SECTIONS:
        page = json.dumps(read(reader, section))
        assert "secret notes" not in page and "message body" not in page
    timeline = read(reader, "timeline", row_type="activation")["rows"][0]
    assert set(timeline["tool_calls"]) == {"Bash", "mcp__firm__send"}
    # The owner's own send carries no work period, so only the role's operations are here.
    assert timeline["operations"] == {"handoff": 1, "hire": 1}


def test_real_guidance_operations_record_readable_timeline_events(system):
    from firm_runtime import guidance

    runtime, _, reader = system
    runtime.owner.set_guidance(OWNER, "founder", None, ["legal"], "set")
    runtime.owner.automatic_guidance(OWNER, "founder", "automatic")
    with runtime.store.transaction() as db:
        guidance.register(db, "founder")
        request = guidance.record(db, "founder")
        guidance.apply(
            runtime, "founder", request, {"scope": None, "functions": ["legal"]}, "Legal mandate",
            db=db,
        )
    with runtime.store.transaction() as db:
        guidance.register(db, "founder")
        request = guidance.record(db, "founder")
        guidance.failed(runtime, "founder", request, "Cannot select", retry=False, db=db)
    with runtime.store.transaction() as db:
        db.execute("UPDATE roles SET functional_guidance='[\"removed\"]'")
    runtime.start()
    rows = [
        r for r in read(reader, "timeline")["rows"] if r.get("kind", "").startswith("guidance.")
    ]
    assert {r["kind"] for r in rows} == {
        "guidance.chosen",
        "guidance.defaulted",
        "guidance.owner_set",
        "guidance.automatic",
        "guidance.removed",
    }
    assert all(r["employee_id"] == "founder" for r in rows)
    payloads = {r["kind"]: r for r in rows}
    assert "Legal mandate" in json.dumps(payloads["guidance.chosen"])
    assert "removed" in json.dumps(payloads["guidance.removed"])
