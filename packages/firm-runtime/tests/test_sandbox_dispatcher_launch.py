"""Launching roles: the launch request, provider setup failures and provider outcomes."""

import json
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import dispatcher_test_support
import pytest
from dispatcher_test_support import dispatcher_runtime, host, launch
from runtime_test_support import (
    AGY_FIXTURES,
    AGY_QUOTA_SENTENCE,
    FakeProvider,
    agy_quota_stream,
    agy_stream,
    encode,
    provider_error,
)

from firm_runtime.errors import FirmError
from firm_runtime.provider_contract import ProviderResult, ProviderSetupError
from firm_runtime.sandbox_dispatcher import SandboxDispatcher, _offered_catalog
from firm_runtime.store import OWNER
from firm_runtime.workspaces import grants_for, sandbox_role_id, sandbox_run_id
from firm_sandbox import Config, Layout, Sandbox, SandboxUnavailable
from firm_sandbox.sandbox import TREE
from tools.test_support.linux_stand_in import SimulatedLinuxVM, simulated_sandbox
from tools.test_support.mac_stand_in import CAPTURE, SimulatedMacVM, simulated_firm

# The shared fixture, bound here so pytest collects it for this module.
system = dispatcher_test_support.system


def test_agy_missing_catalog_consumes_bounded_attempts_and_names_mcp_hold(system):
    runtime, box, provider = system
    provider.name = "agy"
    now = [runtime.store.clock()]
    runtime.store.clock = lambda: now[0]
    with host(system) as dispatcher:
        dispatcher.start()
        for attempt in range(1, 5):
            invocation = launch(dispatcher, runtime)
            box.complete(sandbox_run_id(invocation.activation_id))
            assert dispatcher.tick() == []
            with runtime.store.read() as db:
                result = runtime.activation(db, invocation.activation_id)
                role = runtime.store.role(db, invocation.employee_id)
            assert result["state"] == "failed"
            assert result["failure_category"] == "transient"
            assert result["failure"] == "provider: mcp_connection_unavailable"
            assert role["attempt_count"] == attempt
            if attempt < 4:
                assert role["retry_at"] > now[0]
                now[0] = role["retry_at"]
        assert role["hold_reason"] == "attempts_exhausted"
        with runtime.store.read() as db:
            notices = db.execute(
                "SELECT body FROM messages "
                "WHERE body LIKE 'Employee work requires manager action\n\n%'"
            ).fetchall()
        assert len(notices) == 1
        assert "Firm MCP connection" in notices[0][0]
        assert "firm route --fresh" in notices[0][0]


def test_agy_resume_requires_this_activations_catalog_receipt(system):
    runtime, box, provider = system
    provider.name = "agy"
    with host(system) as dispatcher:
        dispatcher.start()
        first = launch(dispatcher, runtime)
        runtime.record_mcp_catalog(first.token)
        box.complete(sandbox_run_id(first.activation_id))
        assert dispatcher.tick() == []
        with runtime.store.read() as db:
            assert runtime.activation(db, first.activation_id)["state"] == "completed"
        runtime.owner.send_mail(OWNER, [first.employee_id], "Continue", request_id="resume-catalog")
        second = launch(dispatcher, runtime)
        assert second.session_id == first.session_id
        box.complete(sandbox_run_id(second.activation_id))
        assert dispatcher.tick() == []
        with runtime.store.read() as db:
            assert runtime.activation(db, second.activation_id)["state"] == "failed"


def test_launch_handoff_shutdown_and_real_session_resume(system):
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        first = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.complete(run_id)
        dispatcher.tick()
        runtime.owner.send_mail(OWNER, ["founder"], "New work", request_id="mail")
        second = launch(dispatcher, runtime)
        assert provider.resumed == [None, "native-session"]
        assert second.session_id == first.session_id
        runtime.tools(second.token).handoff("Next task", "continue", "handoff")
        dispatcher.stop()
        second_run = list(box.invocations)[-1]
        box.complete(second_run)
        dispatcher.tick()
        assert runtime.status()["state"] == "stopped"
        assert not box.live
        assert dispatcher.tick() == []
        dispatcher.start()
        third = launch(dispatcher, runtime)
        assert third.session_id != second.session_id
        assert provider.resumed[-1] is None
        dispatcher.stop(force=True)
        dispatcher.tick()
        assert not box.live


