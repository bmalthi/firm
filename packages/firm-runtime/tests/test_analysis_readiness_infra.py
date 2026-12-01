"""Analysis readiness and the machine sections: disk state, resources, Mac
leases and overview (``analysis_readiness``, ``analysis_infra``).
"""

import json
import sys
import time

import pytest
from runtime_test_support import analysis_read as read
from runtime_test_support import analysis_system
from runtime_test_support import start_and_admit as start
from runtime_test_support import store_dump as dump

from firm_runtime import (
    analysis_history,
    analysis_infra,
    analysis_observer,
    analysis_readiness,
    cli,
)
from firm_runtime.disk_policy import RESOURCE_INTERVAL, disk_state
from firm_runtime.store import OWNER


@pytest.fixture
def system(tmp_path):
    return analysis_system(tmp_path)


def test_reminders_and_expired_incidents_are_observed_without_release(system):
    runtime, now, reader = system
    first = start(runtime)
    runtime.tools(first.token).set_reminder(1100, "Later", "reminder")
    runtime.finish(first.activation_id)
    assert read(reader, "readiness")["rows"][0]["primary_reason"] == "scheduled_wake"
    now[0] = 1200
    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO execution_incidents "
            "VALUES('expired','account','a','quota',1100,1000,NULL,NULL,NULL)"
        )
    before = dump(runtime)
    row = read(reader, "readiness")["rows"][0]
    assert row["primary_reason"] == "reminder_due"
    assert "account_quota_hold" not in row["reasons"]
    events = read(reader, "timeline")["rows"]
    expired = next(r for r in events if r["id"] == "incident:expired:cleared")
    assert expired["observed_at"] == 1100
    assert expired["evidence"]["resolved_by"] == "expired"
    assert dump(runtime) == before


def test_compact_readiness_retains_labels_and_blocker_references(system):
    runtime, now, reader = system
    first = start(runtime)
    with runtime.store.transaction() as db:
        request = runtime.requests.ask_owner(
            db, {"employee_id": "founder", "activation_id": first.activation_id},
            "thing", "widget", "Build", "needs_owner",
        )
    runtime.finish(first.activation_id)
    with runtime.store.transaction() as db:
        db.execute(
            "UPDATE roles SET hold_reason='refusal',retry_at=1100,public_profile=?",
            ("# Profile\n**Public name:** Evidence reviewer",),
        )
    before = dump(runtime)
    full = read(reader, "readiness")["rows"][0]
    with runtime.store.read() as db:
        compact = analysis_readiness.console_readiness(db, now[0])
    assert compact["sampled_at"] == now[0]
    (row,) = compact["rows"]
    assert row.pop("blockers") == [
        {"hold_reason": "refusal"}, {"retry_at": 1100}, {"request_ids": [request["request_id"]]},
    ]
    assert row == {key: full[key] for key in row}
    assert row["identity"] == "Evidence reviewer"
    assert row["next_check_at"] == 1100
    assert dump(runtime) == before


GIB = 1 << 30


def add_samples(runtime, machine, samples):
    with runtime.store.transaction() as db:
        for observed_at, sample in samples:
            analysis_observer.record_resources(db, observed_at, machine, sample)


def add_run(runtime, activation_id, **usage):
    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO sandbox_runs(activation_id,role_id,run_id,execution_profile,deadline,"
            "idle_timeout,memory_peak_bytes,cpu_usec,oom_kills) VALUES(?,?,?,'codex',0,1800,?,?,?)",
            (
                activation_id,
                "r-" + activation_id,
                "run-" + activation_id,
                usage.get("memory_peak_bytes"),
                usage.get("cpu_usec"),
                usage.get("oom_kills"),
            ),
        )


def linux_samples():
    """Three minutes of cumulative counters, the last one after a reboot."""
    return [
        (1000, {"boot": "b1", "cpus": 8, "memory_total_bytes": 24 * GIB,
                "memory_available_bytes": 8 * GIB, "memory_stall_usec": 0, "cpu_usec": 0,
                "oom_kills": 0, "disk_used_bytes": 30 * GIB, "disk_total_bytes": 60 * GIB}),
        (1060, {"boot": "b1", "cpus": 8, "memory_total_bytes": 24 * GIB,
                "memory_available_bytes": 2 * GIB, "memory_stall_usec": 2_000_000,
                "cpu_usec": 240_000_000, "oom_kills": 1, "disk_used_bytes": 42 * GIB,
                "disk_total_bytes": 60 * GIB}),
        (1120, {"boot": "b2", "cpus": 8, "memory_total_bytes": 24 * GIB,
                "memory_available_bytes": 20 * GIB, "memory_stall_usec": 0, "cpu_usec": 0,
                "oom_kills": 0, "disk_used_bytes": 41 * GIB, "disk_total_bytes": 60 * GIB}),
    ]


