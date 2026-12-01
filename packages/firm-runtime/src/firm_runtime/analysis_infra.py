"""Analysis of the machines: Mac leases, disk, resource samples and network egress."""

from __future__ import annotations

import json
import statistics
from collections import defaultdict

from firm_sandbox import SandboxError

from . import analysis_common
from .analysis_common import (
    COUNTER_FIELDS,
    batches,
    counter_delta,
    duration,
    percentile,
    present,
)
from .disk_policy import disk_state
from .errors import FirmError
from .hosts import granted_hosts
from .requests import pending_requests
from .store import Store
from .workspaces import sandbox_role_id


def _lease_disk(db, leases, cutoff):
    """Each lease's disk reading at acquire and release, from its `mac.disk` events.

    Read by role, which the journal indexes, not by time: a lease that began before
    the window still has its acquire reading. A lease without events is unknown.
    """
    unknown = {
        "free_bytes": None, "total_bytes": None, "reclaimed_bytes": None,
        "reclaim": None, "simulators": None,
    }
    readings = {
        row["lease_id"]: {"acquired": unknown, "released": unknown} for row in leases
    }
    for employee_id in sorted({row["employee_id"] for row in leases}):
        for event in db.execute(
            "SELECT payload_json FROM analysis_events WHERE employee_id=? "
            "AND kind='mac.disk' AND sequence<=? ORDER BY sequence",
            (employee_id, cutoff),
        ):
            payload = json.loads(event["payload_json"])
            phase = {"acquire": "acquired", "release": "released"}.get(payload.get("phase"))
            if phase and payload.get("lease_id") in readings:
                # A lease released twice keeps the later reading.
                readings[payload["lease_id"]][phase] = {
                    key: payload.get(key) for key in unknown
                }
    return readings


def _disk_refusals(db, start, end, employee_id, cutoff):
    """Admission refusals below the disk floor: the same evidence, with no lease.

    From `mac.disk` events recorded without a lease_id (phase `refused`), windowed
    by observation time like a busy event, since a refusal has no acquire to anchor it.
    """
    query = (
        "SELECT sequence,observed_at,employee_id,activation_id,payload_json "
        "FROM analysis_events WHERE sequence<=? AND kind='mac.disk' "
        "AND observed_at>=? AND observed_at<?"
    )
    parameters = [cutoff, start, end]
    if employee_id:
        query += " AND employee_id=?"
        parameters.append(employee_id)
    rows = []
    for row in db.execute(query, parameters):
        payload = json.loads(row["payload_json"])
        if payload.get("phase") != "refused":
            continue
        rows.append(
            {
                "id": f"disk_full:{row['sequence']:012d}",
                "type": "disk_full",
                "employee_id": row["employee_id"],
                "activation_id": row["activation_id"],
                "at": row["observed_at"],
                # A refused station granted no lease, so there is none to name.
                "lease_id": None,
                "station": payload.get("station"),
                "free_bytes": payload.get("free_bytes"),
                "total_bytes": payload.get("total_bytes"),
                "reclaimed_bytes": payload.get("reclaimed_bytes"),
                # What the reclaim before this refusal removed, and what it left.
                "reclaim": payload.get("reclaim"),
            }
        )
    return rows


