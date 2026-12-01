"""Each role's current readiness: why it is or is not running, from stored evidence."""

from __future__ import annotations

from collections import defaultdict
from types import SimpleNamespace

from . import guidance
from .accounts import usage as account_usage
from .analysis_common import duration
from .discovery import identity
from .levels import level_of
from .requests import pending_requests
from .scheduling import IDLE_REVIEW_SOURCE
from .store import Store

# Reasons only the owner or a manager can clear.
_OWNER_ACTIONABLE = (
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


def readiness(db, now, employee_id=None, cutoff=None, *, can_select=None):
    facts = _load_facts(db, now, can_select)
    rows = []
    for role in db.execute("SELECT rowid,* FROM roles ORDER BY (employment='retired'), rowid"):
        eid = role["employee_id"]
        if employee_id and eid != employee_id or cutoff is not None and role["rowid"] > cutoff:
            continue
        rows.append(_role_row(db, now, role, facts))
    return rows


def _load_facts(db, now, can_select):
    """Read the firm-wide state each role is judged against, once per call."""
    firm = db.execute("SELECT state FROM firm").fetchone()
    config = Store.config(db)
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
        row["employee_id"]
        for row in db.execute(
            "SELECT employee_id FROM (" + IDLE_REVIEW_SOURCE + ")", (now, now)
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
    occupancy = {}

    def occupied(account_id):
        # The slot count admission uses, read once per account.
        if account_id not in occupancy:
            occupancy[account_id] = account_usage(db, account_id, now)
        return occupancy[account_id]

    return SimpleNamespace(
        firm=firm,
        config=config,
        host=host,
        can_select=can_select,
        active=active,
        terms=terms,
        wakes=wakes,
        reminders=reminders,
        pending=pending,
        review_available=review_available,
        incidents=incidents,
        dependencies=dependencies,
        asked=asked,
        pending_levels=pending_levels,
        guidance_records=guidance_records,
        bindings=bindings,
        occupied=occupied,
    )


def _role_row(db, now, role, facts):
    """One role's readiness row: its reasons in order, account options and evidence."""
    eid = role["employee_id"]
    config = facts.config
    reasons, evidence, stable, deadlines = [], [], [], []

    def add(code, fact=None):
        if code not in reasons:
            reasons.append(code)
        if fact is not None:
            evidence.append(fact)

    execution = facts.active.get(eid)
    if role["employment"] == "retired":
        add("retired")
        if execution:
            add(execution["state"], execution)
            stable.append(execution["activation_id"])
            add("exit_pending")
        guide = facts.guidance_records.get(eid)
        appointment = facts.terms.get(eid, {"kind": "durable"})
        return {
            "id": "role:" + eid,
            "employee_id": eid,
            "address": role["address"],
            "identity": identity(dict(role)),
            "level": level_of(role, config),
            "guidance": guidance.view(db, role, config, guide),
            "activity": "retired",
            "primary_reason": reasons[0],
            "reasons": reasons,
            "evidence": evidence,
            "pending_mail": None,
            "account_options": [],
            "appointment": appointment,
            "stable_evidence": stable,
            "next_check_at": None,
            "sampled_at": now,
            "actionable_by": None,
            "evidence_limits": [
                "Stored evidence only; no account selected or live host verified."
            ],
        }
    guide, appointment = _state_reasons(now, role, execution, facts, add, stable, deadlines)
    due = _wake_reasons(now, eid, execution, facts, add, stable, deadlines)
    if len(facts.active) >= config["max_active"] and not execution:
        add("firm_capacity", {"occupied": len(facts.active), "limit": config["max_active"]})
    options = []
    if "accounts" in config:
        options = _account_options(role, facts, add, stable, deadlines)
    if not reasons:
        add("ready" if due else "unknown")
    activity = _activity(role, execution, reasons)
    actionable_by = _actionable_by(reasons, options)
    return {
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
        "pending_mail": facts.pending.get(eid),
        "account_options": options,
        "appointment": appointment,
        "stable_evidence": stable,
        "next_check_at": min(deadlines) if deadlines else None,
        "sampled_at": now,
        "actionable_by": actionable_by,
        "evidence_limits": [
            "Stored evidence only; no account selected or live host verified."
        ],
    }


def _state_reasons(now, role, execution, facts, add, stable, deadlines):
    """Add the reasons from the role's, firm's and host's recorded state.

    Returns the role's guidance record and appointment terms.
    """
    eid = role["employee_id"]
    firm = facts.firm
    host = facts.host
    config = facts.config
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
    pinned = next(
        (i for i in facts.incidents if i["incident_id"] == facts.dependencies.get(eid)), None
    )
    if pinned:
        add("pinned_dependency", pinned)
        stable.append(pinned["incident_id"])
    if eid in facts.pending_levels:
        add("level_pending", facts.pending_levels[eid])
    guide = facts.guidance_records.get(eid)
    if (
        facts.can_select
        and config.get("staffing") is not False
        and not role["birth_delivered"]
        and guide is not None
        and guide["state"] == "pending"
    ):
        add(
            "guidance_pending",
            {"attempts": guide["attempts"], "retry_at": guide["retry_at"]},
        )
    appointment = facts.terms.get(eid, {"kind": "durable"})
    if appointment["kind"] == "temporary" and appointment["remaining_periods"] == 0:
        add("temporary_exhausted", appointment)
    if role["retry_at"] is not None and role["retry_at"] > now:
        add("retry_wait", {"retry_at": role["retry_at"]})
        deadlines.append(role["retry_at"])
    return guide, appointment


def _wake_reasons(now, eid, execution, facts, add, stable, deadlines):
    """Add the reasons from the role's wakes, reminders, mail and owner requests.

    Returns whether a wake is due now.
    """
    wakes = facts.wakes
    reminders = facts.reminders
    asked = facts.asked
    pending = facts.pending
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
        elif eid in facts.review_available:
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
    return due


def _account_options(role, facts, add, stable, deadlines):
    """List every account the role could run on with what blocks each one.

    Adds the blockers as reasons when every option is blocked.
    """
    config = facts.config
    incidents = facts.incidents
    occupied = facts.occupied
    options = []
    retained = facts.bindings.get(role["session_id"])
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
                and occupied(account_id) >= account["max_active"]
            ):
                blockers.append("account_capacity")
            options.append(
                {
                    "profile": name,
                    "account_id": account_id,
                    "blockers": sorted(set(blockers)),
                    "occupied": occupied(account_id),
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
    return options


def _activity(role, execution, reasons):
    """The one-word activity the role's reasons add up to."""
    return (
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


def _actionable_by(reasons, options):
    """Whether the owner or a manager must act, or runtime and time will clear it."""
    # A quota hold with no end time lifts only when someone clears it; a timed one
    # is a wait. The role needs someone only when every blocked option is held so.
    untimed_quota = any(r.endswith("_quota_hold") for r in reasons) and all(
        any(i["kind"] == "quota" and i["until_at"] is None for i in o["incidents"])
        for o in options
        if o["blockers"]
    )
    return (
        "owner_or_manager"
        if untimed_quota or any(r in reasons for r in _OWNER_ACTIONABLE)
        else "runtime_or_time"
    )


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