@pytest.mark.parametrize(
    "used,total,expected",
    [
        (50 * GIB, 60 * GIB, False),  # below the threshold
        (51 * GIB, 60 * GIB, True),  # exactly 85%: the threshold itself counts as low
        (55 * GIB, 60 * GIB, True),  # above
    ],
)
def test_disk_state_low_disk_threshold(used, total, expected):
    state = disk_state(
        {"disk_used_bytes": used, "disk_total_bytes": total, "observed_at": 1000}, 1000
    )
    assert state["low_disk"] is expected
    assert state["free_bytes"] == total - used
    assert state["stale"] is False and state["unknown"] is False


@pytest.mark.parametrize(
    "free,expected",
    [(230 * 1000**3, False), (100 * 1000**3, False), (100 * 1000**3 - 1, True)],
)
def test_host_disk_is_low_only_below_a_fixed_free_space(free, expected):
    total = 2000 * 1000**3  # 89% used at 230 GB free: the fraction alone would say low
    state = disk_state({"machine": "host", "disk_used_bytes": total - free,
                        "disk_total_bytes": total, "observed_at": 1000}, 1000)
    assert state["low_disk"] is expected


def test_disk_state_stale_reading_never_asserts_low_disk():
    sample = {"disk_used_bytes": 59 * GIB, "disk_total_bytes": 60 * GIB, "observed_at": 1000}
    fresh = disk_state(sample, 1000 + 3 * RESOURCE_INTERVAL)
    stale = disk_state(sample, 1000 + 3 * RESOURCE_INTERVAL + 1)
    assert fresh["stale"] is False and fresh["low_disk"] is True
    assert stale["stale"] is True and stale["low_disk"] is False
    assert stale["free_bytes"] == GIB  # staleness hides low_disk, not the figures themselves


@pytest.mark.parametrize(
    "sample",
    [
        {"disk_used_bytes": None, "disk_total_bytes": 60 * GIB, "observed_at": 1000},
        {"disk_used_bytes": 50 * GIB, "disk_total_bytes": None, "observed_at": 1000},
        {"disk_used_bytes": 50 * GIB, "disk_total_bytes": 0, "observed_at": 1000},
    ],
)
def test_disk_state_missing_or_zero_fields_are_unknown_not_low(sample):
    state = disk_state(sample, 1000)
    assert state["unknown"] is True
    assert state["low_disk"] is False
    assert state["free_bytes"] is None


def test_disk_states_reports_each_machines_own_latest_sample_regardless_of_window(system):
    runtime, now, reader = system
    add_samples(runtime, "linux", linux_samples())
    add_samples(
        runtime, "host", [(500, {"disk_used_bytes": 10 * GIB, "disk_total_bytes": 100 * GIB})]
    )
    now[0] = 1200
    with reader.snapshot() as (db, sampled_at):
        states = analysis_infra.disk_states(db, sampled_at)
    assert set(states) == {"linux", "host"}  # host included; the Mac was never sampled
    # The latest sample by sequence (1120), not the window's largest or its first.
    assert (states["linux"]["used_bytes"], states["linux"]["total_bytes"]) == (41 * GIB, 60 * GIB)
    assert states["host"]["used_bytes"] == 10 * GIB and states["host"]["low_disk"] is False


@pytest.mark.parametrize("retired_at", [100, 1000], ids=["stale", "fresh"])
def test_current_disk_excludes_retired_machines_but_preserves_history(system, retired_at):
    runtime, now, reader = system
    current = {"host", "linux", "mac"}
    retired = {"mac-1", "mac-2", "other-machine"}
    for machine in current | retired:
        add_samples(runtime, machine, [
            (retired_at if machine in retired else 1000,
             {"disk_used_bytes": 59 * GIB, "disk_total_bytes": 60 * GIB}),
        ])
    now[0] = 1010
    before = dump(runtime)

    report = read(reader)

    assert set(report["resources"]["disk"]) == current
    assert set(report["overview"]["low_disk"]) == {"linux", "mac"}
    assert not any("Disk readings for" in limit for limit in report["coverage"]["limits"])
    history = report["resources"]["machines"]
    assert set(history) == current | retired
    for machine in retired:
        assert history[machine]["disk_used_last_bytes"] == 59 * GIB
        assert history[machine]["low_disk_last"] is True
    assert dump(runtime) == before