def mac(db, now, start, end, employee_id, cutoffs):
    """Leases, refusals (busy or too full) and brokered desktop calls over the window."""
    rows, by_role = [], defaultdict(
        lambda: {"leases": 0, "busy": 0, "disk_full": 0, "held_seconds": 0.0}
    )
    query = "SELECT rowid,* FROM mac_leases WHERE rowid<=? AND acquired_at<? " \
            "AND (released_at IS NULL OR released_at>=?)"
    parameters = [cutoffs["mac_leases"], end, start]
    if employee_id:
        query += " AND employee_id=?"
        parameters.append(employee_id)
    for row in db.execute(query, parameters):
        finish = row["released_at"] if row["released_at"] is not None else now
        held = duration(max(row["acquired_at"], start), min(finish, end))
        by_role[row["employee_id"]]["leases"] += 1
        by_role[row["employee_id"]]["held_seconds"] += held or 0
        rows.append(
            {
                "id": "lease:" + row["lease_id"],
                "type": "lease",
                "lease_id": row["lease_id"],
                "station": row["station"],
                "employee_id": row["employee_id"],
                "activation_id": row["activation_id"],
                "acquired_at": row["acquired_at"],
                "released_at": row["released_at"],
                "open": row["released_at"] is None,
                "duration_seconds": duration(row["acquired_at"], finish),
                "outcome": row["outcome"],
                "checks": json.loads(row["checks_json"] or "{}"),
            }
        )
    disk = _lease_disk(db, rows, cutoffs["analysis_events"])
    for row in rows:
        row["disk"] = disk[row["lease_id"]]
    query = "SELECT rowid,* FROM mac_lease_events WHERE rowid<=? AND at>=? AND at<? " \
            "AND event='busy'"
    parameters = [cutoffs["mac_lease_events"], start, end]
    if employee_id:
        query += " AND employee_id=?"
        parameters.append(employee_id)
    for row in db.execute(query, parameters):
        by_role[row["employee_id"]]["busy"] += 1
        rows.append(
            {
                "id": f"busy:{row['rowid']:012d}",
                "type": "busy",
                "employee_id": row["employee_id"],
                "activation_id": row["activation_id"],
                "at": row["at"],
                # A busy refusal is about every station at once, so both are null.
                "lease_id": row["lease_id"],
                "station": row["station"],
            }
        )
    for row in _disk_refusals(db, start, end, employee_id, cutoffs["analysis_events"]):
        by_role[row["employee_id"]]["disk_full"] += 1
        rows.append(row)
    query = "SELECT rowid,* FROM mac_operations WHERE rowid<=? AND at>=? AND at<?"
    parameters = [cutoffs["mac_operations"], start, end]
    if employee_id:
        query += " AND employee_id=?"
        parameters.append(employee_id)
    durations, by_operation = defaultdict(list), {}
    for row in db.execute(query, parameters):
        durations[row["op"]].append((row["duration_ms"], row["outcome"]))
        rows.append(
            {
                "id": f"operation:{row['rowid']:012d}",
                "type": "operation",
                "employee_id": row["employee_id"],
                "activation_id": row["activation_id"],
                "at": row["at"],
                "lease_id": row["lease_id"],
                "station": row["station"],
                "op": row["op"],
                "duration_ms": row["duration_ms"],
                "outcome": row["outcome"],
            }
        )
    for op, measured_calls in durations.items():
        values = [value for value, _ in measured_calls]
        by_operation[op] = {
            "count": len(values),
            "median_duration_ms": statistics.median(values),
            "max_duration_ms": max(values),
            "failures": sum(1 for _, outcome in measured_calls if outcome != "ok"),
        }
    return {
        "rows": rows,
        "by_role": dict(by_role),
        "by_operation": by_operation,
        "semantics": "A lease row's disk is the Mac VM's machine-wide free space at "
        "that moment (acquire, release), not what the lease itself used; a lease "
        "recorded before this figure existed reads as unknown. `reclaimed_bytes` is "
        "the station's own figure, from that reclaim alone; `reclaim` says per category "
        "what it removed and what it skipped or ran out of time for, and `simulators` "
        "which simulator step completed and, for one that failed without timing out, "
        "its `returncode` and the end of what it `said`, since reclaiming less than "
        "hoped still releases clean. A `disk_full` row is the same evidence for a station that "
        "refused admission, one row for each full station, so it names no lease.",
    }


