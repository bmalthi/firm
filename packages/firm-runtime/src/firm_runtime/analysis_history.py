"""Best-effort observations recorded into the analysis event log."""

import json
import logging
import math
import threading
from functools import wraps

LOGGER = logging.getLogger(__name__)
_failures = set()
_failure_lock = threading.Lock()
RESOURCE_FIELDS = (
    "boot",
    "cpus",
    "memory_total_bytes",
    "memory_available_bytes",
    "memory_stall_usec",
    "memory_full_stall_usec",
    "cpu_stall_usec",
    "cpu_usec",
    "oom_kills",
    "swapouts",
    "compressed_bytes",
    "pressure_level",
    "disk_used_bytes",
    "disk_total_bytes",
    "host_footprint_bytes",
    "host_cpu_usec",
)
ROLE_FIELDS = (
    "employment",
    "execution_profile",
    "hold_reason",
    "retry_at",
    "recovery_episode",
    "attempt_count",
)
EVENT_KINDS = frozenset(
    "analysis.started analysis.stopped analysis.gap firm.state_changed role.created "
    "role.retired role.paused role.resumed role.routed role.retry_scheduled role.held "
    "role.retry_authorized activation.handoff_saved appointment.started appointment.renewed "
    "appointment.promoted summary.bound context.pressure_changed context.compaction_observed "
    "readiness.observed mail.presented level.chosen level.defaulted github.token_minted "
    "github.token_refused github.repository_created github.access_granted "
    "github.request_refused mac.disk request.opened request.granted request.denied "
    "request.withdrawn guidance.chosen guidance.defaulted guidance.owner_set "
    "guidance.automatic guidance.removed".split()
)
EVENT_FIELDS = frozenset(
    "session_id provider model effort account_id profile fresh before after employment "
    "execution_profile hold_reason retry_at recovery_episode attempt_count previous_episode "
    "failure_category next kind remaining_periods used_periods added_periods employee_id epoch "
    "value previous cause baseline current_context_tokens context_window activity reasons "
    "next_check_at evidence blockers incidents model_class reason attempts repositories access "
    "expires_at error repository source messages senders lease_id station phase free_bytes "
    "total_bytes reclaimed_bytes reclaim completed timed_out refused categories category "
    "count bytes skipped skipped_bytes skipped_reasons simulators step returncode said "
    "request_id resource purpose scope functions removed state revision immediate".split()
)


def public_event(value):
    if isinstance(value, dict):
        return {k: public_event(v) for k, v in value.items() if k in EVENT_FIELDS}
    if isinstance(value, list):
        return [public_event(v) for v in value]
    return value