def test_resources_summarize_each_machine_without_counting_across_a_reboot(system):
    runtime, now, reader = system
    add_samples(runtime, "linux", linux_samples())
    now[0] = 1200
    machine = read(reader, "resources")["machines"]["linux"]
    assert machine["samples"] == 3 and machine["boots"] == 2
    assert machine["largest_gap_seconds"] == 60
    # The counters reset at the reboot, so only the first pair is measured time.
    assert machine["memory_stall_seconds"] == 2.0
    assert machine["cpu_utilization_mean"] == machine["cpu_utilization_p95"] == 0.5
    assert machine["oom_kills"] == 1
    assert machine["memory_available_low_bytes"] == 2 * GIB
    assert machine["memory_used_p95_bytes"] == 22 * GIB
    assert (machine["disk_used_max_bytes"], machine["disk_total_bytes"]) == (42 * GIB, 60 * GIB)
    assert machine["cpu_stall_seconds"] is None
    assert machine["host_footprint_max_bytes"] is None
    # The window's last sample (41 GiB, at 1120), not the window's peak (42 GiB): named
    # separately so a historical window is never mistaken for the machine's current state.
    assert machine["disk_used_last_bytes"] == 41 * GIB
    assert machine["disk_free_last_bytes"] == 19 * GIB
    assert machine["low_disk_last"] is False
    narrow = reader.read("resources", from_at=1000, until=1100)["machines"]["linux"]
    assert narrow["samples"] == 2 and narrow["boots"] == 1
    # Narrowed to end before the last sample: the window's own last differs from the full one.
    assert narrow["disk_used_last_bytes"] == 42 * GIB


def test_missing_and_reset_only_resource_counters_remain_unknown(system):
    runtime, now, reader = system
    add_samples(
        runtime,
        "linux",
        [
            (1000, {"boot": "b1", "cpus": 4, "oom_kills": 5}),
            (1060, {"boot": "b1", "cpus": 4, "oom_kills": 2}),
            (1120, {"boot": "b2", "cpus": 4, "oom_kills": 0}),
        ],
    )
    now[0] = 1200

    machine = read(reader, "resources")["machines"]["linux"]

    assert machine["oom_kills"] is None
    assert machine["memory_stall_seconds"] is None
    assert machine["cpu_stall_seconds"] is None
    assert machine["swapouts"] is None


def test_a_window_that_ended_low_still_reads_low_long_afterwards(system):
    runtime, now, reader = system
    add_samples(
        runtime, "mac", [(1000, {"disk_used_bytes": 95 * GIB, "disk_total_bytes": 97 * GIB})]
    )
    now[0] = 1000 + 7 * 24 * 3600  # the firm stopped a week ago
    report = read(reader, "resources")
    # The window answers for the moment of its last sample; only the current state goes stale.
    assert report["machines"]["mac"]["low_disk_last"] is True
    assert report["disk"]["mac"]["stale"] is True
    assert report["disk"]["mac"]["low_disk"] is False