def disk_states(db, now):
    """Current machines' disk state, from each one's latest resource sample.

    Unbounded by any window: what a machine looks like right now, for the overview and
    the console, not a historical figure. The sandbox samples only host, linux and
    mac (one VM carrying all stations); other names belong only to history.
    A machine never sampled is absent.
    """
    rows = db.execute(
        "SELECT r.machine,r.disk_used_bytes,r.disk_total_bytes,r.observed_at "
        "FROM resource_samples r JOIN (SELECT machine,MAX(sequence) AS sequence "
        "FROM resource_samples WHERE machine IN ('host','linux','mac') "
        "GROUP BY machine) latest "
        "ON latest.machine=r.machine AND latest.sequence=r.sequence"
    )
    return {row["machine"]: disk_state(dict(row), now) for row in rows}


def machines(db, start, end, cutoffs):
    """Each machine's counters over the window, from consecutive same-boot samples.

    Cumulative counters are summed as deltas, so a one-minute interval loses nothing
    but short dips in available memory. A reboot resets them, so a pair that crosses
    one contributes nothing. Disk is also reported as of the window's last sample,
    named accordingly so it is never mistaken for `disk_states`' current reading.
    """
    samples = defaultdict(list)
    for row in db.execute(
        "SELECT * FROM resource_samples WHERE observed_at>=? AND observed_at<? "
        "AND sequence<=? ORDER BY machine,observed_at,sequence",
        (start, end, cutoffs["resource_samples"]),
    ):
        samples[row["machine"]].append(dict(row))
    result = {}
    for machine, rows in samples.items():
        # A cumulative counter contributes only across a valid same-boot pair.
        # Missing and reset-only counters remain unknown rather than becoming zero.
        totals = dict.fromkeys(COUNTER_FIELDS)
        utilization, gap = [], None
        for before, after in zip(rows, rows[1:], strict=False):
            elapsed = after["observed_at"] - before["observed_at"]
            gap = elapsed if gap is None else max(gap, elapsed)
            if before["boot"] is None or before["boot"] != after["boot"] or elapsed <= 0:
                continue
            for field in COUNTER_FIELDS:
                delta = counter_delta(before[field], after[field])
                if delta is not None:
                    totals[field] = (totals[field] or 0) + delta
            # The Mac guest has no cheap CPU counter; the host measures its process.
            busy = counter_delta(before["cpu_usec"], after["cpu_usec"])
            if busy is None:
                busy = counter_delta(before["host_cpu_usec"], after["host_cpu_usec"])
            if busy is not None and after["cpus"]:
                utilization.append(busy / (elapsed * 1e6 * after["cpus"]))
        used = [
            r["memory_total_bytes"] - r["memory_available_bytes"]
            for r in rows
            if r["memory_total_bytes"] is not None and r["memory_available_bytes"] is not None
        ]
        last_disk = disk_state(rows[-1])
        result[machine] = {
            "samples": len(rows),
            "first_observed_at": rows[0]["observed_at"],
            "last_observed_at": rows[-1]["observed_at"],
            "largest_gap_seconds": gap,
            "boots": len({r["boot"] for r in rows if r["boot"] is not None}),
            "cpus": rows[-1]["cpus"],
            "memory_total_bytes": rows[-1]["memory_total_bytes"],
            "memory_available_low_bytes": min(
                present(rows, "memory_available_bytes"), default=None
            ),
            "memory_used_p95_bytes": percentile(used),
            "memory_stall_seconds": (
                totals["memory_stall_usec"] / 1e6
                if totals["memory_stall_usec"] is not None
                else None
            ),
            "memory_full_stall_seconds": (
                totals["memory_full_stall_usec"] / 1e6
                if totals["memory_full_stall_usec"] is not None
                else None
            ),
            "cpu_stall_seconds": (
                totals["cpu_stall_usec"] / 1e6
                if totals["cpu_stall_usec"] is not None
                else None
            ),
            "cpu_utilization_mean": statistics.fmean(utilization) if utilization else None,
            "cpu_utilization_p95": percentile(utilization),
            "oom_kills": totals["oom_kills"],
            "swapouts": totals["swapouts"],
            "compressed_max_bytes": max(present(rows, "compressed_bytes"), default=None),
            "pressure_level_max": max(present(rows, "pressure_level"), default=None),
            "disk_used_max_bytes": max(present(rows, "disk_used_bytes"), default=None),
            "disk_total_bytes": rows[-1]["disk_total_bytes"],
            "disk_used_last_bytes": last_disk["used_bytes"],
            "disk_free_last_bytes": last_disk["free_bytes"],
            "low_disk_last": last_disk["low_disk"],
            "host_footprint_max_bytes": max(
                present(rows, "host_footprint_bytes"), default=None
            ),
        }
    return result


