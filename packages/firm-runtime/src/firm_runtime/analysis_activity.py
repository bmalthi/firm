"""Analysis of what roles did over a window: journal events, the timeline and usage."""

from __future__ import annotations

import json
from collections import Counter, defaultdict

from . import analysis_common
from .accounts import incident_resolution
from .analysis_common import (
    COUNTERS,
    batches,
    duration,
    latency,
    measured,
    model_resolution,
    tool_group,
    wake_reasons,
)
from .analysis_history import public_event


def events(db, start, end, employee_id, cutoffs):
    if not cutoffs["analysis_events"]:
        return []
    query = (
        "SELECT * FROM analysis_events WHERE observed_at>=? AND observed_at<? AND sequence<=?"
    )
    args = [start, end, cutoffs["analysis_events"]]
    if employee_id:
        query += " AND (employee_id=? OR employee_id IS NULL)"
        args.append(employee_id)
    result = []
    for r in db.execute(query, args):
        result.append(
            {
                "id": f"journal:{r['sequence']:020d}",
                "type": "event",
                "kind": r["kind"],
                "employee_id": r["employee_id"],
                "activation_id": r["activation_id"],
                "summary_run_id": r["summary_run_id"],
                "observed_at": r["observed_at"],
                "evidence": public_event(json.loads(r["payload_json"])),
            }
        )
    return result


def timeline(db, now, start, end, employee_id, cutoffs):
    rows, peak, delays, measured_tallies = _activation_rows(
        db, now, start, end, employee_id, cutoffs
    )
    journal = events(db, start, end, employee_id, cutoffs)
    journal += _incident_events(db, now, start, end, employee_id, cutoffs)
    llms = _llm_rows(db, now, start, end, employee_id, cutoffs)
    return {
        "rows": rows + llms + journal,
        "activation_count": len(rows),
        "llm_count": len(llms),
        "peak_observed_concurrency": peak,
        "launch_delay": latency(delays),
        "work_period_contents": {
            "tallied_work_periods": measured_tallies,
            "eligible_work_periods": len(rows),
            "semantics": "wake_reasons is the snapshot admission saw, not the role's own "
            "reason for what it then did. tool_calls is what the provider's log shows the "
            "period called, by name and count, with no arguments or results; an empty "
            "tally is unmeasured as much as it is idle. operations counts the mutating "
            "runtime operations the period asked for by name, which is exact but covers "
            "only operations carrying a request id: peeks, discovery, desktop work and "
            "everything inside the guest are not in it.",
        },
        "concurrency_limit": (
            "Overlap of observed intervals; uncertain exits may overstate overlap."
        ),
    }


def _activation_rows(db, now, start, end, employee_id, cutoffs):
    """The window's work periods with their markers, and the peak overlap and launch delays."""
    rows = analysis_common.activations(db, start, end, employee_id, cutoffs, overlap=True)
    rows = [r for r in rows if r["finished_at"] is not None or now >= start]
    endpoints = Counter()
    delays = []
    selected = {row["activation_id"] for row in rows}
    tallies = analysis_common.tool_calls(db, selected)
    operations = analysis_common.operations(db, selected)
    measured_tallies = 0
    for row in rows:
        a, b = row["started_at"], row["finished_at"]
        tally = tallies.get(row["activation_id"], {})
        measured_tallies += bool(tally)
        row.update(
            wake_reasons=wake_reasons(row.pop("wake_snapshot")),
            tool_calls=tally,
            operations=operations.get(row["activation_id"], {}),
        )
        uncertain = row["failure_category"] == "host_restart" or b is None
        elapsed = duration(a, b if b is not None else now)
        row.update(
            id="activation:" + row["activation_id"],
            type="activation",
            open=b is None,
            time_quality="observed" if uncertain else "confirmed",
            duration_seconds=elapsed,
            launch_delay_seconds=duration(row["created_at"], a),
            clipped_from=max(a, start) if a is not None else None,
            clipped_until=min(b if b is not None else now, end),
            markers=[
                {
                    "id": f"activation:{row['activation_id']}:{field}",
                    "kind": field,
                    "observed_at": row[field],
                }
                for field in (
                    "created_at",
                    "launch_attempted_at",
                    "started_at",
                    "drain_requested_at",
                    "drain_presented_at",
                    "finished_at",
                )
                if row[field] is not None and start <= row[field] < end
            ],
        )
        if a is not None and elapsed is not None:
            left, right = max(a, start), min(b if b is not None else now, end)
            if right > left:
                endpoints[left] += 1
                endpoints[right] -= 1
        if not uncertain:
            delays.append(row["launch_delay_seconds"])
    concurrent = peak = 0
    for at in sorted(endpoints):
        concurrent += endpoints[at]
        peak = max(peak, concurrent)
    return rows, peak, delays, measured_tallies