def test_resources_report_each_run_its_role_and_a_concurrent_peak_bound(system):
    runtime, now, reader = system
    founder = start(runtime)
    runtime.lifecycle.hire("founder", "analyst", "Work", "main", request_id="hire")
    analyst = runtime.admit()
    runtime.mark_started(analyst.activation_id)
    now[0] = 1100
    runtime.finish(founder.activation_id)
    add_run(runtime, founder.activation_id, memory_peak_bytes=700 * 1048576, cpu_usec=50_000_000)
    add_run(runtime, analyst.activation_id, memory_peak_bytes=300 * 1048576, oom_kills=2)
    now[0] = 1200
    data = read(reader, "resources")
    second = analyst.employee_id
    runs = {row["employee_id"]: row for row in data["rows"] if row["type"] == "run"}
    assert runs["founder"]["duration_seconds"] == 100
    assert runs["founder"]["cpu_seconds"] == 50.0
    assert runs["founder"]["mean_vcpus"] == 0.5
    # The second role is still running: measured through sampled_at, not a finish time.
    assert runs[second]["finished_at"] is None
    assert runs[second]["duration_seconds"] == 200
    roles = {row["label"]: row for row in data["rows"] if row["type"] == "role"}
    assert roles["founder"]["memory_peak_max_bytes"] == 700 * 1048576
    assert (roles[second]["runs"], roles[second]["oom_kills"]) == (1, 2)
    assert data["run_memory_peak_concurrent_bound_bytes"] == 1000 * 1048576
    assert data["max_active"] == 4
    only = read(reader, "resources", employee_id=second)
    assert {row["employee_id"] for row in only["rows"]} == {second}
    page = read(reader, "resources", row_type="run", limit=1)
    assert page["total_rows"] == 2 and page["has_more"]
    rest = read(reader, "resources", row_type="run", limit=1, cursor=page["next_cursor"])
    assert rest["rows"][0]["id"] != page["rows"][0]["id"] and rest["next_cursor"] is None


def test_resources_include_isolated_settlements_without_inventing_an_employee(system):
    runtime, now, reader = system
    usage = {"cpu_usec": 50}
    with runtime.store.transaction() as db:
        db.execute("INSERT INTO summary_runs(run_id,started_at,finished_at,state,input_bytes) "
                   "VALUES('summary-one',990,999,'summarized',10)")
        db.execute("INSERT INTO sandbox_run_settlements "
                   "(run_id,role_id,vm_generation,recorded_at,usage_json) VALUES(?,?,?,?,?)",
                   ("summary-one", "s-summary-one", "generation", now[0], json.dumps(usage)))
    data = read(reader, "resources", row_type="summary_run")
    assert data["rows"][0]["usage"] == usage
    assert "reclaim" not in data["rows"][0]
    assert data["role_labels"] == {}
    assert not read(reader, "resources", row_type="summary_run", employee_id="founder")["rows"]


def add_mac_lease(runtime, activation_id, lease_id, station, acquired_at, released_at=None):
    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO mac_leases(lease_id,station,activation_id,employee_id,acquired_at,"
            "released_at,outcome) VALUES(?,?,?,'founder',?,?,?)",
            (lease_id, station, activation_id, acquired_at, released_at,
             "released" if released_at is not None else None),
        )


def add_mac_lease_disk(
    runtime, lease_id, station, phase, at, free_bytes, total_bytes, reclaimed_bytes=None
):
    with runtime.store.transaction() as db:
        analysis_history.record(
            db, at, "mac.disk", "founder", lease_id=lease_id, station=station, phase=phase,
            free_bytes=free_bytes, total_bytes=total_bytes, reclaimed_bytes=reclaimed_bytes,
        )


def add_mac_disk_refusal(runtime, station, at, free_bytes, total_bytes, reclaimed_bytes,
                         employee_id="founder", activation_id=None):
    with runtime.store.transaction() as db:
        analysis_history.record(
            db, at, "mac.disk", employee_id, activation_id, station=station, phase="refused",
            free_bytes=free_bytes, total_bytes=total_bytes, reclaimed_bytes=reclaimed_bytes,
        )