def resources(db, now, start, end, employee_id, cutoffs):
    """Machine-wide samples over the window and what each role's runs used."""
    activations = {
        row["activation_id"]: row
        for row in analysis_common.activations(db, start, end, employee_id, cutoffs)
    }
    runs, by_role = [], defaultdict(list)
    if cutoffs["sandbox_runs"]:
        for batch in batches(activations):
            placeholders = ",".join("?" for _ in batch)
            for row in db.execute(
                "SELECT activation_id,role_id,memory_peak_bytes,cpu_usec,oom_kills "
                f"FROM sandbox_runs WHERE rowid<=? AND activation_id IN ({placeholders})",
                (cutoffs["sandbox_runs"], *batch),
            ):
                activation = activations[row["activation_id"]]
                finished = activation["finished_at"]
                elapsed = duration(
                    activation["started_at"], now if finished is None else finished
                )
                seconds = None if row["cpu_usec"] is None else row["cpu_usec"] / 1e6
                run = {
                    "id": "run:" + row["activation_id"],
                    "type": "run",
                    "activation_id": row["activation_id"],
                    "employee_id": activation["employee_id"],
                    "role_id": row["role_id"],
                    "started_at": activation["started_at"],
                    "finished_at": finished,
                    "duration_seconds": elapsed,
                    "memory_peak_bytes": row["memory_peak_bytes"],
                    "cpu_seconds": seconds,
                    "mean_vcpus": (
                        seconds / elapsed if seconds is not None and elapsed else None
                    ),
                    "oom_kills": row["oom_kills"],
                }
                runs.append(run)
                by_role[activation["employee_id"]].append(run)
    rows = list(runs)
    for employee, group in by_role.items():
        peaks = [r["memory_peak_bytes"] for r in group if r["memory_peak_bytes"] is not None]
        seconds = [r["cpu_seconds"] for r in group if r["cpu_seconds"] is not None]
        kills = [r["oom_kills"] for r in group if r["oom_kills"] is not None]
        rows.append(
            {
                "id": "role:" + employee,
                "type": "role",
                "label": employee,
                "employee_id": employee,
                "runs": len(group),
                "measured": len(peaks),
                "memory_peak_max_bytes": max(peaks, default=None),
                "memory_peak_p95_bytes": percentile(peaks),
                "cpu_seconds": sum(seconds) if seconds else None,
                "oom_kills": sum(kills) if kills else None,
            }
        )
    endpoints = []
    for run in runs:
        if run["memory_peak_bytes"] is None or run["started_at"] is None:
            continue
        left = max(run["started_at"], start)
        right = min(now if run["finished_at"] is None else run["finished_at"], end)
        if right > left:
            endpoints += [(left, run["memory_peak_bytes"]), (right, -run["memory_peak_bytes"])]
    concurrent = bound = 0
    for _, value in sorted(endpoints):
        concurrent += value
        bound = max(bound, concurrent)
    config = Store.config(db)
    if employee_id is None:
        for row in db.execute(
            "SELECT q.run_id,q.started_at,q.finished_at,r.role_id,r.usage_json "
            "FROM summary_runs q JOIN sandbox_run_settlements r USING(run_id) "
            "WHERE q.kind!='llm' AND q.started_at>=? AND q.started_at<? "
            "AND q.rowid<=? AND r.rowid<=?",
            (start, end, cutoffs["summary_runs"], cutoffs["sandbox_run_settlements"]),
        ):
            usage = json.loads(row["usage_json"]) or {}
            rows.append({
                "id": "summary:" + row["run_id"], "type": "summary_run",
                "run_id": row["run_id"], "role_id": row["role_id"],
                "started_at": row["started_at"], "finished_at": row["finished_at"],
                "usage": usage,
            })
    return {
        "rows": rows,
        "machines": machines(db, start, end, cutoffs),
        "disk": disk_states(db, now),
        "run_memory_peak_concurrent_bound_bytes": bound,
        "max_active": config["max_active"],
        "semantics": "Machine-wide samples are cumulative counters, sampled once a "
        "minute while a VM runs; short dips between samples are not seen. Run peaks "
        "and CPU usage include guest LLM CLI processes; CLI resources are not added "
        "separately. Peaks include page cache, so they bound demand from above, and their "
        "concurrent bound assumes every peak at once. Host footprints never shrink: a VM keeps "
        "the memory it has touched. `disk` is each machine's current state, from its "
        "own latest sample regardless of this window; `machines` also reports the "
        "window's last sample, named accordingly.",
    }