def _unknown_fields(value):
    if isinstance(value, dict):
        own = {key for key in value if key not in EVENT_FIELDS}
        return own.union(*(_unknown_fields(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(_unknown_fields(item) for item in value))
    return set()


def best_effort(function):
    """Isolate only observation work; never wrap the underlying domain operation."""

    @wraps(function)
    def guarded(db, *args, **kwargs):
        opened = False
        try:
            db.execute("SAVEPOINT analysis_recording")
            opened = True
            result = function(db, *args, **kwargs)
            db.execute("RELEASE analysis_recording")
            return result
        except Exception:
            LOGGER.exception("Analysis recording failed; observation coverage is incomplete")
            if opened and db.in_transaction:
                try:
                    db.execute("ROLLBACK TO analysis_recording")
                    db.execute("RELEASE analysis_recording")
                except Exception:
                    LOGGER.exception("Could not restore analysis savepoint")
            try:
                with _failure_lock:
                    _failures.add(db.execute("PRAGMA database_list").fetchone()[2])
            except Exception:
                # The original failure is logged; the database may be unavailable.
                pass
            return None

    return guarded


def recording_failed(path):
    with _failure_lock:
        return str(path) in _failures


def _record(
    db, now, event_kind, employee_id=None, activation_id=None, summary_run_id=None, **payload
):
    if event_kind not in EVENT_KINDS:
        raise ValueError("unknown analysis event kind")
    unknown = _unknown_fields(payload)
    if unknown:
        LOGGER.warning(
            "Dropping unknown analysis event fields from %s: %s",
            event_kind,
            ", ".join(sorted(unknown)),
        )
    body = json.dumps(
        public_event(payload), separators=(",", ":"), sort_keys=True, allow_nan=False
    )
    if len(body.encode()) > 4096:
        raise ValueError("analysis event exceeds 4 KiB")
    path = db.execute("PRAGMA database_list").fetchone()[2]
    if recording_failed(path):
        db.execute(
            "INSERT INTO analysis_events(observed_at,kind,payload_json) "
            "VALUES(?,'analysis.gap','{}')",
            (now,),
        )
    result = db.execute(
        "INSERT INTO analysis_events(observed_at,kind,employee_id,activation_id,"
        "summary_run_id,payload_json) VALUES(?,?,?,?,?,?)",
        (now, event_kind, employee_id, activation_id, summary_run_id, body),
    ).lastrowid
    with _failure_lock:
        _failures.discard(path)
    return result


record = best_effort(_record)


@best_effort
def role_changed(db, now, before, employee_id, *, activation_id=None, category=None):
    after = dict(
        db.execute(
            "SELECT " + ",".join(ROLE_FIELDS) + " FROM roles WHERE employee_id=?",
            (employee_id,),
        ).fetchone()
    )
    old = {key: before[key] for key in ROLE_FIELDS} if before else None
    kinds = []
    if old is None:
        kinds.append("role.created")
    else:
        if old["employment"] != after["employment"]:
            kinds.append(
                {"active": "role.resumed", "paused": "role.paused", "retired": "role.retired"}[
                    after["employment"]
                ]
            )
        if old["execution_profile"] != after["execution_profile"]:
            kinds.append("role.routed")
        if old["hold_reason"] != after["hold_reason"] and after["hold_reason"]:
            kinds.append("role.held")
        if old["retry_at"] != after["retry_at"] and after["retry_at"] is not None:
            kinds.append("role.retry_scheduled")
    for kind in kinds:
        _record(
            db,
            now,
            kind,
            employee_id,
            activation_id,
            before=old,
            after=after,
            failure_category=category,
        )


@best_effort
def firm_changed(db, now, before):
    state = db.execute("SELECT state FROM firm").fetchone()[0]
    if before != state:
        _record(db, now, "firm.state_changed", before=before, after=state)


@best_effort
def appointment_started(db, now, employee_id):
    activation = db.execute(
        "SELECT activation_id FROM activations WHERE employee_id=? AND state='admitted'",
        (employee_id,),
    ).fetchone()
    terms = dict(
        db.execute("SELECT * FROM appointments WHERE employee_id=?", (employee_id,)).fetchone()
    )
    _record(
        db,
        now,
        "appointment.started",
        employee_id,
        activation[0] if activation else None,
        **{k: terms[k] for k in ("kind", "remaining_periods", "used_periods")},
    )


@best_effort
def summary_bound(db, now, run_id, caller_session_id, reservation, *, activation_id=None):
    caller = db.execute(
        "SELECT employee_id FROM context_sessions WHERE session_id=?", (caller_session_id,)
    ).fetchone()
    _record(
        db,
        now,
        "summary.bound",
        caller[0] if caller else None,
        activation_id,
        summary_run_id=run_id,
        session_id=caller_session_id,
        **{key: reservation.get(key) for key in ("provider", "model", "effort", "account_id")},
    )


@best_effort
def context_observed(db, now, session_id, cause):
    # Observe accepted counters; do not invoke the read gate or guidance writer.
    row = dict(
        db.execute("SELECT * FROM context_sessions WHERE session_id=?", (session_id,)).fetchone()
    )
    window = row["soft_context_window"] or row["provider_context_window"]
    current = row["current_context_tokens"]
    level = None
    if window is not None and current is not None:
        level = (
            "handoff_required"
            if current >= max(0, window - row["handoff_reserve"])
            else "advisory"
            if current >= math.ceil(window * row["advisory_fraction"])
            else "normal"
        )
    for kind, value in (
        ("context.pressure_changed", level),
        ("context.compaction_observed", row["native_compactions"]),
    ):
        prior = db.execute(
            "SELECT payload_json FROM analysis_events WHERE employee_id=? AND kind=? "
            "AND json_extract(payload_json,'$.session_id')=? ORDER BY sequence DESC LIMIT 1",
            (row["employee_id"], kind, session_id),
        ).fetchone()
        previous = json.loads(prior[0])["value"] if prior else None
        if value == previous:
            continue
        if kind.endswith("compaction_observed") and (value is None or value <= (previous or 0)):
            continue
        _record(
            db,
            now,
            kind,
            row["employee_id"],
            session_id=session_id,
            value=value,
            previous=previous,
            cause=cause,
            baseline=prior is None,
            current_context_tokens=current,
            context_window=window,
        )