def test_mac_section_carries_each_leases_disk_reading_and_unknown_without_rows(system):
    runtime, now, reader = system
    founder = start(runtime)
    measured, bare = "a" * 32, "b" * 32
    add_mac_lease(runtime, founder.activation_id, measured, 1, 1000, 1100)
    add_mac_lease_disk(runtime, measured, 1, "acquire", 1000, 60 * GIB, 100 * GIB, 2 * GIB)
    # A release that reclaimed less than hoped is still clean; this is where that shows.
    reclaim = {
        "completed": False, "timed_out": True, "refused": None,
        "categories": [{"category": "xcode", "count": 9, "bytes": 5 * GIB, "skipped": 2,
                        "skipped_bytes": 9, "skipped_reasons": ["errno:1"]}],
    }
    # A step that failed without timing out says why; one that completed or timed out
    # has nothing to say.
    simulators = [{"step": "shutdown", "completed": True, "timed_out": False},
                  {"step": "default", "completed": False, "timed_out": True},
                  {"step": "testing", "completed": False, "timed_out": False,
                   "returncode": 148, "said": "Unable to delete devices: Invalid device state"}]
    with runtime.store.transaction() as db:
        analysis_history.record(
            db, 1100, "mac.disk", "founder", lease_id=measured, station=1, phase="release",
            free_bytes=30 * GIB, total_bytes=100 * GIB, reclaimed_bytes=5 * GIB,
            reclaim=reclaim, simulators=simulators,
        )
    add_mac_lease(runtime, founder.activation_id, bare, 1, 1000, 1100)
    now[0] = 1200
    data = read(reader, "mac")
    rows = {row["lease_id"]: row for row in data["rows"] if row["type"] == "lease"}
    unknown = {"free_bytes": None, "total_bytes": None, "reclaimed_bytes": None,
               "reclaim": None, "simulators": None}
    assert rows[measured]["disk"] == {
        "acquired": {**unknown, "free_bytes": 60 * GIB, "total_bytes": 100 * GIB,
                     "reclaimed_bytes": 2 * GIB},
        # The journal's allow-list carried every field of the evidence through.
        "released": {"free_bytes": 30 * GIB, "total_bytes": 100 * GIB,
                     "reclaimed_bytes": 5 * GIB, "reclaim": reclaim, "simulators": simulators},
    }
    # A lease recorded before this figure existed has no `mac.disk` events at all.
    assert rows[bare]["disk"] == {"acquired": unknown, "released": unknown}
    assert "machine-wide free space" in data["semantics"]
    assert "reclaimed_bytes" in data["semantics"] and "`reclaim`" in data["semantics"]
    assert "`returncode`" in data["semantics"] and "`said`" in data["semantics"]


def test_mac_section_reports_a_disk_full_refusal_without_a_lease(system):
    runtime, now, reader = system
    start(runtime)
    add_mac_disk_refusal(runtime, 1, 1000, 1 * GIB, 100 * GIB, 0)
    now[0] = 1200
    data = read(reader, "mac")
    refused = [row for row in data["rows"] if row["type"] == "disk_full"]
    assert len(refused) == 1
    row = refused[0]
    assert row["employee_id"] == "founder" and row["station"] == 1 and row["lease_id"] is None
    assert row["free_bytes"] == 1 * GIB and row["total_bytes"] == 100 * GIB
    assert row["reclaimed_bytes"] == 0
    assert data["by_role"]["founder"]["disk_full"] == 1
    only = read(reader, "mac", row_type="disk_full")
    assert [row["type"] for row in only["rows"]] == ["disk_full"]
    assert only["rows"][0]["id"] == row["id"]


def test_cli_analyze_reads_the_resources_section(system, monkeypatch, capsys):
    runtime, now, reader = system
    add_samples(runtime, "linux", linux_samples())
    now[0] = 1200
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "firm", "analyze", str(runtime.store.path.parent.parent),
            "--section", "resources",
            "--from", "1970-01-01T00:00:00+00:00", "--until", "1970-01-02T00:00:00+00:00",
        ],
    )
    cli.main()
    result = json.loads(capsys.readouterr().out)
    assert result["machines"]["linux"]["samples"] == 3
    assert "page cache" in result["semantics"]


def test_readiness_fallback_summary_occupancy_and_low_quota(system):
    runtime, now, reader = system
    runtime.start()
    with runtime.store.transaction() as db:
        config = json.loads(db.execute("SELECT config_json FROM firm").fetchone()[0])
        config["accounts"]["b"] = {"provider": "claude", "max_active": 1, "auth_dir": "/secret/b"}
        config["profiles"]["fallback"] = {
            "provider": "claude",
            "model": "test",
            "effort": "low",
            "accounts": ["b"],
        }
        config["profiles"]["main"]["alternates"] = ["fallback"]
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
        db.execute("INSERT INTO account_observations VALUES('a',0.01,1000,100,'test')")
    report = read(reader, "readiness")["rows"][0]
    assert report["activity"] == "ready"
    assert report["account_options"][0]["blockers"] == []  # low quota only ranks it last
    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO summary_runs(run_id,started_at,state,input_bytes,account_id) "
            "VALUES('occupied',1000,'running',0,'b')"
        )
    report = read(reader, "readiness")["rows"][0]
    assert report["activity"] == "ready"  # an isolated run holds no slot on b
    assert "account_capacity" not in report["reasons"]

    invocation = runtime.admit()  # the founder falls back onto b and does occupy it
    assert invocation is not None
    runtime.mark_started(invocation.activation_id)
    with runtime.store.read() as db:
        assert runtime.accounts.binding(db, invocation.session_id)["account_id"] == "b"
    child = runtime.tools(invocation.token).hire("child", "Own work", "hire-child")["employee_id"]
    report = next(r for r in read(reader, "readiness")["rows"] if r["employee_id"] == child)
    assert report["activity"] == "ready"  # b is full, so the low "a" takes the work
    options = {o["account_id"]: o["blockers"] for o in report["account_options"]}
    assert options == {"a": [], "b": ["account_capacity"]}
    runtime.finish(invocation.activation_id)  # b's slot comes back
    with runtime.store.transaction() as db:
        db.execute("UPDATE summary_runs SET state='summarized'")
    runtime.accounts.pause(OWNER, "profile", "main", "config")
    report = next(r for r in read(reader, "readiness")["rows"] if r["employee_id"] == child)
    assert report["activity"] == "ready"
    assert report["account_options"][0]["blockers"] == ["profile_config_hold"]
    assert runtime.admit() is not None