@pytest.mark.parametrize("stop_cause", [None, "owner_stop"])
def test_a_resumed_run_naming_another_conversation_fails_only_itself(system, stop_cause):
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()
        first = launch(dispatcher, runtime)
        box.complete(sandbox_run_id(first.activation_id))
        dispatcher.tick()
        runtime.owner.send_mail(OWNER, ["founder"], "New work", request_id="mail")
        second = launch(dispatcher, runtime)
        assert provider.resumed == [None, "native-session"]
        # The role writes the log, so it can name any conversation it likes.
        box.complete(sandbox_run_id(second.activation_id), session="other-session")
        with runtime.store.transaction() as db:
            db.execute("UPDATE sandbox_runs SET stop_cause=? WHERE activation_id=?",
                       (stop_cause, second.activation_id))
        dispatcher.tick()
        with runtime.store.read() as db:
            result = runtime.activation(db, second.activation_id)
            role = runtime.store.role(db, second.employee_id)
        assert result["state"] == ("interrupted" if stop_cause else "failed")
        if not stop_cause:
            assert result["failure"] == "provider: invalid_output resume_id_mismatch"
        assert role["session_id"] != second.session_id
        dispatcher.stop(force=True)
        dispatcher.tick()


def test_role_launch_request_carries_catalog_and_llm_capabilities(system):
    runtime, box, provider = system
    with runtime.store.transaction() as db:
        config = runtime.store.config(db)
        config["llm"]["max_concurrent"] = 4
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
    with host(system) as dispatcher:
        dispatcher.start()
        call = launch(dispatcher, runtime)
        (request,) = provider.requests
        assert request.invocation is call
        assert request.role_id == sandbox_role_id(call.employee_id)
        assert request.run_id == sandbox_run_id(call.activation_id)
        assert request.mcp_url == "http://127.0.0.1:9000/mcp"
        assert request.provider_session_id is None
        expected = tuple(
            tool["name"]
            for tool in _offered_catalog(
                dispatcher._tool_catalog, {"mac": False, "github": False}
            )
        )
        assert request.offered_tools == expected
        assert "task" not in request.offered_tools
        assert "request_access" in request.offered_tools
        assert "create_repository" not in request.offered_tools
        assert not any(t.startswith(("mac_", "desktop_")) for t in request.offered_tools)
        assert call.context["capabilities"]["llm"] == []
        assert call.context["capabilities"]["llm_max_concurrent"] == 4


def test_provider_setup_failure_closes_admission_without_spending_attempt(system):
    runtime, box, provider = system
    provider.setup_error = "credential contents must never reach the owner error"
    with host(system) as dispatcher:
        dispatcher.start()
        with pytest.raises(FirmError, match="provider setup failed") as failure:
            dispatcher.tick()
        assert "credential contents" not in str(failure.value)
        assert runtime.status()["state"] == "draining"
        assert runtime.status()["active"] == []
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0

        assert dispatcher.tick() == []
        assert runtime.status()["state"] == "stopped"
        assert not box.live


def with_account(runtime):
    with runtime.store.transaction() as db:
        config = runtime.store.config(db)
        config["accounts"] = {
            "main": {"provider": "codex", "max_active": 1, "auth_file": "/missing/main"}
        }
        config["profiles"]["codex"] = {
            "provider": "codex", "model": "test", "effort": "low", "accounts": ["main"],
        }
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))


def auth_failure(code):
    error = provider_error("result_error", category="auth", code=code)
    return lambda *_: ProviderResult("native-1", False, None, error)


def activations(runtime):
    with runtime.store.read() as db:
        return [dict(r) for r in db.execute("SELECT * FROM activations ORDER BY rowid")]