def _incident_events(db, now, start, end, employee_id, cutoffs):
    """Journal-shaped events for incidents opened or cleared in the window."""
    journal = []
    # Incident rows retain opening and clearance, though extensions overwrite their deadline.
    for incident in db.execute(
        "SELECT incident_id,scope,dependency,kind,created_at,until_at,resolved_at,resolved_by "
        "FROM execution_incidents WHERE rowid<=?",
        (cutoffs["execution_incidents"],),
    ):
        if (
            employee_id
            and not db.execute(
                "SELECT 1 FROM incident_roles WHERE incident_id=? AND employee_id=?",
                (incident[0], employee_id),
            ).fetchone()
        ):
            continue
        resolution = incident_resolution(incident, now)
        for phase, at in (
            ("opened", incident["created_at"]),
            ("cleared", resolution["resolved_at"]),
        ):
            if at is not None and start <= at < end:
                journal.append(
                    {
                        "id": f"incident:{incident[0]}:{phase}",
                        "type": "event",
                        "kind": f"incident.{phase}",
                        "observed_at": at,
                        "employee_id": employee_id,
                        "evidence": {**dict(incident), **resolution},
                    }
                )
    return journal


def _llm_rows(db, now, start, end, employee_id, cutoffs):
    """The guest llm runs that overlap the window, with their outcome and duration."""
    llms = []
    for result in db.execute(
        "SELECT t.run_id,t.caller_activation_id,a.employee_id,t.started_at,"
        "t.provider_started_at,t.finished_at,t.state,t.reason,t.provider,t.account_id "
        "FROM summary_runs t JOIN activations a ON a.activation_id=t.caller_activation_id "
        "WHERE t.kind='llm' AND t.rowid<=? AND a.rowid<=? AND t.started_at<? "
        "AND (t.finished_at IS NULL OR t.finished_at>? OR t.started_at>=?) "
        "AND (? IS NULL OR a.employee_id=?)",
        (cutoffs["summary_runs"], cutoffs["activations"], end, start, start,
         employee_id, employee_id),
    ):
        llm = dict(result)
        llm.update(
            id="llm:" + llm["run_id"],
            type="llm",
            activation_id=llm["caller_activation_id"],
            outcome=(
                "unavailable" if llm["reason"] else
                "completed" if llm["state"] == "summarized" else llm["state"]
            ),
            open=llm["finished_at"] is None,
            duration_seconds=duration(
                llm["started_at"],
                llm["finished_at"] if llm["finished_at"] is not None else now,
            ),
        )
        llms.append(llm)
    return llms


def usage(db, now, start, end, employee_id, cutoffs):
    executions = _role_executions(db, start, end, employee_id, cutoffs)
    summaries, llms = _summary_runs(db, start, end, employee_id, cutoffs)
    all_usage = executions + summaries + llms
    rows = _dimension_rows(all_usage, llms)
    tool_rows, tallies, by_tool, by_group = _tool_rows(db, executions)
    rows += tool_rows
    session_rows, firsts, session_ids = _session_rows(db, executions, employee_id, cutoffs)
    rows += session_rows
    journal = events(db, start, end, employee_id, cutoffs)
    _overlay_journal(db, rows, journal)
    return {
        "rows": rows,
        "totals": measured(all_usage),
        "role_totals": measured(executions),
        "summary_totals": measured(summaries),
        "llm_totals": measured(llms),
        "missing_model_identity": sum(r.get("model") is None for r in all_usage),
        **model_resolution(all_usage),
        "sessions_used": len(session_ids),
        "sessions_first_admitted": sum(start <= firsts[s][0] < end for s in session_ids),
        "sessions_first_started": sum(
            firsts[s][1] is not None and start <= firsts[s][1] < end for s in firsts
        ),
        "temporary_periods_observed": sum(e["kind"] == "appointment.started" for e in journal),
        "tool_calls": {
            "calls": sum(totals["calls"] for totals in by_tool.values()),
            "by_group": dict(by_group),
            "tallied_executions": len(tallies),
            "eligible_executions": len(executions),
            "semantics": "Tool names and counts from each period's provider log, grouped "
            "by MCP server so runtime work separates from building in the guest. Names "
            "without arguments cannot tell a product build from a doc build. Periods with "
            "no tally are unmeasured, not idle.",
        },
        "semantics": "Usage of executions admitted in this window, "
        "measured through sampled_at. "
        "Role, summary and llm totals are disjoint; totals count each execution once. "
        "Role/model/workload rows regroup those same executions; llm rows give caller "
        "attribution and are not additional usage. "
        "Session counters are lifetime totals; cache/reasoning are overlapping breakdowns.",
    }


