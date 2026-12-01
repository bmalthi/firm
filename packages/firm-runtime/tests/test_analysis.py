"""The analysis facade and its history: schema checks, export, query and
paging rules, routes, recording and the observer (``analysis``,
``analysis_history``, ``analysis_observer``).
"""

import ast
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from runtime_test_support import analysis_read as read
from runtime_test_support import analysis_system
from runtime_test_support import start_and_admit as start
from runtime_test_support import store_dump as dump
from starlette.testclient import TestClient

from firm_runtime import analysis_history, analysis_observer, cli
from firm_runtime.analysis import AnalysisNotFound, AnalysisQueryError, AnalysisReader
from firm_runtime.console import build_console_app
from firm_runtime.errors import FirmError
from firm_runtime.runtime import Runtime
from firm_runtime.store import OPERATIONS, Store
from firm_sandbox import SandboxUnavailable


@pytest.fixture
def system(tmp_path):
    return analysis_system(tmp_path)


def test_read_only_export_missing_storage_and_secret_allowlist(system, monkeypatch, capsys):
    runtime, now, reader = system
    invocation = start(runtime)
    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO execution_incidents "
            "VALUES('expired','account','a','quota',900,800,NULL,NULL,NULL)"
        )
        analysis_history.record(
            db, 1001, "role.held", "founder", hold_reason="refusal", secret="must-not-export"
        )
        db.execute(
            "INSERT INTO analysis_events(observed_at,kind,employee_id,payload_json) "
            "VALUES(1002,'role.held','founder',?)",
            (json.dumps({"hold_reason": "refusal", "stored_secret": "must-not-export"}),),
        )
    before = dump(runtime)

    def forbidden(*args, **kwargs):
        raise AssertionError("read attempted runtime/provider operation")

    monkeypatch.setattr(runtime.accounts, "select", forbidden)
    monkeypatch.setattr(runtime.accounts, "_incident", forbidden)
    monkeypatch.setattr(cli, "Runtime", forbidden)
    data = read(reader)
    assert not data["coverage"]["recording_failure_pending"]
    assert [
        r["evidence"] for r in data["timeline"]["rows"] if r.get("kind") == "role.held"
    ] == [{"hold_reason": "refusal"}, {"hold_reason": "refusal"}]
    output = json.dumps(data)
    for secret in (
        "/secret/auth",
        "must-not-export",
        invocation.token,
        "account_json",
        "context_json",
    ):
        assert secret not in output
    assert dump(runtime) == before
    monkeypatch.setattr(
        sys, "argv", ["firm", "analyze", str(runtime.store.path.parent.parent), "--json"]
    )
    cli.main()
    assert json.loads(capsys.readouterr().out)["firm_id"] == "analysis-test"
    assert dump(runtime) == before
    missing = runtime.store.path.parent / "missing.sqlite3"
    with pytest.raises(FirmError, match="Cannot read"):
        AnalysisReader(missing).read()
    assert not missing.exists()


@pytest.mark.parametrize("table", ["analysis_events", "summary_runs", "resource_samples"])
def test_analysis_rejects_missing_required_tables_without_repair(system, table):
    runtime, _, reader = system
    with runtime.store.transaction() as db:
        db.execute(f"DROP TABLE {table}")
    before = dump(runtime)
    with pytest.raises(FirmError, match=f"no such table: {table}"):
        read(reader)
    assert dump(runtime) == before


def test_resource_machine_names_are_not_constrained_by_the_database(system):
    runtime, _, _ = system
    with runtime.store.transaction() as db:
        sql = db.execute(
            "SELECT sql FROM sqlite_schema WHERE type='table' AND name='resource_samples'"
        ).fetchone()[0]
        assert "CHECK" not in sql
        analysis_observer.record_resources(db, 1000, "future-mac", {"boot": "one"})


def test_empty_analysis_history_reports_unknown_coverage(system):
    runtime, _, reader = system
    with runtime.store.transaction() as db:
        db.execute("DELETE FROM analysis_events")
    coverage = read(reader)["coverage"]
    assert coverage["journal_recording_from"] is None
    assert coverage["last_host_observation"] is None
    assert coverage["recorded_gaps"] == 0


