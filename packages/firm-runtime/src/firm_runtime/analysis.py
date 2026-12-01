"""Snapshot-based, read-only analysis of one existing firm's recorded behavior.

The reader validates a query, opens one read-only snapshot and pages each section's
rows; the sections themselves are computed by the `analysis_*` modules.
"""

from __future__ import annotations

import base64
import json
import math
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from . import analysis_activity, analysis_common, analysis_infra, analysis_mail, analysis_readiness
from .analysis_common import (
    ACTIVATION_FIELDS,
    COUNTER_FIELDS,
    COUNTERS,
    AnalysisNotFound,
    AnalysisQueryError,
    _batches,
    counter_delta,
    duration,
    latency,
    measured,
    model_resolution,
    percentile,
    present,
    tool_group,
    wake_reasons,
)
from .analysis_history import public_event, recording_failed
from .disk_policy import disk_state
from .errors import FirmError

__all__ = [
    "ACTIVATION_FIELDS",
    "COUNTERS",
    "COUNTER_FIELDS",
    "SECTIONS",
    "TABLES",
    "AnalysisNotFound",
    "AnalysisQueryError",
    "AnalysisReader",
    "_batches",
    "counter_delta",
    "disk_state",
    "duration",
    "latency",
    "measured",
    "model_resolution",
    "percentile",
    "present",
    "public_event",
    "tool_group",
    "wake_reasons",
]

SECTIONS = (
    "overview",
    "timeline",
    "usage",
    "conversations",
    "inbox",
    "readiness",
    "mac",
    "resources",
    "network",
)
TABLES = (
    "activations",
    "messages",
    "summary_runs",
    "analysis_events",
    "roles",
    "execution_incidents",
    "mac_leases",
    "mac_lease_events",
    "mac_operations",
    "resource_samples",
    "sandbox_runs",
    "sandbox_run_settlements",
)