@pytest.mark.parametrize(
    "scope,dependency,reason",
    [("profile", "main", "profile_quota_hold"), ("account", "a", "account_quota_hold")],
)
def test_quota_incident_reason_names_the_scope_that_is_paused(system, scope, dependency, reason):
    runtime, now, reader = system
    runtime.start()
    runtime.accounts.pause(OWNER, scope, dependency, "quota", until=now[0] + 600)
    row = read(reader, "readiness")["rows"][0]
    assert reason in row["reasons"]
    assert all(
        other not in row["reasons"]
        for other in {"profile_quota_hold", "account_quota_hold"} - {reason}
    )
    assert row["account_options"][0]["blockers"] == [reason]
    assert row["actionable_by"] == "runtime_or_time"


@pytest.mark.parametrize("scope,dependency", [("profile", "main"), ("account", "a")])
def test_an_untimed_quota_hold_waits_on_the_owner_or_manager(system, scope, dependency):
    runtime, _, reader = system
    runtime.start()
    runtime.accounts.pause(OWNER, scope, dependency, "quota")
    row = read(reader, "readiness")["rows"][0]
    assert f"{scope}_quota_hold" in row["reasons"]
    assert row["actionable_by"] == "owner_or_manager"


def test_an_untimed_hold_beside_a_timed_one_is_still_a_wait(system):
    runtime, now, reader = system
    runtime.start()
    with runtime.store.transaction() as db:
        config = json.loads(db.execute("SELECT config_json FROM firm").fetchone()[0])
        config["accounts"]["b"] = {"provider": "claude", "max_active": 1, "auth_dir": "/secret/b"}
        config["profiles"]["main"]["accounts"] = ["a", "b"]
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
    runtime.accounts.pause(OWNER, "account", "a", "quota")
    runtime.accounts.pause(OWNER, "account", "b", "quota", until=now[0] + 600)
    row = read(reader, "readiness")["rows"][0]
    options = {o["account_id"]: o["blockers"] for o in row["account_options"]}
    assert options == {"a": ["account_quota_hold"], "b": ["account_quota_hold"]}
    assert row["actionable_by"] == "runtime_or_time"


def test_overview_names_low_machines_without_blocking_any_role(system):
    runtime, now, reader = system
    before = read(reader, "readiness")["rows"][0]
    with runtime.store.transaction() as db:
        analysis_observer.record_resources(
            db, 1000, "mac", {"disk_used_bytes": 52 * GIB, "disk_total_bytes": 60 * GIB}
        )
        # The host is the owner's own Mac, not a firm resource: excluded here even though
        # its own reading is past the threshold.
        analysis_observer.record_resources(
            db, 1000, "host", {"disk_used_bytes": 59 * GIB, "disk_total_bytes": 60 * GIB}
        )
    now[0] = 1010
    overview = read(reader, "overview")
    assert set(overview["low_disk"]) == {"mac"}
    assert overview["low_disk"]["mac"]["free_bytes"] == 8 * GIB
    # A low disk is a fact about the firm. It must not become a reason on a role, where
    # anything but an idle reason classifies the role as blocked.
    after = overview["rows"][0]
    assert (after["activity"], after["reasons"]) == (before["activity"], before["reasons"])