@pytest.mark.parametrize("table", ["activation_usage", "summary_runs"])
def test_old_schema_is_not_upgraded_or_silently_treated_as_unknown(system, table):
    runtime, _, reader = system
    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO summary_runs(run_id,started_at,state,input_bytes) "
            "VALUES('old-summary',1000,'summarized',0)"
        )
        db.execute(f"ALTER TABLE {table} DROP COLUMN resolved_model")
    before = dump(runtime)
    Runtime(Store(runtime.store.directory))
    assert dump(runtime) == before
    with pytest.raises(FirmError, match=r"no such column: (t\.)?resolved_model"):
        read(reader, "usage")
    assert dump(runtime) == before


def test_recording_idempotence_rollback_promotion_and_failures(system, caplog):
    runtime, now, reader = system
    first = start(runtime)
    analyst = runtime.lifecycle.hire(
        "founder", "temp", "Work", "main", temporary_periods=2, request_id="temp"
    )["employee_id"]
    activation = runtime.admit()
    runtime.mark_started(activation.activation_id)
    runtime.appointments.promote("founder", analyst, "promote")
    runtime.appointments.promote("founder", analyst, "promote")
    runtime.tools(first.token).handoff("Notes", "wait", "handoff")
    runtime.tools(first.token).handoff("Notes", "wait", "handoff")
    kinds = [r["kind"] for r in read(reader, "timeline")["rows"] if r["type"] == "event"]
    assert kinds.count("appointment.started") == 1
    assert kinds.count("appointment.promoted") == 1
    assert kinds.count("activation.handoff_saved") == 1
    usage = read(reader, "usage")
    allocation = next(r["appointment"] for r in usage["rows"] if r.get("label") == analyst)
    assert allocation["kind"] == "durable"
    assert allocation["used_periods"] == 1
    assert allocation["periods_in_window"] == 1
    before = dump(runtime)
    with pytest.raises(RuntimeError):
        with runtime.store.transaction() as db:
            analysis_history.record(db, 1100, "role.held", "founder")
            raise RuntimeError("rollback")
    assert dump(runtime) == before
    with runtime.store.transaction() as db:
        db.execute(
            "CREATE TRIGGER break_analysis BEFORE INSERT ON analysis_events BEGIN "
            "SELECT RAISE(ABORT,'analysis unavailable'); END"
        )
    runtime.stop()
    runtime.finish(first.activation_id)
    assert "recording failed" in caplog.text.lower()
    with runtime.store.read() as db:
        assert (
            db.execute(
                "SELECT state FROM activations WHERE activation_id=?", (first.activation_id,)
            ).fetchone()[0]
            == "completed"
        )
    assert read(reader)["coverage"]["recording_failure_pending"]
    with runtime.store.transaction() as db:
        db.execute("DROP TRIGGER break_analysis")
        analysis_history.record(db, now[0], "analysis.started", epoch="after-failure")
    assert read(reader)["coverage"]["recorded_gaps"] == 1


class FakeMachines:
    """The sandbox as the observer sees it: one reading of every machine, or a failure."""

    def __init__(self, samples):
        self.samples = samples
        self.calls = 0

    def resources(self):
        self.calls += 1
        if isinstance(self.samples, Exception):
            raise self.samples
        return self.samples


STOPPED = {"host": {"boot": "host-1", "cpus": 10}, "linux": None, "mac": None}
RUNNING = {
    "host": {"boot": "host-1", "cpus": 10, "memory_available_bytes": 20 << 30},
    "linux": {"boot": "linux-1", "cpus": 8, "memory_available_bytes": 9 << 30,
              "host_footprint_bytes": 22 << 30},
    "mac": {"boot": "mac-boot-1", "cpus": 8, "memory_available_bytes": 6 << 30},
}


def recorded_samples(runtime):
    with runtime.store.read() as db:
        return [dict(r) for r in db.execute("SELECT * FROM resource_samples ORDER BY sequence")]