def network(db, now, network_status=None):
    """The firm's allowlist and outbound traffic by role, read live from the sandbox.

    Grants and requests are the runtime's record; the allowlist's other sources and the
    traffic exist only in the sandbox, so without it they are reported unavailable.
    """
    status, error = None, None
    if network_status is not None:
        try:
            status = network_status()
        except (SandboxError, FirmError) as exc:
            # A stopped sandbox, or none to ask, is a coverage fact; a bug is not.
            error = str(exc) or type(exc).__name__
    else:
        error = "no sandbox for this firm directory"
    granted = granted_hosts(db)
    egress = (status or {}).get("egress") or {"live": False, "entries": [], "overflow": 0}
    roles = {
        sandbox_role_id(row["employee_id"]): row["employee_id"]
        for row in db.execute("SELECT employee_id FROM roles")
    }
    by_role = {}
    for entry in egress.get("entries", []):
        employee_id = roles.get(entry.get("role"))
        key = employee_id or entry.get("role")
        row = by_role.setdefault(
            key,
            {
                "id": f"egress:{key}",
                "type": "role_egress",
                "employee_id": employee_id,
                "sandbox_role": entry.get("role"),
                "requests": 0,
                "denied": 0,
                "bytes_up": 0,
                "bytes_down": 0,
                "hosts": [],
            },
        )
        for field in ("requests", "denied", "bytes_up", "bytes_down"):
            row[field] += entry.get(field) or 0
        row["hosts"].append(
            {
                field: entry.get(field)
                for field in (
                    "host", "requests", "denied", "bytes_up", "bytes_down", "last_seen"
                )
            }
        )
    limits = []
    if status is None:
        limits.append(
            f"The sandbox could not be read ({error}); the allowlist shows the owner's "
            "grants only and traffic is unavailable."
        )
    elif not egress.get("live"):
        limits.append("The proxy is not running; traffic is the last recorded tally.")
    if egress.get("overflow"):
        limits.append(
            f"{egress['overflow']} role and host pairs exceeded the proxy's tally and are "
            "not shown."
        )
    return {
        "rows": list(by_role.values()),
        "live": status is not None,
        "enabled": status.get("enabled") if status else None,
        "mode": status.get("mode") if status else None,
        "allowed_hosts": status.get("allowed_hosts")
        if status
        else [{"host": row["host"], "source": "granted"} for row in granted],
        "granted_hosts": granted,
        "pending_requests": pending_requests(db, now),
        "egress": {"live": bool(egress.get("live")), "overflow": egress.get("overflow", 0)},
        "coverage_limits": limits,
        "semantics": "Hosts the firm may reach and where each role's outbound requests went, "
        "with denials; a denial is a request the proxy refused.",
    }
