"""Each role's current readiness: why it is or is not running, from stored evidence."""

from __future__ import annotations

import json
from collections import Counter, defaultdict

from .analysis_common import duration
from .discovery import identity
from .requests import pending_requests


def readiness(db, now, employee_id=None, cutoff=None, *, can_select=None):
    from . import guidance
    from .levels import level_of
    firm = db.execute("SELECT state,config_json FROM firm").fetchone()
    config = json.loads(firm["config_json"])
    host = db.execute("SELECT infrastructure_state FROM execution_host").fetchone()
    if can_select is None:
        can_select = host is not None
    active = {
        r["employee_id"]: dict(r)
        for r in db.execute(
            "SELECT employee_id,activation_id,state,drain_requested_at FROM activations "
            "WHERE state IN ('admitted','running')"
        )
    }
    terms = {r["employee_id"]: dict(r) for r in db.execute("SELECT * FROM appointments")}
    wakes = defaultdict(list)
    for r in db.execute("SELECT employee_id,ready_at FROM scheduling_opportunities"):
        wakes[r["employee_id"]].append(dict(r))
    reminders = defaultdict(list)
    for r in db.execute(
        "SELECT employee_id,reminder_id,due_at FROM reminders WHERE state='pending'"
    ):
        reminders[r["employee_id"]].append(dict(r))
    pending = {
        r["employee_id"]: {
            "deliveries": r["deliveries"],
            "oldest_age_seconds": duration(r["oldest"], now),
        }
        for r in db.execute(
            "SELECT d.employee_id,COUNT(*) AS deliveries,MIN(m.created_at) AS oldest "
            "FROM message_deliveries d JOIN messages m USING(message_id) "
            "WHERE d.disposition='pending' GROUP BY d.employee_id"
        )
    }
    review_available = {
        row["employee_id"] for row in db.execute(
            "SELECT d.employee_id FROM message_deliveries d JOIN messages m USING(message_id) "
            "JOIN roles r ON r.employee_id=d.employee_id WHERE d.disposition='pending' "
            "AND m.sequence>r.last_offered_message_sequence "
            "AND (d.scheduling_ready_at IS NULL OR d.scheduling_ready_at<=?) "
            "AND NOT EXISTS(SELECT 1 FROM message_deliveries older JOIN messages om "
            "USING(message_id) WHERE older.employee_id=d.employee_id "
            "AND older.disposition='pending' AND om.sequence>r.last_offered_message_sequence "
            "AND om.sequence<m.sequence AND older.scheduling_ready_at>?)", (now, now)
        )
    }
    incidents = [
        dict(r)
        for r in db.execute(
            "SELECT incident_id,scope,dependency,kind,until_at "
            "FROM execution_incidents WHERE resolved_at IS NULL"
        )
        if r["until_at"] is None or r["until_at"] > now
    ]
    dependencies = dict(db.execute("SELECT employee_id,incident_id FROM role_dependencies"))
    asked = defaultdict(list)
    for request in pending_requests(db, now):
        asked[request["employee_id"]].append(
            {
                key: request.get(key)
                for key in ("request_id", "kind", "resource", "cause", "age_seconds")
            }
        )
    pending_levels = {
        r["employee_id"]: dict(r)
        for r in db.execute(
            "SELECT employee_id,attempts,retry_at FROM hire_levels WHERE state='pending'"
        )
    }
    guidance_records = {
        r["employee_id"]: dict(r) for r in db.execute("SELECT * FROM role_guidance")
    }
    bindings = {
        r["session_id"]: dict(r)
        for r in db.execute(
            "SELECT session_id,account_id,profile,provider FROM execution_bindings"
        )
    }
    occupancy = Counter(
        dict(
            db.execute(
                "SELECT b.account_id,COUNT(*) FROM activations a "
                "JOIN execution_bindings b USING(session_id) "
                "WHERE a.state IN ('admitted','running') GROUP BY b.account_id"
            )
        )
    )
    for account_id, llm_slots in db.execute(
        "SELECT account_id, COALESCE(SUM(n-borrowed),0) FROM ("
        "SELECT t.account_id, COUNT(*) AS n, CASE WHEN a.state IN ('admitted','running') "
        "AND b.account_id=t.account_id "
        "AND COUNT(CASE WHEN t.reason IS NULL THEN 1 END)>0 "
        "THEN 1 ELSE 0 END AS borrowed FROM summary_runs t "
        "JOIN activations a ON a.activation_id=t.caller_activation_id "
        "LEFT JOIN execution_bindings b ON b.session_id=a.session_id "
        "WHERE t.kind='llm' AND t.state='running' AND t.account_id IS NOT NULL "
        "AND (t.deadline IS NULL OR t.deadline>?) "
        "AND (t.lease_until IS NULL OR t.lease_until>?) "
        "GROUP BY t.account_id, t.caller_activation_id) GROUP BY account_id",
        (now, now),
    ):
        occupancy[account_id] += llm_slots
    query = (
        "SELECT rowid,* FROM roles"
    )
    rows = []
    for role in db.execute(query):
        eid = role["employee_id"]
        if employee_id and eid != employee_id or cutoff is not None and role["rowid"] > cutoff:
            continue
        reasons, evidence, stable, deadlines = [], [], [], []

        def add(code, fact=None, reasons=reasons, evidence=evidence):
            if code not in reasons:
                reasons.append(code)
            if fact is not None:
                evidence.append(fact)

        execution = active.get(eid)
        if role["employment"] == "retired":
            add("retired")
        if execution:
            add(execution["state"], execution)
            stable.append(execution["activation_id"])
            if (
                execution["drain_requested_at"] is not None
                or role["employment"] != "active"
                or firm["state"] == "stopping"
            ):
                add("exit_pending")
        if role["employment"] == "paused":
            add("owner_paused")
        if firm["state"] != "running":
            add("firm_" + firm["state"])
        if host and host[0] != "running":
            add(
                "infrastructure_not_ready",
                {"recorded_infrastructure_state": host[0], "liveness": "unverified"},
            )
        if role["hold_reason"]:
            add(
                role["hold_reason"],
                {
                    "hold_reason": role["hold_reason"],
                    "recovery_episode": role["recovery_episode"],
                    "attempt_count": role["attempt_count"],
                },
            )
            stable.append(role["recovery_episode"])
        pinned = next((i for i in incidents if i["incident_id"] == dependencies.get(eid)), None)
        if pinned:
            add("pinned_dependency", pinned)
            stable.append(pinned["incident_id"])
        if eid in pending_levels:
            add("level_pending", pending_levels[eid])
        guide = guidance_records.get(eid)
        if (
            can_select
            and config.get("staffing") is not False
            and not role["birth_delivered"]
            and guide is not None
            and guide["state"] == "pending"
        ):
            add(
                "guidance_pending",
                {"attempts": guide["attempts"], "retry_at": guide["retry_at"]},
            )
        appointment = terms.get(eid, {"kind": "durable"})
        if appointment["kind"] == "temporary" and appointment["remaining_periods"] == 0:
            add("temporary_exhausted", appointment)
        if role["retry_at"] is not None and role["retry_at"] > now:
            add("retry_wait", {"retry_at": role["retry_at"]})
            deadlines.append(role["retry_at"])
        due = any(w["ready_at"] <= now for w in wakes[eid])
        future = [w["ready_at"] for w in wakes[eid] if w["ready_at"] > now]
        future += [r["due_at"] for r in reminders[eid] if r["due_at"] > now]
        waiting_on_owner = bool(asked[eid]) and not execution and not due
        if waiting_on_owner:
            # The owner's answer is the wake; a reminder may still come first.
            add("owner_request_pending", {"requests": asked[eid]})
            stable.extend(request["request_id"] for request in asked[eid])
        if not due:
            if any(r["due_at"] <= now for r in reminders[eid]):
                add(
                    "reminder_due",
                    {
                        "due_reminders": [
                            r["reminder_id"] for r in reminders[eid] if r["due_at"] <= now
                        ]
                    },
                )
            elif eid in review_available:
                add("idle_inbox_review_available", pending[eid])
                if future:
                    add("scheduled_wake", {"next_due_at": min(future)})
                    deadlines.append(min(future))
            elif future:
                add("scheduled_wake", {"next_due_at": min(future)})
                deadlines.append(min(future))
            elif pending.get(eid):
                add("pending_mail_no_wake", pending[eid])
            elif not waiting_on_owner:
                add("idle_no_wake")
        if len(active) >= config["max_active"] and not execution:
            add("firm_capacity", {"occupied": len(active), "limit": config["max_active"]})
        options = []
        if "accounts" in config:
            retained = bindings.get(role["session_id"])
            primary = role["execution_profile"]
            profiles = config["profiles"]
            names = (
                [retained["profile"]]
                if retained
                else [primary, *profiles.get(primary, {}).get("alternates", [])]
            )
            if not retained and primary not in profiles:
                add("profile_config_hold", {"profile": primary})
            for name in names:
                accounts = (
                    [retained["account_id"]]
                    if retained
                    else profiles.get(name, {}).get("accounts", [])
                )
                for account_id in accounts:
                    account = config["accounts"].get(account_id)
                    blockers = []
                    option_incidents = [
                        i
                        for i in incidents
                        if (i["scope"], i["dependency"])
                        in (("account", account_id), ("profile", name))
                    ]
                    if (
                        account is None
                        or retained
                        and account["provider"] != retained["provider"]
                    ):
                        blockers.append("account_config_hold")
                    if option_incidents:
                        blockers.extend(
                            i["scope"] + "_quota_hold"
                            if i["kind"] == "quota"
                            else i["scope"] + "_config_hold"
                            if i["kind"] == "config"
                            else i["scope"] + "_hold"
                            for i in option_incidents
                        )
                    # A retained conversation runs whatever its account's limit.
                    if (
                        not retained
                        and account
                        and occupancy[account_id] >= account["max_active"]
                    ):
                        blockers.append("account_capacity")
                    options.append(
                        {
                            "profile": name,
                            "account_id": account_id,
                            "blockers": sorted(set(blockers)),
                            "occupied": occupancy[account_id],
                            "limit": account.get("max_active") if account else None,
                            "incidents": option_incidents,
                            "next_check_at": min(
                                [
                                    i["until_at"]
                                    for i in option_incidents
                                    if i["until_at"] is not None
                                ],
                                default=None,
                            ),
                        }
                    )
            if options and all(o["blockers"] for o in options):
                for code in sorted({b for o in options for b in o["blockers"]}):
                    add(code)
                deadlines.extend(
                    o["next_check_at"] for o in options if o["next_check_at"] is not None
                )
            if not options:
                add("unknown")
            stable += [
                {
                    "account_id": o["account_id"],
                    "profile": o["profile"],
                    "blockers": o["blockers"],
                    "incidents": [i["incident_id"] for i in o["incidents"]],
                }
                for o in options
                if o["blockers"]
            ]
        if not reasons:
            add("ready" if due else "unknown")
        activity = (
            "retired"
            if role["employment"] == "retired"
            else execution["state"]
            if execution
            else "unknown"
            if reasons == ["unknown"]
            else "ready"
            if reasons == ["ready"]
            else "idle"
            if all(
                r in ("idle_no_wake", "pending_mail_no_wake", "scheduled_wake",
                      "idle_inbox_review_available") for r in reasons
            )
            else "blocked"
        )
        # A quota hold with no end time lifts only when someone clears it; a timed one
        # is a wait. The role needs someone only when every blocked option is held so.
        untimed_quota = any(r.endswith("_quota_hold") for r in reasons) and all(
            any(i["kind"] == "quota" and i["until_at"] is None for i in o["incidents"])
            for o in options
            if o["blockers"]
        )
        rows.append(
            {
                "id": "role:" + eid,
                "employee_id": eid,
                "address": role["address"],
                "identity": identity(dict(role)),
                "level": level_of(role, config),
                "guidance": guidance.view(db, role, config, guide),
                "activity": activity,
                "primary_reason": reasons[0],
                "reasons": reasons,
                "evidence": evidence,
                "pending_mail": pending.get(eid),
                "account_options": options,
                "appointment": appointment,
                "stable_evidence": stable,
                "next_check_at": min(deadlines) if deadlines else None,
                "sampled_at": now,
                "actionable_by": "owner_or_manager"
                if untimed_quota
                or any(
                    r in reasons
                    for r in (
                        "owner_paused",
                        "pinned_dependency",
                        "temporary_exhausted",
                        "refusal",
                        "attempts_exhausted",
                        "profile_config_hold",
                        "account_config_hold",
                        "account_hold",
                        "profile_hold",
                        "firm_stopped",
                        "owner_request_pending",
                    )
                )
                else "runtime_or_time",
                "evidence_limits": [
                    "Stored evidence only; no account selected or live host verified."
                ],
            }
        )
    return rows


def console_readiness(db, now, *, can_select=None):
    """Compact current readiness on the caller's connection, without reader pagination."""
    rows = []
    for row in readiness(db, now, can_select=can_select):
        blockers = []
        pinned = {fact["incident_id"] for fact in row["evidence"] if "incident_id" in fact}
        incidents = set(pinned)
        for option in row["account_options"]:
            incidents.update(i["incident_id"] for i in option["incidents"])
        alternative = any(not option["blockers"] for option in row["account_options"])
        for incident_id in sorted(incidents):
            blockers.append({
                "incident_id": incident_id,
                "alternative_account_usable": alternative and incident_id not in pinned,
            })
        for fact in row["evidence"]:
            if "requests" in fact:
                blockers.append({"request_ids": [q["request_id"] for q in fact["requests"]]})
            for key in ("retry_at", "hold_reason"):
                if fact.get(key) is not None:
                    blockers.append({key: fact[key]})
        rows.append({
            **{key: row[key] for key in (
                "employee_id", "address", "identity", "activity", "primary_reason",
                "reasons", "next_check_at", "actionable_by",
            )},
            "blockers": blockers,
        })
    return {"sampled_at": now, "rows": rows}