def _role_executions(db, start, end, employee_id, cutoffs):
    """The window's role executions with their usage counters and bound account and model."""
    executions = analysis_common.activations(db, start, end, employee_id, cutoffs)
    usage = {}
    usage_cols = "SELECT activation_id,resolved_model," + ",".join(COUNTERS)
    if not executions:
        db.execute(usage_cols + " FROM activation_usage WHERE 0").fetchall()
    for batch in batches({row["activation_id"] for row in executions}):
        placeholders = ",".join("?" for _ in batch)
        for r in db.execute(
            usage_cols + f" FROM activation_usage WHERE activation_id IN ({placeholders})",
            batch,
        ):
            usage[r["activation_id"]] = dict(r)
    bindings = {}
    for batch in batches({row["session_id"] for row in executions if row["session_id"]}):
        placeholders = ",".join("?" for _ in batch)
        for r in db.execute(
            "SELECT session_id,provider,account_id,settings_json FROM execution_bindings "
            f"WHERE session_id IN ({placeholders})",
            batch,
        ):
            bindings[r["session_id"]] = dict(r)
    for row in executions:
        row.update(usage.get(row["activation_id"], {}))
        binding = bindings.get(row["session_id"], {})
        row.update(
            provider=binding.get("provider"),
            account_id=binding.get("account_id"),
            model=json.loads(binding.get("settings_json", "{}")).get("model"),
            workload="role",
        )
    return executions


def _summary_runs(db, start, end, employee_id, cutoffs):
    """The window's summary and llm runs, filled in from their bound identity."""
    raw_runs = []
    if cutoffs["summary_runs"]:
        raw_runs = [
            dict(r)
            for r in db.execute(
                "SELECT t.run_id,t.started_at,t.provider,t.model,t.account_id,t.input_tokens,"
                "t.cached_input_tokens,"
                "COALESCE(t.output_token_usage,t.output_tokens) AS output_tokens,"
                "t.reasoning_output_tokens,t.resolved_model,t.kind,t.caller_activation_id,"
                "a.employee_id AS caller_employee_id FROM summary_runs t "
                "LEFT JOIN activations a ON a.activation_id=t.caller_activation_id "
                "AND a.rowid<=? "
                "WHERE t.started_at>=? AND t.started_at<? AND t.rowid<=?",
                (cutoffs["activations"], start, end, cutoffs["summary_runs"]),
            )
        ]
    identity = {}
    if cutoffs["analysis_events"] and raw_runs:
        for batch in batches({r["run_id"] for r in raw_runs}):
            placeholders = ",".join("?" for _ in batch)
            for r in db.execute(
                "SELECT summary_run_id,employee_id,payload_json FROM analysis_events "
                f"WHERE kind='summary.bound' AND sequence<=? "
                f"AND summary_run_id IN ({placeholders}) ORDER BY sequence DESC",
                (cutoffs["analysis_events"], *batch),
            ):
                identity.setdefault(
                    r["summary_run_id"],
                    {
                        **public_event(json.loads(r["payload_json"])),
                        "employee_id": r["employee_id"],
                    },
                )
    summaries, llms = [], []
    for r in raw_runs:
        bound = identity.get(r["run_id"], {})
        row = dict(r)
        row["workload"] = row.pop("kind")
        for key in ("provider", "account_id", "model"):
            if row.get(key) is None and bound.get(key) is not None:
                row[key] = bound[key]
        row["employee_id"] = (
            row["caller_employee_id"] if r["kind"] == "llm" else bound.get("employee_id")
        )
        if employee_id is None or row.get("employee_id") == employee_id:
            (llms if r["kind"] == "llm" else summaries).append(row)
    return summaries, llms