def finish_run(dispatcher, box):
    box.complete(next(reversed(box.invocations)))
    assert dispatcher.tick() == []


def test_setup_auth_error_opens_an_account_incident_with_its_code_and_keeps_attempts(system):
    runtime, box, provider = system
    with_account(runtime)

    def refuse(*args, **kwargs):
        raise ProviderSetupError(
            category="auth", code="credential_refresh_rejected", message="refresh was rejected"
        )

    provider.build_spec = refuse
    with host(system) as dispatcher:
        dispatcher.start()
        assert dispatcher.tick() == []
        (incident,) = runtime.accounts.status()["incidents"]
        assert (incident["scope"], incident["dependency"]) == ("account", "main")
        assert incident["code"] == "credential_refresh_rejected"
        assert incident["repair"] == "sign_in"
        (activation,) = activations(runtime)
        assert activation["failure"] == "setup: credential_refresh_rejected"
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0
        assert dispatcher.tick() == [] and len(activations(runtime)) == 1


def test_cleared_auth_incident_lets_the_same_session_and_account_finish_the_work(system):
    runtime, box, provider = system
    with_account(runtime)
    provider.parse_result = auth_failure("invalid_api_key")
    with host(system) as dispatcher:
        dispatcher.start()
        first = launch(dispatcher, runtime)
        finish_run(dispatcher, box)
        (incident,) = runtime.accounts.status()["incidents"]
        assert incident["code"] == "invalid_api_key" and incident["dependency"] == "main"
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0
            account = runtime.accounts.binding(db, first.session_id)["account_id"]
        for _ in range(2):
            assert dispatcher.tick() == [] and len(activations(runtime)) == 1
        runtime.accounts.clear(OWNER, incident["incident_id"])
        provider.parse_result = lambda *_: ProviderResult(None, True, None, None)
        second = launch(dispatcher, runtime)
        assert second.session_id == first.session_id and provider.resumed[-1] == "native-1"
        with runtime.store.read() as db:
            assert runtime.accounts.binding(db, second.session_id)["account_id"] == account
        finish_run(dispatcher, box)
        states = [a["state"] for a in activations(runtime)]
        assert states[-1] == "completed"
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0
            rows = db.execute("SELECT resolved_by FROM execution_incidents").fetchall()
        assert [r["resolved_by"] for r in rows] == ["owner"]


def test_codex_refused_login_text_opens_an_auth_incident_and_keeps_attempts(system):
    from firm_runtime.codex_provider import parse_result

    runtime, box, provider = system
    with_account(runtime)
    logs = (
        Path(__file__).parent / "fixtures" / "codex_login_refused.jsonl"
    ).read_bytes()
    provider.parse_result = lambda *_: parse_result(logs, 1)
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        finish_run(dispatcher, box)
        (incident,) = runtime.accounts.status()["incidents"]
        assert incident["code"] == "unauthorized" and incident["dependency"] == "main"
        (activation,) = activations(runtime)
        assert activation["failure_category"] == "auth"
        assert activation["failure"] == "provider: turn_failed unauthorized"
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0
            notices = db.execute(
                "SELECT COUNT(*) FROM messages WHERE regarding_kind='incident' AND regarding_id=?",
                (incident["incident_id"],),
            ).fetchone()[0]
        assert notices >= 1


def test_a_still_broken_account_pauses_again_with_a_new_incident(system):
    runtime, box, provider = system
    with_account(runtime)
    provider.parse_result = auth_failure("invalid_api_key")
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        finish_run(dispatcher, box)
        (first,) = runtime.accounts.status()["incidents"]
        runtime.accounts.clear(OWNER, first["incident_id"])
        provider.parse_result = auth_failure("oauth_org_not_allowed")
        launch(dispatcher, runtime)
        finish_run(dispatcher, box)
        (second,) = runtime.accounts.status()["incidents"]
        assert second["incident_id"] != first["incident_id"]
        assert second["code"] == "oauth_org_not_allowed" and second["repair"] == "organization"
        count = len(activations(runtime))
        for _ in range(2):
            assert dispatcher.tick() == []
        assert len(activations(runtime)) == count == 2
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 0