def test_resource_samples_are_recorded_once_a_minute_while_a_vm_runs(system, caplog):
    runtime, now, reader = system
    machines = FakeMachines(STOPPED)
    observer = analysis_observer.AnalysisObserver(runtime.store, machines)
    observer.resources()
    assert recorded_samples(runtime) == []  # a stopped firm's host counters say nothing
    now[0] += 61
    machines.samples = RUNNING
    observer.resources()
    now[0] += 30
    observer.resources()
    assert machines.calls == 2
    assert [(r["machine"], r["observed_at"]) for r in recorded_samples(runtime)] == [
        ("host", 1061.0),
        ("linux", 1061.0),
        ("mac", 1061.0),
    ]
    linux = recorded_samples(runtime)[1]
    assert linux["cpus"] == 8 and linux["host_footprint_bytes"] == 22 << 30
    assert linux["compressed_bytes"] is None
    now[0] += 61
    machines.samples = SandboxUnavailable("guest control connection failed")
    observer.resources()
    assert "Resource sample failed" in caplog.text
    assert len(recorded_samples(runtime)) == 3
    # A fault the sandbox did not name is a bug, logged with its traceback; the host goes
    # on, and the next minute's sample is recorded.
    caplog.clear()
    now[0] += 61
    machines.samples = KeyError("host")
    observer.resources()
    assert "Resource sample failed" in caplog.text and "KeyError: 'host'" in caplog.text
    now[0] += 61
    machines.samples = RUNNING
    observer.resources()
    assert len(recorded_samples(runtime)) == 6


def test_observer_deduplicates_and_marks_new_epoch(system):
    runtime, now, reader = system
    observer = analysis_observer.AnalysisObserver(runtime.store, FakeMachines(STOPPED))
    observer.start()
    observer.sample()
    before = dump(runtime)
    now[0] += 5
    observer.sample()
    assert dump(runtime) == before
    runtime.start()
    observer.sample()
    observer.stop()
    next_host = analysis_observer.AnalysisObserver(runtime.store, FakeMachines(STOPPED))
    next_host.start()
    next_host.sample()
    events = [r for r in read(reader, "timeline")["rows"] if r.get("kind") == "readiness.observed"]
    assert len(events) == 3


def test_cli_analyze_narrows_a_section_to_one_row_type(system, monkeypatch, capsys):
    runtime, now, reader = system
    start(runtime)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "firm", "analyze", str(runtime.store.path.parent.parent),
            "--section", "timeline", "--row-type", "activation",
            "--from", "1970-01-01T00:00:00+00:00", "--until", "1970-01-02T00:00:00+00:00",
        ],
    )
    cli.main()
    rows = json.loads(capsys.readouterr().out)["rows"]
    assert rows and {row["type"] for row in rows} == {"activation"}


def test_console_breakdowns_filter_before_paging_without_hiding_api_events(system):
    runtime, now, reader = system
    start(runtime)
    now[0] += 10
    runtime.lifecycle.hire("founder", "analyst", "Work", "main", request_id="hire")
    analyst = runtime.admit()
    before = dump(runtime)
    first = read(reader, "timeline", row_type="activation", limit=1)
    assert first["total_rows"] == 2
    assert first["rows"][0]["type"] == "activation"
    assert first["rows"][0]["activation_id"] == analyst.activation_id
    second = read(reader, "timeline", row_type="activation", limit=1, cursor=first["next_cursor"])
    assert second["rows"][0]["type"] == "activation"
    assert second["rows"][0]["id"] != first["rows"][0]["id"]
    assert second["next_cursor"] is None
    assert any(row["type"] == "event" for row in read(reader, "timeline")["rows"])
    roles = read(reader, "usage", row_type="role", limit=1)
    assert roles["total_rows"] == 2
    assert roles["rows"][0]["type"] == "role"
    with pytest.raises(AnalysisQueryError):
        read(reader, "usage", row_type="session", cursor=roles["next_cursor"])
    with pytest.raises(AnalysisQueryError):
        read(reader, "timeline", cursor=first["next_cursor"])
    with pytest.raises(AnalysisQueryError):
        read(reader, "readiness", row_type="activation")
    assert dump(runtime) == before


def test_paging_pins_selection_and_totals_across_concurrent_writes(system):
    runtime, now, reader = system
    start(runtime)
    for i in range(5):
        runtime.lifecycle.hire("founder", f"analyst{i}", "Work", "main", request_id=f"hire{i}")
    first = read(reader, "timeline", limit=2)
    ids = [r["id"] for r in first["rows"]]
    runtime.lifecycle.hire("founder", "late", "Work", "main", request_id="late")
    next_cursor = first["next_cursor"]
    while next_cursor:
        page = read(reader, "timeline", limit=2, cursor=next_cursor)
        assert page["total_rows"] == first["total_rows"]
        ids += [r["id"] for r in page["rows"]]
        next_cursor = page["next_cursor"]
    assert len(ids) == len(set(ids)) == first["total_rows"]
    assert read(reader, "timeline", limit=500)["total_rows"] > len(ids)
    with pytest.raises(AnalysisQueryError):
        reader.read("timeline", from_at=1, until=10000, cursor=first["next_cursor"])
    with pytest.raises(AnalysisNotFound):
        read(reader, employee_id="does-not-exist")


