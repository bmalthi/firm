"""Shared vocabulary, measures and queries for the analysis section modules."""

from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict

from .discovery import identity
from .errors import FirmError

COUNTERS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
COUNTER_FIELDS = (
    "memory_stall_usec",
    "memory_full_stall_usec",
    "cpu_stall_usec",
    "oom_kills",
    "swapouts",
)
ACTIVATION_FIELDS = (
    "activation_id,employee_id,session_id,state,created_at,launch_attempted_at,started_at,"
    "finished_at,next_intent,drain_requested_at,drain_presented_at,failure_category,failure,"
    "wake_snapshot"
)


def wake_reasons(snapshot):
    """The scheduling opportunities admission saw, decoded from its stored snapshot."""
    try:
        items = json.loads(snapshot)
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    return [
        {
            "reason": item.get("reason"),
            "priority": item.get("priority"),
            "ready_at": item.get("ready_at"),
            # Message opportunities carry the message id, which `conversations` already shows.
            "source_id": item.get("source_id") or None,
        }
        for item in items
        if isinstance(item, dict)
    ]


def batches(values, size: int = 500):
    items = sorted(values)
    for start in range(0, len(items), size):
        yield items[start : start + size]


def tool_group(tool):
    """Runtime tools carry their MCP server; everything else ran inside the guest."""
    parts = tool.split("__")
    return parts[1] if len(parts) >= 3 and parts[0] == "mcp" and parts[1] else "guest"


class AnalysisQueryError(ValueError):
    pass


class AnalysisNotFound(FirmError):
    pass


def measured(rows):
    result = {}
    for key in COUNTERS:
        values = [r[key] for r in rows if r.get(key) is not None]
        result[key] = {
            "value": sum(values) if values else None,
            "measured": len(values),
            "eligible": len(rows),
            "complete": len(values) == len(rows),
        }
    return result


def model_resolution(rows):
    """One last reported model per execution, including explicit unknowns."""
    known = sorted({r["resolved_model"] for r in rows if r.get("resolved_model") is not None})
    missing = sum(r.get("resolved_model") is None for r in rows)
    return {
        "resolved_models": known + ([None] if missing else []),
        "missing_resolved_model_identity": missing,
    }


def latency(values):
    valid = sorted(v for v in values if v is not None and math.isfinite(v) and v >= 0)
    return {
        "samples": len(valid),
        "invalid": len(values) - len(valid),
        "median_seconds": statistics.median(valid) if valid else None,
        "p95_seconds": valid[math.ceil(len(valid) * 0.95) - 1] if valid else None,
    }


def duration(start, finish):
    if start is None or finish is None or finish < start:
        return None
    return finish - start


def percentile(values, fraction=0.95):
    valid = sorted(value for value in values if value is not None)
    return valid[math.ceil(len(valid) * fraction) - 1] if valid else None


def present(rows, field):
    """The values a field was actually measured with."""
    return [row[field] for row in rows if row[field] is not None]


def counter_delta(before, after):
    """The increase of a cumulative counter; a decrease means it was reset, not measured."""
    if before is None or after is None or after < before:
        return None
    return after - before


def activations(db, start, end, employee_id, cutoffs, *, overlap=False):
    where = "created_at>=? AND created_at<?"
    args = [start, end]
    if overlap:
        where = "created_at<? AND (finished_at IS NULL OR finished_at>? OR created_at>=?)"
        args = [end, start, start]
    if employee_id:
        where += " AND employee_id=?"
        args.append(employee_id)
    args.append(cutoffs["activations"])
    return [
        dict(r)
        for r in db.execute(
            f"SELECT {ACTIVATION_FIELDS} FROM activations WHERE {where} AND rowid<=?", args
        )
    ]


def tool_calls(db, activation_ids):
    """What each of these work periods called, by tool name and count.

    Selected by activation rather than by its own cutoff, so a page's tally can
    never include a work period that page cannot show.
    """
    tallies = defaultdict(dict)
    for batch in batches(activation_ids):
        placeholders = ",".join("?" for _ in batch)
        for row in db.execute(
            "SELECT activation_id,tool,calls FROM activation_tool_calls "
            f"WHERE activation_id IN ({placeholders})",
            batch,
        ):
            tallies[row["activation_id"]][row["tool"]] = row["calls"]
    return tallies


def operations(db, activation_ids):
    """Mutating operations each work period asked for, by name only.

    The ledger's payloads and results hold message bodies and handoff notes and are
    never read here; it also sees only operations that carry a request id.
    """
    counts = defaultdict(dict)
    for batch in batches(activation_ids):
        placeholders = ",".join("?" for _ in batch)
        for row in db.execute(
            "SELECT activation_id,operation,COUNT(*) AS calls FROM requests "
            f"WHERE activation_id IN ({placeholders}) GROUP BY activation_id,operation",
            batch,
        ):
            counts[row["activation_id"]][row["operation"]] = row["calls"]
    return counts


def role_labels(db, rows):
    """Current display labels for employees on this page, not historical identity."""
    ids = {
        value
        for row in rows
        for value in (
            row.get("employee_id") or (row.get("label") if row.get("type") == "role" else None),
            row.get("author_id"),
        )
    } - {None}
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    return {
        row["employee_id"]: {
            "address": row["address"],
            "identity": identity(dict(row)),
            "employment": row["employment"],
        }
        for row in db.execute(
            "SELECT employee_id,address,public_profile,employment FROM roles "
            f"WHERE employee_id IN ({placeholders})",
            tuple(ids),
        )
    }