def test_setup_failure_names_firm_errors_and_only_the_kind_of_others(system):
    # A Firm error is written for the owner, so it is repeated; anything else may
    # hold credential material and only its type is named.
    runtime, box, provider = system
    with host(system) as dispatcher:
        dispatcher.start()

        def fail(*args, **kwargs):
            raise FirmError("workspace provisioning failed: drive is unreachable")

        provider.build_spec = fail
        with pytest.raises(FirmError, match="drive is unreachable") as failure:
            dispatcher.tick()
        assert "provider setup failed (workspace provisioning failed" in str(failure.value)


def test_missing_execution_profile_uses_safe_setup_failure_path(system):
    runtime, box, _ = system
    dispatcher = SandboxDispatcher(runtime, box, {}, mcp_url="http://127.0.0.1:9000/mcp")
    with dispatcher:
        dispatcher.start()
        with pytest.raises(FirmError, match="provider setup failed"):
            dispatcher.tick()
        assert runtime.status()["state"] == "draining"
        assert runtime.status()["active"] == []
        dispatcher.tick()
        assert runtime.status()["state"] == "stopped"


@contextmanager
def real_system(tmp_path, monkeypatch, mac):
    """The dispatcher's ``system`` over the real sandbox and its stand-in VMs.

    ``mac`` is ``"none"`` (a firm without one), ``"image"`` (a booted firm whose
    ``[mac]`` names a two-station image) or ``"durable_vm"`` (a firm whose ``[mac]`` is
    gone but whose retained Mac VM is not).
    """
    runtime, provider = dispatcher_runtime(tmp_path), FakeProvider()
    if mac == "none":
        with simulated_sandbox(tmp_path / "vms", monkeypatch) as (box, _guest):
            yield runtime, box, provider
        return
    with simulated_firm(tmp_path / "vms", monkeypatch, stations=2) as firm:
        box = firm.box
        if mac == "durable_vm":
            box = Sandbox(
                Config(box.config.root),
                linux_vm_factory=lambda settings: SimulatedLinuxVM(settings, firm.linux),
                mac_vm_factory=lambda settings, image: SimulatedMacVM(settings, image, firm.mac),
            )
            assert box.config.mac_image is None and box.mac is not None
        box.mac_guest = firm.mac
        yield runtime, box, provider


def test_mac_lease_reaches_the_sandbox_by_role_id_and_the_relay_by_lease_id(
    tmp_path, monkeypatch
):
    """Captures land in the role's workspace through the sandbox's file server."""
    with real_system(tmp_path, monkeypatch, "image") as system:
        runtime, box, _ = system
        acquired, connected = [], []
        acquire, connect = box.mac_acquire, box.mac_connect

        def mac_acquire(role_id, activation_id, **options):
            acquired.append((role_id, activation_id))
            return acquire(role_id, activation_id, **options)

        def mac_connect(lease_id):
            connected.append(lease_id)
            return connect(lease_id)

        monkeypatch.setattr(box, "mac_acquire", mac_acquire)
        monkeypatch.setattr(box, "mac_connect", mac_connect)
        with host(system) as dispatcher:
            dispatcher.start()
            invocation = launch(dispatcher, runtime)
            role = sandbox_role_id(invocation.employee_id)
            granted = runtime.mac.acquire(invocation.token)
            station = granted["station"]
            assert granted["status"] == "granted" and granted["user"] == f"firmstation{station}"
            assert runtime.mac.call(invocation.token, "status")["ready"] is True
            assert acquired == [(role, invocation.activation_id)]
            assert role != invocation.employee_id
            (lease_id,) = connected
            assert box.mac_station(station)._lease.lease_id == lease_id
            # An application the lease opened, which the capture is named after.
            box.mac_guest.desktops[station].apps.append({"pid": 7, "name": "TextEdit"})
            captured = runtime.mac.call(invocation.token, "capture_window", pid=7, window_id=3)
            workspace = box.file_server.workspace_path(role)
            assert captured["drive_path"].startswith(workspace + "/captures/")
            assert captured["drive_path"].endswith("-textedit.png")
            drive = f"/Users/firmstation{station}/drive"
            assert captured["mac_path"] == f"{drive}/{captured['drive_path']}"
            saved = box.linux.guest.tree / TREE.lstrip("/") / captured["drive_path"]
            assert saved.read_bytes() == CAPTURE
            dispatcher.stop(force=True)
            dispatcher.tick()