@pytest.mark.parametrize(
    "query",
    [
        {"from_at": float("nan")},
        {"until": float("inf")},
        {"from_at": 2000, "until": 1000},
        {"limit": 0},
        {"limit": 501},
        {"cursor": "garbage"},
    ],
)
def test_invalid_queries(system, query):
    with pytest.raises(AnalysisQueryError):
        system[2].read("timeline", **query)


def test_analysis_routes_auth_errors_and_no_mutations(system):
    runtime, now, reader = system
    host = "127.0.0.1:8765"
    app = build_console_app(runtime, allowed_host=host)
    paths = [
        f"/api/analysis/{s}"
        for s in ("overview", "timeline", "usage", "conversations", "readiness", "resources")
    ]
    paths += ["/api/analysis/roles/founder/readiness", "/api/analysis/conversations/missing"]
    with TestClient(app, base_url="http://" + host) as client:
        assert all(client.get(path).status_code == 401 for path in paths)
        client.get(f"/unlock/{app.state.console_key}")
        before = dump(runtime)
        for path in paths[:-1]:
            assert client.get(path).status_code == 200
            assert (
                client.post(
                    path,
                    headers={
                        "Origin": f"http://{host}",
                        "Sec-Fetch-Site": "same-origin",
                    },
                ).status_code
                == 405
            )
        assert client.get(paths[-1]).status_code == 404
        assert client.get("/api/analysis/timeline?limit=999").status_code == 400
        assert client.get("/api/analysis/nope").status_code == 404
        assert dump(runtime) == before


def test_snapshot_keeps_one_view_during_writes(system):
    runtime, now, reader = system
    with reader.snapshot() as (db, sampled):
        before = db.execute("SELECT state FROM firm").fetchone()[0]
        runtime.start()
        assert db.execute("SELECT state FROM firm").fetchone()[0] == before == "stopped"
        with pytest.raises(sqlite3.OperationalError):
            db.execute("UPDATE firm SET state='running'")


@pytest.mark.slow
def test_representative_analysis_volume(system):
    runtime, now, reader = system
    with runtime.store.transaction() as db:
        db.executemany(
            "INSERT INTO roles(employee_id,address,manager_id,identity,execution_profile,"
            "recovery_episode,created_at) VALUES(?,?,'founder','analyst','main','1',1000)",
            [(f"scale{i}", f"scale{i}") for i in range(5)],
        )
        db.executemany(
            "INSERT INTO activations(activation_id,employee_id,session_id,state,"
            "wake_snapshot,context_json,created_at,started_at,finished_at) "
            "VALUES(?,? ,?,'completed','[]','{}',?,?,?)",
            [
                (f"a{i}", f"scale{i % 5}", f"s{i // 50}-{i % 5}", 1000 + i, 1001 + i, 1005 + i)
                for i in range(10000)
            ],
        )
        db.executemany(
            "INSERT INTO context_sessions(session_id,employee_id,execution_profile,"
            "advisory_fraction,handoff_reserve) VALUES(?,?,'main',0.6,5000)",
            [(f"s{i}-{j}", f"scale{j}") for i in range(200) for j in range(5)],
        )
        db.executemany(
            "INSERT INTO conversations VALUES(?,?,?,NULL,'[]',NULL,1000)",
            [(f"x{i}", i + 1, f'["x{i}"]') for i in range(2000)],
        )
        db.executemany(
            "INSERT INTO messages(message_id,sequence,conversation_id,author_id,author_address,"
            "author_identity,recipients_json,participants_json,subject,body,created_at) "
            "VALUES(?,? ,?,'owner','owner','Owner','[]','[]','Work','Body',?)",
            [(f"m{i}", i + 1, f"x{i // 5}", 1000 + i) for i in range(10000)],
        )
        db.executemany(
            "INSERT INTO message_deliveries(message_id,employee_id) VALUES(?,?)",
            [(f"m{i}", f"scale{j}") for i in range(10000) for j in range(5)],
        )
    now[0] = 12000
    result = reader.read(from_at=0, until=12000, limit=100)
    assert result["timeline"]["activation_count"] == 10000
    assert result["conversations"]["delivery_count"] == 50000
    assert len(result["conversations"]["rows"]) == 100