def test_coverage_notes_a_stale_or_unknown_disk_reading(system):
    runtime, now, reader = system
    with runtime.store.transaction() as db:
        analysis_observer.record_resources(
            db, 100, "mac", {"disk_used_bytes": 10 * GIB, "disk_total_bytes": 60 * GIB}
        )
    now[0] = 100 + 3 * RESOURCE_INTERVAL + 1  # older than three sampling intervals
    limits = read(reader)["coverage"]["limits"]
    assert any("mac" in limit and "stale or unknown" in limit for limit in limits)


@pytest.mark.slow
def test_representative_resource_sample_volume(system):
    runtime, now, reader = system
    minutes = 30 * 24 * 60
    with runtime.store.transaction() as db:
        db.executemany(
            "INSERT INTO resource_samples(observed_at,machine,boot,cpus,memory_total_bytes,"
            "memory_available_bytes,memory_stall_usec,cpu_usec,oom_kills,disk_used_bytes) "
            "VALUES(?,?,'b1',8,?,?,?,?,0,?)",
            [
                (1000 + minute * 60, machine, 24 * GIB, 8 * GIB, minute, minute * 1000, 30 * GIB)
                for minute in range(minutes)
                for machine in ("host", "linux", "mac")
            ],
        )
    now[0] = 1000 + minutes * 60
    started = time.perf_counter()
    data = reader.read("resources", from_at=0, until=now[0], limit=100)
    elapsed = time.perf_counter() - started
    assert [m["samples"] for m in data["machines"].values()] == [minutes] * 3
    assert elapsed < 10


def test_readiness_guidance_fields_and_scope_source(system):
    runtime, _, reader = system
    founder = read(reader, "readiness")["rows"][0]
    assert founder["guidance"] == {"state": None, "scope": "firm-leader", "functions": [],
                                   "source": "org_chart", "reason": None}
    runtime.owner.set_guidance(OWNER, "founder", "specialist-adviser", ["legal"], "set")
    assert read(reader, "readiness")["rows"][0]["guidance"]["source"] == "owner"
    with runtime.store.transaction() as db:
        config = runtime.store.config(db)
        config["staffing"] = {"classes": {}}
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
        db.execute("UPDATE roles SET manager_id='other'")
        db.execute("UPDATE role_guidance SET state='chosen'")
    assert read(reader, "readiness")["rows"][0]["guidance"]["source"] == "chooser"


@pytest.mark.parametrize(
    "born,staffing,selector,expected",
    [
        (False, True, True, True),
        (True, True, True, False),
        (False, False, True, False),
        (False, True, False, False),
    ],
)
@pytest.mark.parametrize("employee", ["founder", "hire"])
def test_readiness_guidance_pending_matches_birth_wait(
    system, born, staffing, selector, expected, employee
):
    from firm_runtime import guidance

    runtime, now, _ = system
    eid = (
        "founder"
        if employee == "founder"
        else runtime.lifecycle.hire("founder", "worker", "Work", request_id="hire")["employee_id"]
    )
    with runtime.store.transaction() as db:
        config = runtime.store.config(db)
        if staffing:
            config["staffing"] = {"classes": {}}
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
        guidance.register(db, eid)
        db.execute("UPDATE roles SET birth_delivered=? WHERE employee_id=?", (born, eid))
        if employee == "hire":
            # The level decision has succeeded; only guidance still blocks birth.
            db.execute(
                "INSERT INTO hire_levels(employee_id,state,updated_at) VALUES(?,'chosen',?)",
                (eid, now[0]),
            )
    with runtime.store.read() as db:
        row = analysis_readiness.readiness(db, now[0], eid, can_select=selector)[0]
    assert ("guidance_pending" in row["reasons"]) == expected
    assert "level_pending" not in row["reasons"]


def test_readiness_distinguishes_conditional_review_from_offered_pending_mail(system):
    runtime, _, reader = system
    first = start(runtime)
    runtime.finish(first.activation_id)
    result = runtime.owner.send_mail(
        OWNER, ["founder"], "FYI", action_recipients=[], request_id="idle-fyi",
    )
    rows = read(reader, "readiness")["rows"]
    founder = next(row for row in rows if row["employee_id"] == "founder")
    assert "idle_inbox_review_available" in founder["reasons"]
    assert founder["activity"] == "idle"
    review = runtime.admit()
    runtime.mark_started(review.activation_id)
    runtime.finish(review.activation_id)
    founder = next(row for row in read(reader, "readiness")["rows"]
                   if row["employee_id"] == "founder")
    assert "pending_mail_no_wake" in founder["reasons"]
    assert "idle_inbox_review_available" not in founder["reasons"]
    period = next(row for row in read(reader, "timeline")["rows"]
                  if row.get("activation_id") == review.activation_id)
    assert period["wake_reasons"][0]["reason"] == "idle_inbox_review"
    assert runtime.messaging.peek("founder")["threads"][0]["message_id"] == (
        result["message_id"]
    )