def test_grants_separate_private_workspace_and_name_no_other_line(system):
    runtime, _, _ = system
    manager = runtime.lifecycle.hire("founder", "engineering", "Build", "codex", request_id="eng")
    peer = runtime.lifecycle.hire("founder", "finance", "Bill", "codex", request_id="fin")
    analyst = runtime.lifecycle.hire(
        manager["employee_id"], "api", "Build API", "codex", request_id="api"
    )
    grants = grants_for(runtime.store, analyst["employee_id"], Layout())
    assert grants.organization.address == "founder/engineering/api"
    assert grants.references["workspace"] == (
        "/home/firmrole/drive/org/founder/engineering/api/work"
    )
    assert peer["address"] not in str(grants.references)
    assert grants.references["private"] == Layout().private


@pytest.mark.parametrize("configured", [False, True])
def test_launch_adds_github_helper_and_identity_only_with_github(system, monkeypatch, configured):
    from firm_runtime import github_app

    runtime, box, provider = system
    if configured:
        monkeypatch.setattr(
            github_app,
            "connect",
            lambda settings: {
                "app_id": 1,
                "organization": "firmery",
                "installation_id": 42,
                "bot_login": "firmery-roles[bot]",
                "bot_user_id": 777,
            },
        )
        with runtime.store.read() as db:
            config = runtime.store.config(db)
        runtime.owner.configure(
            OWNER,
            {**config, "github": {"organization": "firmery"}},
        )
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
    spec = box.specs[sandbox_run_id(invocation.activation_id)]
    assert ("github-credential" in spec.secrets) is configured
    assert invocation.context["capabilities"]["github"] is configured
    offered = provider.requests[-1].offered_tools
    assert ("create_repository" in offered) is configured
    assert "request_access" in offered
    provenance_path = (
        runtime.store.path.parent
        / "inputs/activations"
        / invocation.activation_id
        / "provenance.json"
    )
    provenance = json.loads(provenance_path.read_text())
    assert tuple(t["name"] for t in provenance["offered_role_tools"]) == offered
    if configured:
        assert spec.env["FIRM_GITHUB_URL"] == "http://127.0.0.1:9000/github/token"
        assert spec.env["GIT_AUTHOR_NAME"] == spec.env["GIT_COMMITTER_NAME"] == "founder"
        assert spec.env["GIT_COMMITTER_EMAIL"] == "777+firmery-roles[bot]@users.noreply.github.com"
    else:
        assert not {"FIRM_GITHUB_URL", "GIT_AUTHOR_NAME"} & set(spec.env)


@pytest.mark.parametrize("mac_source", ["none", "image", "durable_vm"])
def test_launch_describes_the_mac_available_to_the_sandbox(tmp_path, monkeypatch, mac_source):
    configured = mac_source != "none"
    with real_system(tmp_path, monkeypatch, mac_source) as system, host(system) as dispatcher:
        runtime, _, provider = system
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        dispatcher.stop(force=True)
        dispatcher.tick()
    assert invocation.context["capabilities"]["mac"] is configured
    offered = provider.requests[-1].offered_tools
    assert ("mac_acquire" in offered) is configured
    assert ("desktop_capture" in offered) is configured
    assert any(t.startswith(("mac_", "desktop_")) for t in offered) is configured