def disk_mails(runtime):
    with runtime.store.read() as db:
        return [dict(row) for row in db.execute(
            "SELECT * FROM messages WHERE body LIKE 'Linux disk %\n\n%' ORDER BY sequence")]


def record_linux_disk(runtime, now, used, *, config=None):
    with runtime.store.transaction() as db:
        analysis_observer.record_resources(
            db, now, "linux",
            {"disk_used_bytes": used * 1024**3 if used is not None else None,
             "disk_total_bytes": 100 * 1024**3},
            notice=runtime.messaging.notice, sandbox_toml=config,
        )


def test_linux_owner_disk_mail_hysteresis_and_reentry(system):
    runtime, now, _ = system
    for used, subjects in [
        (84, []), (85, ["low"]), (90, ["low"]), (83, ["low"]), (80, ["low"]),
        (84, ["low"]), (85, ["low"]), (79, ["low", "recovered"]),
        (81, ["low", "recovered"]), (85, ["low", "recovered", "low"]),
    ]:
        record_linux_disk(runtime, now[0], used, config="/firm/sandbox.toml")
        assert [m["body"].splitlines()[0] for m in disk_mails(runtime)] == [
            "Linux disk " + subject for subject in subjects]
        now[0] += 600
    low, recovery, _ = disk_mails(runtime)
    assert [r["employee_id"] for r in json.loads(low["recipients_json"])] == ["owner"]
    assert low["author_id"] == OPERATIONS
    assert low["subject"] is recovery["subject"] is None
    assert low["conversation_id"] == recovery["conversation_id"]
    assert low["body"] == (
        "Linux disk low\n\n"
        "The firm's Linux disk is 85% used (15.0 GiB free). Roles have been told and asked "
        "to delete what they no longer need; give them a work period or two before acting "
        "yourself. To see each role's usage with its sandbox role ID (r- followed by the "
        "employee ID), run `firm-sandbox --config /firm/sandbox.toml storage`. To empty a "
        "role's scratch and remove its containers, dangling images and build cache, "
        "run `firm-sandbox --config /firm/sandbox.toml dispose ROLE` with that ID while the "
        "role is not in a work period; the role is not told, so anything it kept in scratch "
        "is gone. To reclaim an already-retired role's drive workspace, private `work` and "
        "`.firm` dirs, tagged images and volumes, run `firm-sandbox --config /firm/sandbox.toml "
        "purge ROLE` (or pass `--home` or `--workspace`)."
    )
    assert recovery["body"] == (
        "Linux disk recovered\n\n"
        "The firm's Linux disk is back to 79% used (21.0 GiB free). No action is needed.")


def test_linux_owner_disk_mail_ignores_unknown_and_other_machines(system):
    runtime, now, _ = system
    record_linux_disk(runtime, now[0], None)
    with runtime.store.transaction() as db:
        analysis_observer.record_resources(
            db, now[0], "mac", {"disk_used_bytes": 95, "disk_total_bytes": 100},
            notice=runtime.messaging.notice)
    assert disk_mails(runtime) == []
    record_linux_disk(runtime, now[0], 90)
    assert disk_mails(runtime)[0]["body"].endswith(" PATH is the firm's sandbox.toml.")
    record_linux_disk(runtime, now[0], None)
    assert len(disk_mails(runtime)) == 1
    # Persisted alert state survives a gap in sampling.
    now[0] += 181
    record_linux_disk(runtime, now[0], 90)
    assert [m["body"].splitlines()[0] for m in disk_mails(runtime)] == ["Linux disk low"]


def test_linux_owner_disk_notice_and_sample_commit_together(system):
    runtime, now, _ = system
    with pytest.raises(RuntimeError, match="rollback"):
        with runtime.store.transaction() as db:
            analysis_observer.record_resources(
                db, now[0], "linux", {"disk_used_bytes": 90, "disk_total_bytes": 100},
                notice=runtime.messaging.notice)
            assert db.execute("SELECT COUNT(*) FROM resource_samples").fetchone()[0] == 1
            assert db.execute(
                "SELECT COUNT(*) FROM messages WHERE body LIKE 'Linux disk low\n\n%'"
            ).fetchone()[0] == 1
            raise RuntimeError("rollback")
    assert disk_mails(runtime) == []
    with runtime.store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM resource_samples").fetchone()[0] == 0
    record_linux_disk(runtime, now[0], 90)
    assert len(disk_mails(runtime)) == 1



