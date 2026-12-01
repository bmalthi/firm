"""The console snapshot and role pages: firm and station state, accounts and
quota, role cards, trees, search and detail (``console_snapshot``).
"""

import json
import time

import pytest
from runtime_test_support import console_login as _login
from runtime_test_support import console_system as _system

from firm_runtime.analysis import AnalysisReader
from firm_runtime.provider_contract import ProviderUsage, SubscriptionPollResult
from firm_runtime.runtime import Runtime
from firm_runtime.store import OWNER, Store


def test_console_role_mandate_uses_discovery_contract(tmp_path):
    runtime, _, analyst, app = _system(tmp_path)
    expected = runtime.discovery.get_role(OWNER, employee_id=analyst, section="mandate")
    with _login(app) as client:
        result = client.get(f"/api/roles/{analyst}?section=mandate")
        assert result.status_code == 200
        value = result.json()
        assert value.pop("owner_facts")["execution_profile"] == "default"
        assert value == expected
        assert client.get(f"/api/roles/{analyst}?section=profile").status_code == 200
        assert client.get(f"/api/roles/{analyst}?section=all").status_code == 400


def test_snapshot_carries_one_row_per_mac_station_with_its_holder(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    runtime.start()
    activation = runtime.admit()
    runtime.mark_started(activation.activation_id)
    lease = {
        "lease_id": "l1",
        "station": 1,
        "ssh_host": "127.0.0.1",
        "ssh_port": 2222,
        "user": "firmstation1",
        "drive": "/drive",
        "project_dir": "/drive/work",
        "key_path": "/state/credentials/mac-l1",
    }
    stations = [
        {
            "station": 1,
            "configured": True,
            "enrolled": True,
            "held": True,
            "lease_id": "l1",
            "holder": "r-" + activation.employee_id,
            "since": 100.0,
            "dirty": False,
        },
        {
            "station": 2,
            "configured": True,
            "enrolled": True,
            "held": False,
            "lease_id": None,
            "holder": None,
            "since": None,
            "dirty": True,
        },
    ]
    runtime.mac.open(
        # The runtime's record of the grant is the sandbox lease's last step.
        acquire=lambda employee_id, activation_id, *, commit: commit(lease) or lease,
        release=lambda lease_id: {"status": "ok", "clean": True, "checks": {}},
        status=lambda: {"configured": True, "enrolled": True, "stations": stations},
        connect=lambda lease_id: None,
        write_work_file=lambda *arguments: "",
    )
    assert runtime.mac.acquire(activation.token)["status"] == "granted"
    with _login(app) as client:
        mac = client.get("/api/snapshot").json()["mac"]
    assert mac["configured"] is True and len(mac["stations"]) == 2
    assert mac["stations"][0]["holder"] == "founder"
    assert mac["stations"][1] == {**stations[1], "holder": None}


def test_snapshot_separates_past_drain_from_current_execution(tmp_path):
    runtime, founder, _, app = _system(tmp_path)
    runtime.start()
    activation = runtime.admit()
    runtime.stop()
    runtime.finish(activation.activation_id, outcome="interrupted")
    runtime.start()
    with _login(app) as client:
        response = client.get("/api/snapshot")
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["firm"]["state"] == "running"
        past = data["drain_outcomes"][0]
        assert past["confirmed_exit"] and past["requested_at"] is not None
        assert past["address"] == "founder"
        assert past["finished_at"] is not None
        assert "mandate" not in data["roles"][0]
        assert data["roles"][0]["created_at"] is not None


def test_accounts_are_observable_without_exposing_credentials(tmp_path):
    runtime, _, _, app = _system(tmp_path)
    incident = runtime.accounts.pause(OWNER, "profile", "default", "config")
    with _login(app) as client:
        data = client.get("/api/snapshot").json()
        assert data["accounts"]["incidents"][0]["incident_id"] == incident["incident_id"]
        assert "auth_file" not in json.dumps(data)


def test_snapshot_account_recovery_paths_and_admissions(tmp_path, monkeypatch):
    from firm_runtime import accounts

    custom = tmp_path / "custom-login.json"
    secret = "credential-contents-must-never-reach-the-console"
    custom.write_text(json.dumps({"token": secret}))
    runtime, founder, _, app = _system(tmp_path)
    runtime.owner.configure(
        OWNER,
        {
            "max_active": 2,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {
                "default": {
                    "provider": "codex", "model": "test", "effort": "low",
                    "accounts": ["main"],
                }
            },
            "accounts": {
                "main": {"provider": "codex", "max_active": 2},
                "explicit-default": {
                    "provider": "codex", "max_active": 2,
                    "auth_file": str(accounts.credentials_path("explicit-default")),
                },
                "custom": {
                    "provider": "codex", "max_active": 2, "auth_file": str(custom),
                },
            },
        },
    )
    now = [time.time()]
    monkeypatch.setattr(runtime.store, "clock", lambda: now[0])
    # No lifespan/observer thread: this test never reads credentials or calls a provider.
    client = _login(app)

    def read_accounts():
        response = client.get("/api/snapshot")
        assert response.status_code == 200, response.text
        assert secret not in response.text
        return {a["account_id"]: a for a in response.json()["accounts"]["accounts"]}

    before = read_accounts()
    assert before["main"]["auth_file"] == str(accounts.credentials_path("main"))
    assert before["main"]["default_auth_file"] is True
    assert before["explicit-default"]["default_auth_file"] is True
    assert before["custom"]["auth_file"] == str(custom)
    assert before["custom"]["default_auth_file"] is False
    assert all(a["last_started_at"] is None for a in before.values())

    runtime.start()
    first = runtime.admit()
    assert first.employee_id == founder
    first_at = now[0]
    assert read_accounts()["main"]["last_started_at"] == first_at
    now[0] += 10
    runtime.mark_started(first.activation_id)
    runtime.finish(first.activation_id)
    # Starting later and finishing do not rewrite the admission timestamp.
    assert read_accounts()["main"]["last_started_at"] == first_at
    now[0] += 10
    second = runtime.admit()
    latest_at = now[0]
    runtime.mark_started(second.activation_id)
    runtime.finish(second.activation_id)
    # A whole work period may occur between polls, on another role's session.
    final = read_accounts()
    assert final["main"]["last_started_at"] == latest_at
    assert final["custom"]["last_started_at"] is None
    assert final["explicit-default"]["last_started_at"] is None
    client.close()


def test_snapshot_mandate_revision_tracks_latest_without_loading_body(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    with _login(app) as client:
        roles = {r["employee_id"]: r for r in client.get("/api/snapshot").json()["roles"]}
        assert roles[founder]["mandate_revision"] == 0
        assert roles[analyst]["mandate_revision"] == 0
        runtime.lifecycle.revise_mandate(
            OWNER, founder, 0, "A revised mandate.", request_id="revise-founder"
        )
        roles = {r["employee_id"]: r for r in client.get("/api/snapshot").json()["roles"]}
        assert roles[founder]["mandate_revision"] == 1
        assert roles[analyst]["mandate_revision"] == 0
        assert "A revised mandate." not in json.dumps(roles)


def test_snapshot_leads_with_what_needs_the_owner(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    runtime.start()
    invocation = runtime.admit()
    runtime.mark_started(invocation.activation_id)
    tools = runtime.tools(invocation.token)
    tools.request_access("network_host", "pypi.org", "Install packages", "ask")
    tools.send([OWNER], [], "Blocked on packages")
    with _login(app) as client:
        needs = client.get("/api/snapshot").json()["needs_you"]
        page = client.get("/").text
        network = client.get("/api/analysis/network").json()
    assert network["live"] is False and network["pending_requests"][0]["resource"] == "pypi.org"
    assert needs["owner_mail"] == 1
    (request,) = needs["requests"]
    assert (request["request_id"], request["resource"], request["purpose"]) == (
        "q1",
        "pypi.org",
        "Install packages",
    )
    assert request["employee_id"] == invocation.employee_id and request["address"]
    assert 'id="decision-list"' in page
    assert 'id="decision-count"' in page
    assert 'id="mail-count"' in page


def test_github_repositories_requested_grants_and_revocations_are_listed(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO github_repositories VALUES('firmery/test-app',?,'The web app',5)",
            (founder,),
        )
        db.execute(
            "INSERT INTO github_grants VALUES('firmery/test-app','founder/analyst','write',"
            "'requested',6)"
        )
        db.execute("INSERT INTO github_revocations VALUES('firmery/test-app','',7)")
    with _login(app) as client:
        data = client.get("/api/snapshot").json()["github"]
    assert data == {
        "repositories": [
            {
                "repository": "firmery/test-app",
                "employee_id": "founder",
                "address": "founder",
                "purpose": "The web app",
                "created_at": 5,
            }
        ],
        "grants": [
            {
                "repository": "firmery/test-app",
                "address": "founder/analyst",
                "access": "write",
                "source": "requested",
                "created_at": 6,
            }
        ],
        "revocations": [{"repository": "firmery/test-app", "address": "", "revoked_at": 7}],
    }


@pytest.mark.parametrize(
    "provider,model,next_model,resolved_model,window",
    [
        ("claude", "opus", "sonnet", "claude-opus-4-8", 500000),
        ("codex", "gpt-5.6-sol", "gpt-6-astra", "gpt-5.6-sol-resolved", 256000),
    ],
)
@pytest.mark.parametrize("observed", [False, True])
def test_role_parameters_use_retained_binding_before_new_profile_settings(
    tmp_path,
    provider,
    model,
    next_model,
    resolved_model,
    window,
    observed,
):
    runtime, founder, analyst, app = _system(tmp_path)
    config = {
        "max_active": 2,
        "staffing": False,
        "founder_profile": "default",
        "profiles": {
            "default": {
                "provider": provider,
                "model": model,
                "effort": "high",
                "accounts": ["a"],
            }
        },
        "accounts": {
            "a": {
                "provider": provider,
                "auth_file": "/private/secret-auth",
                "max_active": 2,
            }
        },
    }
    runtime.owner.configure(OWNER, config)
    runtime.start()
    invocation = runtime.admit()
    assert invocation.employee_id == founder
    assert resolved_model not in (model, next_model)
    if observed:
        runtime.record_usage(
            invocation.activation_id, ProviderUsage(resolved_model=resolved_model)
        )
    config["profiles"]["default"].update(model=next_model, effort="low")
    runtime.owner.configure(OWNER, config)
    with runtime.store.read() as db:
        before = list(db.iterdump())
    with _login(app) as client:
        data = client.get("/api/snapshot").json()
        roles = {r["employee_id"]: r for r in data["roles"]}
        retained = roles[founder]["execution"]
        assert retained == {
            "source": "retained_session",
            "profile": "default",
            "provider": provider,
            "model": model,
            "resolved_model": resolved_model if observed else None,
            "effort": "high",
            "context_window": window,
            "context_advisory_fraction": 0.6,
            "handoff_reserve": 10000,
        }
        fresh = roles[analyst]["execution"]
        assert fresh["source"] == "configured_profile"
        assert (fresh["model"], fresh["effort"]) == (next_model, "low")
        assert fresh["resolved_model"] is None
        tree = client.get("/api/roles/tree").json()
        assert tree["root"]["execution"] == retained
        assert next(
            role["execution"] for role in tree["nodes"] if role["employee_id"] == analyst
        ) == fresh
        search = client.get("/api/roles/search?query=analyst").json()
        assert search["roles"][0]["execution"] == fresh
        search = client.get("/api/roles/search?query=founder").json()
        assert next(
            role["execution"] for role in search["roles"] if role["employee_id"] == founder
        ) == retained
        assert "/private/secret-auth" not in json.dumps(roles)
        assert data["accounts"]["accounts"][0]["auth_file"] == "/private/secret-auth"
    with runtime.store.read() as db:
        assert list(db.iterdump()) == before


def test_console_attaches_display_quota_for_both_providers(tmp_path, monkeypatch):
    from firm_runtime import console
    from firm_runtime.quota_observer import QuotaObserver

    class TestObserver(QuotaObserver):
        def __init__(self, accounts):
            def reading(_):
                return SubscriptionPollResult(
                    "reading",
                    ({"label": "Weekly allowance", "used_percent": 100, "resets_at": 200},),
                )

            super().__init__(
                accounts, fetchers={"claude": reading, "codex": reading}, clock=lambda: 100
            )

        def start(self):
            self.refresh()

    monkeypatch.setattr(console, "QuotaObserver", TestObserver)
    runtime, _, _, app = _system(tmp_path)
    runtime.owner.configure(
        OWNER,
        {
            "max_active": 2,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {
                "default": {
                    "provider": "claude",
                    "model": "opus",
                    "effort": "high",
                    "accounts": ["claude"],
                }
            },
            "accounts": {
                p: {"provider": p, "auth_file": "/private/secret", "max_active": 2}
                for p in ("claude", "codex")
            },
        },
    )
    with runtime.store.read() as db:
        before = list(db.iterdump())
    with _login(app) as client:
        data = client.get("/api/snapshot").json()
        assert len(data["accounts"]["accounts"]) == 2
        for account in data["accounts"]["accounts"]:
            assert account["subscription_quota"]["state"] == "current"
            assert account["subscription_quota"]["windows"][0]["used_percent"] == 100
        assert all(a["auth_file"] == "/private/secret" for a in data["accounts"]["accounts"])
    with runtime.store.read() as db:
        assert list(db.iterdump()) == before


def test_console_shows_recorded_stream_allowance_for_setup_token_accounts(tmp_path, monkeypatch):
    from firm_runtime import console
    from firm_runtime.quota_observer import QuotaObserver

    class TestObserver(QuotaObserver):
        def __init__(self, accounts):
            super().__init__(
                accounts, fetchers={"claude": lambda _: SubscriptionPollResult("stream_only")}
            )

        def start(self):
            self.refresh()

    monkeypatch.setattr(console, "QuotaObserver", TestObserver)
    runtime, _, _, app = _system(tmp_path)
    runtime.owner.configure(
        OWNER,
        {
            "max_active": 2,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {
                "default": {
                    "provider": "claude",
                    "model": "opus",
                    "effort": "high",
                    "accounts": ["waiting", "streamed"],
                }
            },
            "accounts": {
                name: {"provider": "claude", "auth_file": "/private/secret", "max_active": 1}
                for name in ("waiting", "streamed")
            },
        },
    )
    window = {"window": "seven_day", "used_percent": 54.0, "resets_at": 4_000_000_000}
    runtime.accounts.record_subscription("streamed", [window])
    with _login(app) as client:
        accounts = {
            account["account_id"]: account["subscription_quota"]
            for account in client.get("/api/snapshot").json()["accounts"]["accounts"]
        }
    assert accounts["waiting"] == {
        "state": "awaiting_stream",
        "windows": [],
        "capability": {"stream": True, "poll": "stream_only"},
    }
    assert accounts["streamed"]["state"] == "current"
    assert accounts["streamed"]["windows"][0]["label"] == "Weekly allowance"
    assert accounts["streamed"]["windows"][0]["used_percent"] == 54.0
    with runtime.store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM account_observations").fetchone()[0] == 0


def test_console_role_browsing_is_paged_and_full_documents_are_on_demand(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    runtime.lifecycle.hire(
        founder, "analyst-two", "Own analyst two tasks.", "default", request_id="hire-analyst-two"
    )
    with runtime.store.transaction() as db:
        db.execute(
            "UPDATE roles SET public_profile=?,public_profile_status='available' "
            "WHERE employee_id=?",
            ("A private profile should be returned only by explicit inspection.", analyst),
        )
    client = _login(app)
    with client:
        tree = client.get("/api/roles/tree?depth=1&limit=1").json()
        assert tree["root"]["employee_id"] == founder
        assert tree["remaining"] == 1
        assert tree["continuation"]
        search = client.get("/api/roles/search?query=analyst-two&limit=1").json()
        assert search["total_matches"] == 2
        assert search["roles"][0]["address"] == "founder/analyst-two"
        detail = client.get(f"/api/roles/{analyst}?section=profile").json()
        assert detail["documents"]["profile"]["text"] == (
            "A private profile should be returned only by explicit inspection."
        )
        assert detail["documents"]["profile"]["complete"] is True
        assert detail["owner_facts"]["execution_profile"] == "default"
        assert client.get(f"/api/roles/{analyst}?section=mandate").status_code == 200
        assert "mandate" not in detail["documents"]


def test_console_signed_role_document_cursor_rejects_source_change(tmp_path):
    runtime, _, analyst, app = _system(tmp_path)
    long_profile = "profile " * 10000
    with runtime.store.transaction() as db:
        db.execute(
            "UPDATE roles SET public_profile=?,public_profile_status='available' "
            "WHERE employee_id=?",
            (long_profile, analyst),
        )
    client = _login(app)
    with client:
        page = client.get(f"/api/roles/{analyst}?section=profile").json()
        assert page["continuation"]
        with runtime.store.transaction() as db:
            db.execute(
                "UPDATE roles SET public_profile=? WHERE employee_id=?", ("changed", analyst)
            )
        stale = client.get(f"/api/roles/{analyst}?section=profile&cursor={page['continuation']}")
        assert stale.status_code == 400
        assert "restart" in stale.json()["error"]["message"]


def test_console_uses_explicit_public_names_in_role_cards(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    with runtime.store.transaction() as db:
        db.executemany(
            "UPDATE roles SET public_profile=?,public_profile_status='available' "
            "WHERE employee_id=?",
            [
                ("# Profile\n\n**Public name:** founder\n**Title:** Director", founder),
                (
                    "# Profile — analyst\n\n**Public name:** Wren Calloway\n**Title:** Designer",
                    analyst,
                ),
            ],
        )
    with _login(app) as client:
        snapshot = client.get("/api/snapshot").json()
        names = {role["employee_id"]: role["identity"] for role in snapshot["roles"]}
        assert names == {founder: "founder", analyst: "Wren Calloway"}
        tree = client.get("/api/roles/tree").json()
        assert tree["nodes"][0]["identity"] == "Wren Calloway"
        search = client.get("/api/roles/search?query=Wren").json()
        assert search["roles"][0]["identity"] == "Wren Calloway"


def test_console_renders_measured_usage_facts_when_runtime_provides_them(tmp_path):
    runtime, _, _, app = _system(tmp_path)
    calls = []

    def usage(actor, *, employee_id=None, limit=100):
        calls.append((actor, employee_id, limit))
        return {
            "sessions": [
                {
                    "employee_id": "founder",
                    "current_context_tokens": 250,
                    "high_water_context_tokens": 400,
                }
            ],
            "activations": [{"employee_id": "founder", "input_tokens": 123}],
            "sessions_omitted": 0,
            "activations_omitted": 0,
        }

    runtime.usage_diagnostics = usage
    client = _login(app)
    with client:
        snapshot = client.get("/api/snapshot").json()
        assert snapshot["usage"]["sessions"][0]["current_context_tokens"] == 250
        assert snapshot["usage"]["activations"][0]["input_tokens"] == 123
        assert calls == [(OWNER, None, 100)]


def test_role_pages_refresh_current_execution_facts(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    with _login(app) as client:

        def analyst_facts():
            tree = client.get(f"/api/roles/tree?root={founder}").json()
            search = client.get("/api/roles/search?query=analyst").json()
            return [
                next(role for role in roles if role["employee_id"] == analyst)
                for roles in (tree["nodes"], search["roles"])
            ]

        assert all(role["employment"] == "active" for role in analyst_facts())
        runtime.owner.stop_role(OWNER, analyst, "pause-outside-console")
        assert all(role["employment"] == "paused" for role in analyst_facts())


def test_snapshot_keeps_status_and_role_facts_on_same_commit(tmp_path, monkeypatch):
    runtime, _, _, app = _system(tmp_path)
    runtime.start()
    actor = runtime.admit()
    runtime.mark_started(actor.activation_id)
    writer = Runtime(Store.scratch(runtime.store.path))
    original = runtime.status

    def status_then_finish():
        result = original()
        writer.finish(actor.activation_id)
        return result

    monkeypatch.setattr(runtime, "status", status_then_finish)
    with _login(app) as client:
        result = client.get("/api/snapshot").json()
    assert result["active"][0]["activation_id"] == actor.activation_id
    role = next(r for r in result["roles"] if r["employee_id"] == actor.employee_id)
    assert role["activation"]["state"] == "running"
    readiness = next(
        r for r in result["readiness"]["rows"] if r["employee_id"] == actor.employee_id
    )
    assert readiness["activity"] == "running"
    with writer.store.read() as db:
        assert writer.activation(db, actor.activation_id)["state"] == "completed"


def test_snapshot_reads_readiness_without_an_analysis_reader_snapshot(tmp_path, monkeypatch):
    runtime, _, _, app = _system(tmp_path)
    runtime.start()
    invocation = runtime.admit()
    runtime.mark_started(invocation.activation_id)
    runtime.finish(invocation.activation_id)

    def forbidden(*args, **kwargs):
        raise AssertionError("snapshot must not open an analysis reader snapshot")

    monkeypatch.setattr(AnalysisReader, "snapshot", forbidden)
    with _login(app) as client:
        response = client.get("/api/snapshot")
    assert response.status_code == 200, response.text
    assert len(response.json()["readiness"]["rows"]) == 2


@pytest.mark.slow
def test_snapshot_timing_with_50_roles_and_accumulated_history(tmp_path):
    runtime, founder, _, app = _system(tmp_path)
    with runtime.store.transaction() as db:
        config = runtime.store.config(db)
        config["accounts"] = {
            "codex-main": {"provider": "codex", "max_active": 2, "auth_file": "/missing"}
        }
        config["profiles"]["default"] = {
            "provider": "codex", "model": "test", "effort": "low", "accounts": ["codex-main"]
        }
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
    for index in range(48):
        runtime.lifecycle.hire(
            founder, f"worker-{index}", "Own a piece of the work.", "default",
            request_id=f"hire-{index}",
        )
    runtime.start()
    with runtime.store.read() as db:
        roles = [row[0] for row in db.execute("SELECT employee_id FROM roles")]
    assert len(roles) == 50
    for cycle in range(10):
        for employee_id in roles:
            runtime.owner.send_mail(
                OWNER, [employee_id], "Continue", request_id=f"wake-{cycle}-{employee_id}",
            )
            runtime.messaging.send(employee_id, [OWNER], [], "Report", request_id=f"report-{cycle}")
        for _ in roles:
            invocation = runtime.admit()
            assert invocation is not None
            runtime.mark_started(invocation.activation_id)
            runtime.finish(invocation.activation_id)
        for _ in range(10):
            incident = runtime.accounts.pause(OWNER, "profile", "default", "outage")["incident_id"]
            runtime.accounts.clear(OWNER, incident)
    with runtime.store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM activations").fetchone()[0] == 500
        assert db.execute(
            "SELECT COUNT(*) FROM execution_bindings WHERE account_id='codex-main'"
        ).fetchone()[0] == 50
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] >= 1000
        assert db.execute("SELECT COUNT(*) FROM execution_incidents").fetchone()[0] == 100

    with _login(app) as client:
        start = time.perf_counter()
        response = client.get("/api/snapshot")
        elapsed = time.perf_counter() - start
    assert response.status_code == 200, response.text
    assert len(response.json()["readiness"]["rows"]) == 50
    assert elapsed < 5  # Catch gross regressions, without a machine-specific microbenchmark limit.


@pytest.mark.parametrize(
    "endpoint,method",
    [
        ("/api/roles/tree", "org_tree"),
        ("/api/roles/search?query=analyst", "find_roles"),
        ("/api/roles/founder", "get_role"),
    ],
)
def test_console_discovery_and_enrichment_share_snapshot(tmp_path, monkeypatch, endpoint, method):
    runtime, _, _, app = _system(tmp_path)
    writer = Store.scratch(runtime.store.path)
    original = getattr(runtime.discovery, method)

    def read_then_change(*args, **kwargs):
        result = original(*args, **kwargs)
        with writer.transaction() as db:
            db.execute("UPDATE roles SET hold_reason='refusal'")
        return result

    monkeypatch.setattr(runtime.discovery, method, read_then_change)
    with _login(app) as client:
        response = client.get(endpoint)
        assert response.status_code == 200
        result = response.json()
    if method == "get_role":
        facts = [result["owner_facts"]]
    elif method == "org_tree":
        facts = [result["root"], *result["nodes"]]
    else:
        facts = result["roles"]
    assert facts
    assert all(r["hold_reason"] is None for r in facts)


def test_console_identifies_role_waiting_for_retry(tmp_path):
    runtime, founder, _, app = _system(tmp_path)
    with runtime.store.transaction() as db:
        db.execute("UPDATE roles SET retry_at=1234567890 WHERE employee_id=?", (founder,))
    with runtime.store.read() as db:
        before = list(db.iterdump())
    with _login(app) as client:
        held = client.get("/api/snapshot").json()["held"]
        assert held[0]["employee_id"] == founder
        assert held[0]["retry_at"] == 1234567890
    with runtime.store.read() as db:
        assert list(db.iterdump()) == before


def test_console_exposes_role_hiring_level_fields(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    with runtime.store.transaction() as db:
        config = json.loads(db.execute("SELECT config_json FROM firm").fetchone()[0])
        config["staffing"] = {"classes": {"high": "default"}}
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
        db.execute("UPDATE roles SET effort='xhigh' WHERE employee_id=?", (analyst,))
        db.execute(
            "INSERT INTO hire_levels(employee_id,state,reason,updated_at) VALUES(?,?,?,?)",
            (analyst, "routed", "owner routed to premium capacity", 0.0),
        )
    with _login(app) as client:
        roles = {r["employee_id"]: r for r in client.get("/api/snapshot").json()["roles"]}
        assert roles[analyst]["level"] == {
            "model_class": "high",
            "effort": "xhigh",
            "state": "routed",
            "reason": "owner routed to premium capacity",
        }
        assert roles[founder]["level"] == {
            "model_class": "high",
            "effort": None,
            "state": "configured",
            "reason": None,
        }


def test_console_counts_waiting_messages_independently_of_wakes_and_execution(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    runtime.start()
    activation = runtime.admit()
    assert activation.employee_id == founder
    runtime.mark_started(activation.activation_id)
    first = runtime.owner.send_mail(OWNER, [founder], "First", request_id="first")
    runtime.owner.send_mail(OWNER, [founder], "Second", request_id="second")

    def check(client, expected):
        roles = {role["employee_id"]: role for role in client.get("/api/snapshot").json()["roles"]}
        assert roles[founder]["pending_messages"] == expected
        assert roles[founder]["activation"]["state"] == "running"
        assert roles[analyst]["pending_messages"] == 0
        assert "queued_wakes" not in roles[founder]
        assert client.get("/api/roles/tree").json()["root"]["pending_messages"] == expected
        search = client.get("/api/roles/search?query=founder").json()
        assert search["roles"][0]["pending_messages"] == expected
        detail = client.get(f"/api/roles/{founder}").json()
        assert detail["owner_facts"]["pending_messages"] == expected

    with _login(app) as client:
        check(client, 2)
        runtime.messaging.read(founder, first["message_id"])
        check(client, 1)
    with runtime.store.read() as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM scheduling_opportunities WHERE employee_id=?", (founder,)
            ).fetchone()[0]
            == 1
        )


def test_console_exposes_effective_guidance_in_all_owner_enrichment_paths(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    runtime.owner.set_guidance(OWNER, analyst, "specialist-adviser", ["sales", "legal"], "set")
    expected = {
        "state": "owner",
        "scope": "specialist-adviser",
        "functions": ["legal", "sales"],
        "source": "owner",
        "reason": None,
    }
    with _login(app) as client:
        roles = {r["employee_id"]: r for r in client.get("/api/snapshot").json()["roles"]}
        assert roles[analyst]["guidance"] == expected
        assert roles[founder]["guidance"]["source"] == "org_chart"
        tree = client.get("/api/roles/tree").json()
        assert next(r for r in tree["nodes"] if r["employee_id"] == analyst)["guidance"] == expected
        search = client.get("/api/roles/search?query=founder").json()
        assert (
            next(r for r in search["roles"] if r["employee_id"] == analyst)["guidance"] == expected
        )
        detail = client.get(f"/api/roles/{analyst}?section=profile").json()
        assert detail["owner_facts"]["guidance"] == expected
    assert "guidance" not in runtime.lifecycle.get_role(analyst, analyst)


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_console_retains_poll_with_newer_empty_recorded_stream_without_durable_writes(
    tmp_path,
    monkeypatch,
    provider,
):
    from firm_runtime import console
    from firm_runtime.quota_observer import QuotaObserver

    class TestObserver(QuotaObserver):
        def __init__(self, accounts):
            super().__init__(
                accounts,
                fetchers={
                    provider: lambda _: SubscriptionPollResult(
                        "reading",
                        ({"window": "polled", "used_percent": 10, "resets_at": 4000},),
                    )
                },
                clock=lambda: 100,
            )

        def start(self):
            self.refresh()

    monkeypatch.setattr(console, "QuotaObserver", TestObserver)
    runtime, _, _, app = _system(tmp_path)
    runtime.owner.configure(
        OWNER,
        {
            "max_active": 1,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {
                "default": {
                    "provider": provider,
                    "model": "test",
                    "effort": "high",
                    "accounts": ["a"],
                }
            },
            "accounts": {"a": {"provider": provider, "auth_file": "/unused", "max_active": 1}},
        },
    )
    # The real durable boundary records unavailable telemetry as an explicit [].
    runtime.accounts.record_subscription("a", [])
    with runtime.store.read() as db:
        stream = runtime.accounts.subscription_reading(db, "a")
    with _login(app) as client:
        with runtime.store.read() as db:
            before = list(db.iterdump())
        quota = client.get("/api/snapshot").json()["accounts"]["accounts"][0]["subscription_quota"]
        with runtime.store.read() as db:
            assert list(db.iterdump()) == before
            assert runtime.accounts.subscription_reading(db, "a") == stream
    assert stream["windows"] == []
    assert quota["state"] == "stale"
    assert quota["windows"] == [
        {"window": "polled", "used_percent": 10, "resets_at": 4000, "expired": False}
    ]
    assert quota["polled"] is True
    assert quota["observed_at"] == quota["checked_at"] == 100
    assert quota["source"] == f"{provider.capitalize()} subscription usage"
    assert quota["unavailable_stream"] == {
        "source": f"{provider.capitalize()} role stream",
        "observed_at": stream["observed_at"],
    }
    assert quota["capability"] == {"stream": True, "poll": "reading"}