def test_malformed_codex_message_finishes_as_safe_failure(system, monkeypatch):
    from firm_runtime.codex_provider import parse_result

    runtime, box, provider = system
    monkeypatch.setattr(provider, "parse_result", parse_result)
    with host(system) as dispatcher:
        dispatcher.start()
        actor = launch(dispatcher, runtime)
        run_id = next(iter(box.invocations))
        box.complete(run_id)
        box.invocations[run_id][2] = "\n".join(
            json.dumps(event)
            for event in [
                {"type": "thread.started", "thread_id": str(uuid4())},
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": {"private": "secret"}},
                },
                {"type": "turn.completed"},
            ]
        ).encode()
        dispatcher.tick()
        with runtime.store.read() as db:
            result = runtime.activation(db, actor.activation_id)
        assert result["state"] == "failed"
        assert result["failure"] == "provider: invalid_output"


def test_provider_yield_uses_retained_interruption_path(system):
    from firm_runtime.agy_provider import parse_result

    runtime, box, provider = system
    events = agy_stream()
    events[-1]["result"]["finished_reason"] = "print_timeout"
    provider.parse_result = lambda *_: parse_result(encode(events), 0)
    with host(system) as dispatcher:
        dispatcher.start()
        invocation = launch(dispatcher, runtime)
        run = next(iter(box.invocations))
        box.complete(run)
        dispatcher.tick()
        with runtime.store.read() as db:
            activation = runtime.activation(db, invocation.activation_id)
            assert activation["state"] == "interrupted"
            assert activation["failure_category"] == "transient"
            assert runtime.store.role(db, "founder")["attempt_count"] <= 1


def test_agy_model_quota_refusal_pauses_the_profile_until_the_stated_reset(system, monkeypatch):
    from firm_runtime.agy_provider import parse_result

    runtime, box, provider = system
    with_account(runtime)
    clock = [runtime.store.clock()]
    monkeypatch.setattr(runtime.store, "clock", lambda: clock[0])
    logs = encode(agy_quota_stream())
    provider.parse_result = lambda *_: parse_result(logs, 0)
    started = clock[0]
    with host(system) as dispatcher:
        dispatcher.start()
        launch(dispatcher, runtime)
        finish_run(dispatcher, box)
        (incident,) = runtime.accounts.status()["incidents"]
        assert (incident["scope"], incident["dependency"], incident["kind"]) == (
            "profile",
            "codex",
            "quota",
        )
        assert incident["code"] == "model_quota_reached"
        assert incident["until_at"] == started + 381717
        with runtime.store.read() as db:
            role = runtime.store.role(db, "founder")
        assert role["hold_reason"] is None and role["attempt_count"] == 0
        count = len(activations(runtime))
        clock[0] = started + 381716
        for _ in range(2):
            assert dispatcher.tick() == []
        assert len(activations(runtime)) == count
        assert len(runtime.accounts.status()["incidents"]) == 1
        clock[0] = started + 381717
        provider.parse_result = lambda *_: ProviderResult(None, True, None, None)
        launch(dispatcher, runtime)
        assert len(activations(runtime)) == count + 1
        assert runtime.accounts.status()["incidents"] == []


def test_agy_model_quota_refused_again_after_its_reset_pauses_again_at_no_cost(
    system, monkeypatch
):
    from firm_runtime.agy_provider import parse_result

    runtime, box, provider = system
    with_account(runtime)
    clock = [runtime.store.clock()]
    monkeypatch.setattr(runtime.store, "clock", lambda: clock[0])
    logs = encode(agy_quota_stream(AGY_QUOTA_SENTENCE.format(wait="5m0s")))
    provider.parse_result = lambda *_: parse_result(logs, 0)
    seen = []
    with host(system) as dispatcher:
        dispatcher.start()
        for _ in range(3):
            # A reset permits one more attempt, not a guaranteed allowance: each refusal
            # is a new timed pause until the reset it states, and costs the role nothing.
            launch(dispatcher, runtime)
            finish_run(dispatcher, box)
            (incident,) = runtime.accounts.status()["incidents"]
            assert (incident["scope"], incident["kind"]) == ("profile", "quota")
            assert incident["until_at"] == clock[0] + 300
            seen.append(incident["incident_id"])
            with runtime.store.read() as db:
                role = runtime.store.role(db, "founder")
            assert role["hold_reason"] is None and role["attempt_count"] == 0
            clock[0] = incident["until_at"]
    assert len(set(seen)) == 3