def test_observer_disk_mail_uses_config_and_survives_observer_restart(system):
    runtime, now, _ = system
    sample = {"linux": {"disk_used_bytes": 90 * 1024**3, "disk_total_bytes": 100 * 1024**3}}
    machines = FakeMachines(sample)
    # Even with admissions stopped, a running VM supplies resource samples.
    assert runtime.status()["state"] == "stopped"
    for _ in range(2):
        observer = analysis_observer.AnalysisObserver(
            runtime.store, machines, messaging=runtime.messaging,
            sandbox_toml="/firm/sandbox.toml")
        observer.resources()
        now[0] += 60
    assert len(disk_mails(runtime)) == 1
    assert "--config /firm/sandbox.toml storage" in disk_mails(runtime)[0]["body"]
    machines.samples = STOPPED
    observer.resources()
    assert len(recorded_samples(runtime)) == 2



def test_disk_alert_survives_hours_in_band_and_restart_then_recovers_and_reenters(system):
    runtime, now, _ = system
    record_linux_disk(runtime, now[0], 86, config="/firm path/sandbox.toml")
    assert "--config '/firm path/sandbox.toml' storage" in disk_mails(runtime)[0]["body"]
    for index in range(180):
        now[0] += 60
        record_linux_disk(runtime, now[0], 80 + index % 5)
    assert [m["body"].splitlines()[0] for m in disk_mails(runtime)] == ["Linux disk low"]
    now[0] += 86400
    sample = {"linux": {"disk_used_bytes": 90 * 1024**3, "disk_total_bytes": 100 * 1024**3}}
    analysis_observer.AnalysisObserver(
        runtime.store, FakeMachines(sample), messaging=runtime.messaging).resources()
    assert len(disk_mails(runtime)) == 1
    now[0] += 600
    record_linux_disk(runtime, now[0], 79.6)
    assert disk_mails(runtime)[-1]["body"] == (
        "Linux disk recovered\n\n"
        "The firm's Linux disk is back to 79% used (20.4 GiB free). No action is needed.")
    now[0] += 600
    record_linux_disk(runtime, now[0], 90)
    record_linux_disk(runtime, now[0], None)
    assert [m["body"].splitlines()[0] for m in disk_mails(runtime)] == [
        "Linux disk low", "Linux disk recovered", "Linux disk low"]
    with runtime.store.read() as db:
        assert analysis_observer._linux_disk_alerted(db)
        index = db.execute("PRAGMA index_info(resource_samples_by_machine)").fetchall()
        assert [column["name"] for column in index] == ["machine", "observed_at"]


def _runtime_imports(path):
    """Every firm_runtime module a source file imports, including function-level imports."""
    package = path.parent
    found = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom):
            absolute = node.level == 0 and (node.module or "").startswith("firm_runtime")
            if node.level == 1 or absolute:
                parts = (node.module or "").split(".")[1 if absolute else 0 :]
                names = [parts[0]] if parts and parts[0] else [a.name for a in node.names]
                found.update(names)
        elif isinstance(node, ast.Import):
            found.update(
                a.name.split(".")[1] for a in node.names if a.name.startswith("firm_runtime.")
            )
    return {name for name in found if (package / f"{name}.py").exists()}


def test_analysis_history_never_reaches_the_analysis_facade():
    """The recording side reads readiness directly; it must not import the reader back."""
    package = Path(analysis_history.__file__).parent
    parents = {"analysis_history": None, "analysis_observer": None}
    pending = ["analysis_history", "analysis_observer"]
    while pending:
        current = pending.pop()
        for name in _runtime_imports(package / f"{current}.py"):
            if name not in parents:
                parents[name] = current
                pending.append(name)
    chain = ["analysis"]
    while chain[-1] in parents and parents[chain[-1]]:
        chain.append(parents[chain[-1]])
    assert "analysis" not in parents, " <- ".join(chain)
    assert "analysis_readiness" in parents
    # The event log itself imports nothing from the package; only the observer reads readiness.
    assert _runtime_imports(package / "analysis_history.py") == set()