@pytest.mark.parametrize(
    ("calls", "caller_finished", "expected"),
    [
        # (reason, deadline, lease_until) per running same-account CLI call.
        ([(None, None, None), (None, None, None)], False, 2),  # the first borrows
        ([(None, None, None), (None, None, None)], True, 2),  # no live caller to borrow
        ([("cli_setup_failed", None, None)], False, 2),  # a failed call borrows nothing
        ([(None, 999, None), (None, None, 999)], False, 1),  # expired calls hold nothing
        ([], False, 1),
    ],
)
def test_readiness_occupancy_matches_the_accounts_slot_count(
    system, calls, caller_finished, expected
):
    """Readiness reports the borrowed-slot count admission uses (accounts.usage)."""
    runtime, now, _ = system
    caller = start(runtime)
    with runtime.store.transaction() as db:
        account = runtime.accounts.binding(db, caller.session_id)["account_id"]
        for index, (reason, deadline, lease_until) in enumerate(calls):
            db.execute(
                "INSERT INTO summary_runs(run_id,started_at,state,reason,input_bytes,account_id,"
                "profile,provider,kind,caller_activation_id,deadline,lease_until) "
                "VALUES(?,999,'running',?,0,?,'main','codex','llm',?,?,?)",
                (f"llm-{index}", reason, account, caller.activation_id, deadline, lease_until),
            )
        if caller_finished:
            # A caller that exited while its runs stayed unresolved (finish() settles them).
            db.execute(
                "UPDATE activations SET state='completed',finished_at=999 WHERE activation_id=?",
                (caller.activation_id,),
            )
    with runtime.store.transaction() as db:
        rows = analysis_readiness.readiness(db, now[0])
    founder = next(r for r in rows if r["employee_id"] == "founder")
    option = next(o for o in founder["account_options"] if o["account_id"] == account)
    assert option["occupied"] == expected


def test_readiness_short_circuits_retired_roles_with_no_false_blockers(system):
    runtime, now, _ = system
    first = start(runtime)
    worker = runtime.lifecycle.hire(
        "founder", "worker", "Temporary work.", temporary_periods=1, request_id="hire-w"
    )["employee_id"]
    worker_act = start(runtime)
    assert worker_act.employee_id == worker
    runtime.lifecycle.fire("founder", worker, reason="Finished", request_id="fire-w")

    with runtime.store.transaction() as db:
        draining = next(
            r for r in analysis_readiness.readiness(db, now[0]) if r["employee_id"] == worker
        )
    assert draining["activity"] == "retired"
    assert draining["reasons"] == ["retired", "running", "exit_pending"]
    assert draining["actionable_by"] is None
    assert draining["next_check_at"] is None
    assert draining["pending_mail"] is None
    assert draining["account_options"] == []

    runtime.finish(worker_act.activation_id, "completed")
    runtime.finish(first.activation_id, "completed")
    runtime.stop()
    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO execution_incidents(incident_id,scope,dependency,kind,created_at) "
            "VALUES('inc-ret','profile','main','auth',900.0)"
        )
        db.execute(
            "INSERT INTO role_dependencies(employee_id,incident_id) VALUES(?,'inc-ret')",
            (worker,),
        )
        db.execute(
            "UPDATE roles SET hold_reason='refusal',retry_at=1100 WHERE employee_id=?", (worker,)
        )
        db.execute("UPDATE appointments SET remaining_periods=0 WHERE employee_id=?", (worker,))
        retired = next(
            r for r in analysis_readiness.readiness(db, now[0]) if r["employee_id"] == worker
        )
    assert retired["activity"] == "retired"
    assert retired["reasons"] == ["retired"]
    assert retired["actionable_by"] is None
    assert retired["next_check_at"] is None
    assert retired["pending_mail"] is None
    assert retired["account_options"] == []

    with runtime.store.read() as db:
        ids = [row["employee_id"] for row in analysis_readiness.readiness(db, now[0])]
    assert ids.index("founder") < ids.index(worker)