def test_poisoned_agy_result_error_discards_session_for_fresh_retry(system, monkeypatch):
    from firm_runtime.agy_provider import parse_result
    from firm_runtime.provider_contract import ProviderResult

    runtime, box, provider = system
    clock = [runtime.store.clock()]
    monkeypatch.setattr(runtime.store, "clock", lambda: clock[0])
    fixture = json.loads((AGY_FIXTURES / "captured_expiry_resume_stale_error.json").read_text())
    logs = encode(fixture["events"])
    parsed = parse_result(logs, 0)
    assert not parsed.success and not parsed.interrupted
    assert parsed.provider_session_id and parsed.error.category == "unknown"
    provider.name = "agy"
    provider.parse_result = lambda *_: parse_result(logs, 0)
    sessions = []
    with host(system) as dispatcher:
        dispatcher.start()
        for attempt in range(2):
            invocation = launch(dispatcher, runtime)
            sessions.append(invocation.session_id)
            run = next(reversed(box.invocations))
            if attempt == 1:
                with runtime.store.transaction() as db:
                    db.execute(
                        "UPDATE activations SET mcp_catalog_listed_at=? WHERE activation_id=?",
                        (clock[0], invocation.activation_id),
                    )
                provider.parse_result = lambda *_: ProviderResult(
                    parsed.provider_session_id, True, "recovered", None
                )
            box.complete(run)
            assert dispatcher.tick() == []
            with runtime.store.read() as db:
                activation = runtime.activation(db, invocation.activation_id)
                role = runtime.store.role(db, "founder")
                if attempt == 0:
                    assert activation["state"] == "failed"
                    assert role["attempt_count"] == 1
                    assert role["session_id"] is None
                    assert role["hold_reason"] is None
                    clock[0] = role["retry_at"]
                else:
                    assert activation["state"] == "completed"
                    assert role["attempt_count"] == 0
                    assert role["hold_reason"] is None
        assert len(set(sessions)) == 2
        assert provider.resumed == [None, None]
        assert dispatcher.tick() == []
        assert runtime.accounts.status()["incidents"] == []


def test_a_failed_launch_record_on_a_managed_role_holds_no_shared_dependency(
    system, monkeypatch, caplog
):
    from firm_runtime import sandbox_dispatcher

    runtime, box, _ = system
    with_account(runtime)

    def full_disk(*args, **kwargs):
        raise OSError("No space left on device: /secret/path")

    monkeypatch.setattr(sandbox_dispatcher, "record_inputs", full_disk)
    with host(system) as dispatcher:
        dispatcher.start()
        assert dispatcher.tick() == []
        assert runtime.accounts.status()["incidents"] == []
        assert runtime.status()["state"] == "running"
        (activation,) = activations(runtime)
        assert (activation["state"], activation["failure_category"]) == (
            "interrupted", "transient",
        )
        with runtime.store.read() as db:
            assert runtime.store.role(db, "founder")["attempt_count"] == 1
    assert "OSError" in caplog.text and "/secret/path" not in caplog.text


def test_failed_launch_calls_are_logged_and_reconciled_once_per_tick(system, caplog):
    runtime, box, _ = system
    runtime.lifecycle.hire("founder", "analyst", "Work", request_id="analyst")
    box.start_error_after_create = True
    with host(system) as dispatcher:
        dispatcher.start()
        launched = dispatcher.tick()
        assert len(launched) == 2
        for future in dispatcher._launches.values():
            with pytest.raises(SandboxUnavailable):
                future.result(timeout=2)
        calls = []
        reconcile = dispatcher.reconcile
        dispatcher.reconcile = lambda: calls.append(1) or reconcile()
        dispatcher.tick()
        assert calls == [1]
        assert caplog.text.count("Sandbox launch call for") == 2
        assert len(runtime.status()["active"]) == 2
        dispatcher.stop(force=True)
        dispatcher.tick()