class AnalysisReader:
    def __init__(self, path, *, clock=time.time, network_status=None):
        self.path = Path(path).resolve()
        self.clock = clock
        # The sandbox's live network view, for the network section; None for an export.
        self.network_status = network_status

    @contextmanager
    def snapshot(self):
        db = None
        try:
            db = sqlite3.connect(
                self.path.as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=2
            )
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            # Establish the SQLite snapshot before capturing its observation time.
            if db.execute("SELECT firm_id FROM firm").fetchone() is None:
                raise FirmError("Firm database is not initialized")
            yield db, self.clock()
        except sqlite3.Error as exc:
            raise FirmError(
                "Cannot read firm analysis; check that firm.sqlite3 exists, is "
                "readable, and contains an initialized firm: " + str(exc)
            ) from exc
        finally:
            if db is not None:
                db.close()

    def read(
        self,
        section=None,
        *,
        from_at=None,
        until=None,
        employee_id=None,
        limit=100,
        cursor=None,
        conversation_id=None,
        row_type=None,
    ):
        if section is not None and section not in SECTIONS:
            raise AnalysisQueryError("Unknown analysis section")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise AnalysisQueryError("limit must be an integer from 1 to 500")
        allowed_types = {
            "timeline": {"activation", "llm"},
            "usage": {"role", "model", "session", "workload", "tool", "llm"},
            "mac": {"lease", "busy", "disk_full", "operation"},
            "resources": {"run", "role", "summary_run"},
        }
        if row_type is not None and row_type not in allowed_types.get(section, set()):
            raise AnalysisQueryError("Invalid row type for this section")
        token = None
        if cursor:
            try:
                if len(cursor) > 8192:
                    raise ValueError
                token = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
                if not isinstance(token, dict) or token["section"] != section:
                    raise ValueError
                if (
                    token["employee_id"] != employee_id
                    or token["conversation_id"] != conversation_id
                ):
                    raise ValueError
                if token.get("row_type") != row_type:
                    raise ValueError
                if not isinstance(token["after"], str):
                    raise ValueError
                if set(token["cutoffs"]) != set(TABLES):
                    raise ValueError
                if any(type(v) is not int or v < 0 for v in token["cutoffs"].values()):
                    raise ValueError
                for supplied, saved in ((from_at, token["from"]), (until, token["until"])):
                    if supplied is not None and float(supplied) != saved:
                        raise ValueError
                from_at, until = token["from"], token["until"]
            except (ValueError, TypeError, KeyError, UnicodeError) as exc:
                raise AnalysisQueryError("Invalid cursor or cursor filters do not match") from exc
        with self.snapshot() as (db, now):
            firm = dict(db.execute("SELECT firm_id,state,created_at FROM firm").fetchone())
            try:
                end = now if until is None else float(until)
                start = end - 86400 if from_at is None else float(from_at)
                if not math.isfinite(start) or not math.isfinite(end) or start >= end:
                    raise ValueError
            except (ValueError, TypeError) as exc:
                raise AnalysisQueryError(
                    "from and until must be finite UTC epochs with from < until"
                ) from exc
            if (
                employee_id
                and not db.execute(
                    "SELECT 1 FROM roles WHERE employee_id=?", (employee_id,)
                ).fetchone()
            ):
                raise AnalysisNotFound("Unknown employee identity")
            if (
                conversation_id
                and not db.execute(
                    "SELECT 1 FROM conversations WHERE conversation_id=?", (conversation_id,)
                ).fetchone()
            ):
                raise AnalysisNotFound("Unknown conversation")
            cutoffs = {
                table: db.execute(f"SELECT COALESCE(MAX(rowid),0) FROM {table}").fetchone()[0]
                for table in TABLES
            }
            if token:
                cutoffs = token["cutoffs"]
            meta = {
                "firm_id": firm["firm_id"],
                "sampled_at": now,
                "window": {"from": start, "until": end},
                "coverage": self.coverage(db, now),
                "firm_state": firm["state"],
            }
            context = (db, now, start, end, employee_id, cutoffs)
            sections = SECTIONS if section is None else (section,)
            result = dict(meta)
            for name in sections:
                if name == "overview":
                    data = self.overview(*context)
                elif name == "timeline":
                    data = self.timeline(*context)
                elif name == "usage":
                    data = self.usage(*context)
                elif name == "conversations":
                    data = self.conversations(*context, conversation_id=conversation_id)
                elif name == "inbox":
                    data = self.inbox(db, now, employee_id, cutoffs["messages"])
                elif name == "mac":
                    data = self.mac(*context)
                elif name == "resources":
                    data = self.resources(*context)
                elif name == "network":
                    data = self.network(db, now)
                    result["coverage"]["limits"].extend(data.pop("coverage_limits"))
                else:
                    data = {"rows": self.readiness(db, now, employee_id, cutoffs["roles"])}
                rows = sorted(data.pop("rows", []), key=lambda r: r["id"])
                if row_type is not None:
                    rows = [r for r in rows if r["type"] == row_type]
                # Activity reads newest first: work periods by request, LLM calls by start.
                newest_first = name == "timeline" and row_type in {"activation", "llm"}
                if newest_first:
                    at = "created_at" if row_type == "activation" else "started_at"
                    rows.sort(key=lambda r: (-r[at], r["id"]))
                total_rows = len(rows)
                if token:
                    if newest_first:
                        after = next(
                            (i for i, row in enumerate(rows) if row["id"] == token["after"]), None
                        )
                        if after is None:
                            raise AnalysisQueryError("Cursor work period no longer exists")
                        rows = rows[after + 1 :]
                    else:
                        rows = [r for r in rows if r["id"] > token["after"]]
                shown = rows[:limit]
                has_more = len(rows) > limit
                next_cursor = None
                if has_more:
                    value = {
                        "section": name,
                        "employee_id": employee_id,
                        "conversation_id": conversation_id,
                        "row_type": row_type,
                        "from": start,
                        "until": end,
                        "cutoffs": cutoffs,
                        "after": shown[-1]["id"],
                    }
                    next_cursor = base64.urlsafe_b64encode(json.dumps(value).encode()).decode()
                data.update(
                    rows=shown,
                    total_rows=total_rows,
                    has_more=has_more,
                    next_cursor=next_cursor,
                    role_labels=self.role_labels(db, shown),
                )
                if section is None:
                    result[name] = data
                else:
                    result.update(data)
            return result

    def coverage(self, db, now):
        boundary = db.execute("SELECT MIN(observed_at) FROM analysis_events").fetchone()[0]
        row = db.execute(
            "SELECT kind,observed_at FROM analysis_events WHERE kind IN "
            "('analysis.started','analysis.stopped','readiness.observed') "
            "ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        last_host = dict(row) if row else None
        gaps = db.execute(
            "SELECT COUNT(*) FROM analysis_events WHERE kind='analysis.gap'"
        ).fetchone()[0]
        limits = [
            "Recording is best effort; host gaps are not measured waiting time.",
            "Tool tallies are read from the provider's own log when a work period is "
            "collected, so an empty tally is a period that was not measured — a lost log "
            "or a provider without an extractor — as much as one that called nothing.",
            "Unknown counters and identity are not inferred from current profiles.",
            "Resolved models are the last non-empty provider-reported identity per execution, "
            "not a per-request accounting or a guarantee of the next execution's model. "
            "Missing reports are unknown, never inferred from configured aliases.",
            "Current dispositions, usage and readiness are sampled now, not at window end.",
        ]
        stale_disk = sorted(
            machine
            for machine, state in self.disk_states(db, now).items()
            if state["stale"] or state["unknown"]
        )
        if stale_disk:
            limits.append(
                "Disk readings for " + ", ".join(stale_disk) + " are stale or unknown; "
                "low_disk is not asserted for them."
            )
        return {
            "journal_recording_from": boundary,
            "recorded_gaps": gaps,
            "recording_failure_pending": recording_failed(self.path),
            "last_host_observation": last_host,
            "host_liveness": "unverified",
            "historical_identity": "captured bindings only",
            "limits": limits,
        }

    # Each section is computed by its own module; the reader keeps every method name.
    activations = staticmethod(analysis_common.activations)
    tool_calls = staticmethod(analysis_common.tool_calls)
    operations = staticmethod(analysis_common.operations)
    role_labels = staticmethod(analysis_common.role_labels)
    events = staticmethod(analysis_activity.events)
    timeline = staticmethod(analysis_activity.timeline)
    usage = staticmethod(analysis_activity.usage)
    conversations = staticmethod(analysis_mail.conversations)
    inbox = staticmethod(analysis_mail.inbox)
    readiness = staticmethod(analysis_readiness.readiness)
    console_readiness = staticmethod(analysis_readiness.console_readiness)
    mac = staticmethod(analysis_infra.mac)
    disk_states = staticmethod(analysis_infra.disk_states)
    machines = staticmethod(analysis_infra.machines)
    resources = staticmethod(analysis_infra.resources)

    def network(self, db, now):
        return analysis_infra.network(db, now, self.network_status)

    def overview(self, db, now, start, end, employee_id, cutoffs):
        readiness = self.readiness(db, now, employee_id, cutoffs["roles"])
        activations = self.activations(db, start, end, employee_id, cutoffs)
        disks = self.disk_states(db, now)
        return {
            "rows": readiness,
            "readiness_counts": dict(Counter(r["activity"] for r in readiness)),
            # A fact about the firm, not a reason on a role: a low disk blocks nobody
            # until it is full. The host is the owner's own Mac and is left out.
            "low_disk": {
                machine: state
                for machine, state in sorted(disks.items())
                if machine != "host" and state["low_disk"]
            },
            "admitted_executions": len(activations),
            "outcomes": dict(Counter(a["state"] for a in activations)),
        }