def _dimension_rows(all_usage, llms):
    """Usage grouped by role, model and workload, then one row per llm run."""
    groups = defaultdict(list)
    for row in all_usage:
        for dimension, value in (
            ("role", row.get("employee_id")),
            ("model", (row.get("provider"), row.get("model"))),
            ("workload", row["workload"]),
        ):
            groups[(dimension, json.dumps(value))].append(row)
    rows = [
        {
            "id": f"{dimension}:{value}",
            "type": dimension,
            "label": json.loads(value),
            "usage": measured(group),
            "executions": len(group),
            **model_resolution(group),
        }
        for (dimension, value), group in groups.items()
    ]
    rows += [
        {
            "id": "llm:" + llm["run_id"],
            "type": "llm",
            "run_id": llm["run_id"],
            "employee_id": llm.get("employee_id"),
            "activation_id": llm["caller_activation_id"],
            "caller_activation_id": llm["caller_activation_id"],
            "provider": llm["provider"],
            "account_id": llm["account_id"],
            "model": llm.get("model"),
            "resolved_model": llm["resolved_model"],
            "usage": measured([llm]),
        }
        for llm in llms
    ]
    return rows


def _tool_rows(db, executions):
    """One row per tool the executions called, with the tallies and per-tool and per-group calls."""
    tallies = analysis_common.tool_calls(db, {r["activation_id"] for r in executions})
    by_tool = defaultdict(lambda: {"calls": 0, "executions": 0})
    for tally in tallies.values():
        for tool, calls in tally.items():
            by_tool[tool]["calls"] += calls
            by_tool[tool]["executions"] += 1
    rows = [
        {
            "id": "tool:" + tool,
            "type": "tool",
            "label": tool,
            "group": tool_group(tool),
            "calls": totals["calls"],
            "executions": totals["executions"],
        }
        for tool, totals in by_tool.items()
    ]
    by_group = Counter()
    for tool, totals in by_tool.items():
        by_group[tool_group(tool)] += totals["calls"]
    return rows, tallies, by_tool, by_group


def _session_rows(db, executions, employee_id, cutoffs):
    """One row per conversation the executions used, with when each was first admitted."""
    rows = []
    firsts = {
        r[0]: (r[1], r[2])
        for r in db.execute(
            "SELECT session_id,MIN(created_at),MIN(started_at) FROM activations "
            "WHERE rowid<=? AND (? IS NULL OR employee_id=?) "
            "AND session_id IS NOT NULL AND session_id!='' GROUP BY session_id",
            (cutoffs["activations"], employee_id, employee_id),
        )
    }
    session_ids = {r["session_id"] for r in executions if r["session_id"]}
    session_executions = defaultdict(list)
    for execution in executions:
        session_executions[execution["session_id"]].append(execution)
    session_cols = (
        "SELECT session_id,employee_id,execution_profile,provider,soft_context_window,"
        "advisory_fraction,handoff_reserve,current_context_tokens,high_water_context_tokens,"
        "provider_context_window,cumulative_input_tokens,cumulative_cached_input_tokens,"
        "cumulative_output_tokens,cumulative_reasoning_output_tokens,native_compactions,"
        "observed_at,source FROM context_sessions"
    )
    for batch in batches(session_ids):
        placeholders = ",".join("?" for _ in batch)
        for r in db.execute(
            session_cols + f" WHERE session_id IN ({placeholders})", batch
        ):
            row = dict(r)
            selected = session_executions[r["session_id"]]
            row.update(
                id="session:" + r["session_id"],
                type="session",
                label=r["session_id"],
                usage=measured(selected),
                executions=len(selected),
                model=selected[0]["model"],
                **model_resolution(selected),
                first_admitted_at=firsts[r["session_id"]][0],
                first_started_at=firsts[r["session_id"]][1],
            )
            rows.append(row)
    return rows, firsts, session_ids


def _overlay_journal(db, rows, journal):
    """Add the journal's threshold entries to session rows and appointment terms to role rows."""
    threshold_entries = Counter(
        e["evidence"].get("session_id")
        for e in journal
        if e["kind"] == "context.pressure_changed"
        and e["evidence"].get("cause") == "usage"
        and not e["evidence"].get("baseline")
        and e["evidence"].get("value") in ("advisory", "handoff_required")
    )
    for row in rows:
        if row["type"] == "session":
            row["observed_threshold_entries"] = threshold_entries[row["session_id"]]
    appointments = {
        row["employee_id"]: dict(row)
        for row in db.execute(
            "SELECT employee_id,kind,remaining_periods,used_periods FROM appointments"
        )
    }
    periods_in_window = Counter(
        e["employee_id"] for e in journal if e["kind"] == "appointment.started"
    )
    for row in rows:
        if row["type"] == "role":
            terms = appointments.get(row["label"])
            if terms and (terms["kind"] == "temporary" or terms["used_periods"]):
                row["appointment"] = {
                    **terms,
                    "periods_in_window": periods_in_window[row["label"]],
                }
