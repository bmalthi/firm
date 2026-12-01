"""Offline integrated AGY acceptance routing, projection, and resume evidence."""

import asyncio
import json
import re
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from firm_runtime.runtime import Runtime
from firm_runtime.store import Store
from firm_sandbox import Config, RunSpec
from firm_sandbox.firm_paths import FirmDirectory
from tools.acceptance import llm_cli, provider, summary
from tools.acceptance.provider_checks import acceptance_common as common

AUTH_PATH = "/PRIVATE/AGY-PROFILE/home/.gemini/antigravity-cli/antigravity-oauth-token"

ACCEPTANCE = Path(__file__).resolve().parents[1] / "acceptance"


def access_document():
    # Synthetic only: never load the authenticated profile in offline tests.
    return {"auth_method": "oauth-personal", "token": {
        "access_token": "synthetic-access-do-not-record", "token_type": "Bearer",
        "expiry": "2099-01-01T00:00:00Z", "refresh_token": "", "expires_in": 3600,
    }}


def launch_spec(**kwargs):
    return RunSpec("role", ("guest-python", "launcher"), run_id="run-one", env={
        "FIRM_AGY_MODE": "tool_free", "FIRM_AGY_ARGV": json.dumps([
            "/usr/local/bin/agy", "--print=", "--model", "gemini-4-hydrogen-high",
        ]),
    }, secrets={"provider-auth": json.dumps(access_document()).encode()}, **kwargs)


def native_stream(*, model="gemini-4-hydrogen-high", native_id="synthetic-native-id",
                  tools=(), reason=None):
    events = [{"event": "init", "conversation_id": native_id,
               "init": {"model": model, "tools": list(tools)}}]
    for index, name in enumerate(tools):
        events.append({"event": "step_update", "step_update": {
            "conversation_id": native_id, "step_index": index, "step_type": "tool",
            "state": "DONE", "tool_name": name, "arguments": "synthetic-secret-arguments",
        }})
    events.append({"event": "result", "result": {
        "conversation_id": native_id, "status": "SUCCESS", "finished_reason": reason,
        "response": "synthetic-secret-response", "usage": {"input_tokens": 8, "output_tokens": 2},
    }})
    return b"".join((json.dumps(event) + "\n").encode() for event in events)


@pytest.mark.parametrize("module", [provider, summary, llm_cli])
def test_cli_selects_agy_explicitly(module):
    args = ["--root", "/tmp/synthetic-firm", "--evidence", "/tmp/synthetic-evidence",
            "--provider-config", "/tmp/synthetic.toml", "--profile", "agy", "--provider", "agy"]
    assert module.argument_parser().parse_args(args).provider == "agy"
    if module is provider:
        assert module.argument_parser().parse_args([*args, "--resume"]).resume
        assert module.argument_parser().parse_args([*args, "--catalog-only"]).catalog_only
    with pytest.raises(SystemExit):
        module.argument_parser().parse_args([*args[:-1], "unknown"])


def config():
    return {"max_active": 2, "staffing": False, "founder_profile": "agy",
            "profiles": {"agy": {"provider": "agy", "model": "gemini-4-hydrogen",
                                 "effort": "medium", "accounts": ["dedicated"]}},
            "accounts": {"dedicated": {"provider": "agy", "max_active": 2,
                                       "auth_file": AUTH_PATH}}}


def test_selected_profile_is_copy_free_and_rejects_normal_home_or_billing(tmp_path):
    from firm_runtime.agy_auth import prepare_profile

    auth = tmp_path / "profile/home/.gemini/antigravity-cli/antigravity-oauth-token"
    prepare_profile(auth)
    source = config()
    source["accounts"]["dedicated"]["auth_file"] = str(auth)
    profile, accounts = common.selected_profile(source, "agy", "agy")
    assert profile["provider"] == "agy"
    assert accounts["dedicated"]["auth_file"] == str(auth)
    with pytest.raises(ValueError, match="select --provider"):
        common.selected_profile(source, "agy", "claude")
    source["accounts"]["dedicated"]["auth_file"] = "~/.gemini/antigravity-oauth-token"
    with pytest.raises(ValueError, match="dedicated profile"):
        common.selected_profile(source, "agy")
    source = config()
    source["profiles"]["agy"]["provider"] = "unknown"
    with pytest.raises(ValueError, match="Unsupported"):
        common.selected_profile(source, "agy")


@pytest.mark.parametrize("change", ["none", "refresh", "email", "nested_email", "unknown",
                                    "missing_access", "bad_type", "bad_lifetime"])
def test_projection_evidence_checks_staged_bytes_without_reprojecting(change):
    document = access_document()
    if change == "refresh":
        document["token"]["refresh_token"] = "synthetic-refresh-do-not-record"
    elif change == "email":
        document["email"] = "synthetic-owner@example.invalid"
    elif change == "nested_email":
        document["token"]["email"] = "synthetic-owner@example.invalid"
    elif change == "unknown":
        document["extra"] = "synthetic-private-field"
    elif change == "missing_access":
        document["token"].pop("access_token")
    elif change == "bad_type":
        document["token"]["access_token"] = 1
    elif change == "bad_lifetime":
        document["token"]["expires_in"] = True
    evidence = common.agy_projection_evidence(json.dumps(document))
    assert evidence["passed"] is (change == "none")
    assert evidence["kind"] == "agy-access"
    assert "synthetic-" not in json.dumps(evidence)


@pytest.mark.parametrize("raw", [b"not-json", b"[]", b'{"token":{},"token":{}}', b"\xff"])
def test_projection_malformed_input_has_only_safe_failure(raw):
    assert common.agy_projection_evidence(raw) == {
        "kind": "agy-access", "access_only": False, "no_refresh_token": False,
        "no_email": False, "passed": False,
    }


def test_launch_receipt_checks_actual_model_and_projection(tmp_path):
    calls = []
    box = SimpleNamespace(start=lambda spec: calls.append(spec))
    launches = common.capture_agy_launches(box, tmp_path)
    spec = launch_spec()
    box.start(spec)
    evidence = launches[spec.run_id]
    assert evidence["passed"] and evidence["native_model"] == "gemini-4-hydrogen-high"
    assert evidence["route"] == "native-subscription"
    assert evidence["quota"] == evidence["context"] == "unavailable"
    assert "synthetic-access" not in (tmp_path / "run-one.launch.json").read_text()
    spec.secrets["provider-auth"] = b'{"refresh_token":"synthetic-private-field"}'
    with pytest.raises(ValueError, match="access projection"):
        box.start(spec)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "model",
    [
        "gemini-4-neon-high",
        "gemini-4-carbon-high",
        "gemini-4-argon-high",
        "gemini-4-hydrogen-medium",
        "gemini-4-argon-medium",
    ],
)
def test_native_model_and_resume_evidence_omit_payloads(model):
    logs = native_stream(model=model, tools=("mcp_firm_peek",))
    evidence = common.agy_output_evidence(
        logs, expected_model=model, expected_id="synthetic-native-id")
    assert evidence["success"] and evidence["model_matches"] and evidence["conversation_matches"]
    assert evidence["firm_tool_seen"] and evidence["tool_steps"] == 1
    assert evidence["native_cumulative_usage"]["input_tokens"] == 8
    assert "synthetic-" not in json.dumps(evidence)
    assert common.native_id_from_output(logs) == "synthetic-native-id"


@pytest.mark.parametrize("failure", ["wrong_id", "wrong_model", "timeout", "missing_result",
                                     "nonzero_exit", "unknown_model"])
def test_output_cannot_claim_wrong_route_resume_or_terminal(failure):
    logs = native_stream(
        reason="print_timeout" if failure == "timeout" else None,
        model="synthetic-secret-model" if failure == "unknown_model" else "gemini-4-hydrogen-high")
    if failure == "missing_result":
        logs = logs.splitlines(keepends=True)[0]
    evidence = common.agy_output_evidence(
        logs, expected_model="gemini-4-argon-high" if failure == "wrong_model"
        else "gemini-4-hydrogen-high", expected_id="different" if failure == "wrong_id" else None,
        exit_code=1 if failure == "nonzero_exit" else 0)
    assert not (evidence["success"] and evidence["model_matches"])
    assert "synthetic-" not in json.dumps(evidence)


def test_resume_wakes_existing_session_without_fresh_route(tmp_path):
    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3"))
    founder = runtime.lifecycle.initialize(
        "vm-provider-live", provider.MANDATE, config())["founder"]
    with runtime.store.transaction() as db:
        db.execute("UPDATE roles SET session_id=? WHERE employee_id=?",
                   ("synthetic-session", founder["employee_id"]))
        db.execute("INSERT INTO provider_sessions VALUES(?,?,?)",
                   ("synthetic-session", "agy", "synthetic-native-id"))
    assert provider.wake_retained_session(runtime, founder, "agy") == (
        "synthetic-session", "synthetic-native-id")
    with runtime.store.read() as db:
        assert runtime.store.role(db, founder["employee_id"])["session_id"] == "synthetic-session"
    with pytest.raises(ValueError, match="original profile"):
        provider.wake_retained_session(runtime, founder, "different")


def test_resume_requires_retained_native_state(tmp_path):
    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3"))
    founder = runtime.lifecycle.initialize(
        "vm-provider-live", provider.MANDATE, config())["founder"]
    with pytest.raises(ValueError, match="retained native session"):
        provider.wake_retained_session(runtime, founder, "agy")


def test_agy_completed_turn_without_handoff_retains_resumable_session(tmp_path):
    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3"))
    founder = runtime.lifecycle.initialize(
        "vm-provider-live", provider.AGY_MANDATE, config())["founder"]
    runtime.start()
    invocation = runtime.admit()
    runtime.mark_started(invocation.activation_id)
    with runtime.store.transaction() as db:
        db.execute("INSERT INTO provider_sessions VALUES(?,?,?)",
                   (invocation.session_id, "agy", "synthetic-native-id"))
    runtime.finish(invocation.activation_id, "completed")
    assert provider.wake_retained_session(runtime, founder, "agy") == (
        invocation.session_id, "synthetic-native-id")
    resumed = runtime.admit()
    assert resumed.session_id == invocation.session_id


def test_server_peek_receipt_requires_valid_activation_and_omits_contents(tmp_path):
    from firm_runtime.errors import FirmError

    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3"))
    runtime.lifecycle.initialize("vm-provider-live", provider.AGY_MANDATE, config())
    receipts = provider.capture_server_peek(runtime, tmp_path)
    runtime.start()
    invocation = runtime.admit()
    runtime.mark_started(invocation.activation_id)
    with pytest.raises(FirmError):
        runtime.tools("invalid-synthetic-token").peek()
    assert not receipts and not (tmp_path / "server-tools.json").exists()
    runtime.tools(invocation.token).peek()
    assert receipts == [{"tool": "peek", "activation_validated": True}]
    assert json.loads((tmp_path / "server-tools.json").read_text()) == receipts


def test_server_catalog_receipt_requires_live_bearer_and_omits_credentials(tmp_path, monkeypatch):
    from firm_runtime.errors import FirmError

    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3"))
    runtime.lifecycle.initialize("vm-provider-live", provider.AGY_CATALOG_MANDATE, config())
    runtime.start()
    invocation = runtime.admit()
    runtime.mark_started(invocation.activation_id)
    server_class, receipts = provider.catalog_server(runtime, tmp_path)
    server = server_class("catalog-proof")
    monkeypatch.setattr(provider.mcp_http, "_request_token", lambda: "invalid-synthetic-token")
    with pytest.raises(FirmError):
        asyncio.run(server.list_tools())
    assert not receipts
    monkeypatch.setattr(provider.mcp_http, "_request_token", lambda: invocation.token)
    asyncio.run(server.list_tools())
    assert receipts == [{"method": "tools/list", "activation_id": invocation.activation_id,
                         "tool_count": 0, "activation_validated": True}]
    assert invocation.token not in (tmp_path / "server-catalog.json").read_text()


@pytest.mark.parametrize("name", ["codex", "claude"])
def test_non_agy_resume_preserves_existing_fresh_route(name):
    calls = []
    runtime = SimpleNamespace(owner=SimpleNamespace(route=lambda *args: calls.append(args)))
    assert provider.prepare_resume(runtime, {"employee_id": "founder"}, "profile", name) == (
        None, None)
    assert len(calls) == 1 and calls[0][:3] == ("owner", "founder", "profile")


def test_agy_resume_uses_retained_session_path(monkeypatch):
    calls = []
    monkeypatch.setattr(provider, "wake_retained_session",
                        lambda *args: calls.append(args) or ("session", "native"))
    runtime, founder = object(), {"employee_id": "founder"}
    assert provider.prepare_resume(runtime, founder, "profile", "agy") == ("session", "native")
    assert calls == [(runtime, founder, "profile")]


@pytest.mark.parametrize("marker_id", ["synthetic-native-id", "wrong-native-id"])
def test_resume_evidence_validates_launcher_marker(marker_id):
    marker = json.dumps({"type": "firm.agy_expected_session", "conversation_id": marker_id})
    evidence = common.agy_output_evidence(
        marker.encode() + b"\n" + native_stream(), expected_id="synthetic-native-id",
        expected_model="gemini-4-hydrogen-high")
    assert evidence["success"] is (marker_id == "synthetic-native-id")
    assert "synthetic-" not in json.dumps(evidence)


def test_readme_configuration_recipe_matches_runtime_schema(tmp_path, monkeypatch):
    from firm_runtime.agy_auth import prepare_profile

    auth = tmp_path / "profile/home/.gemini/antigravity-cli/antigravity-oauth-token"
    prepare_profile(auth)
    from firm_runtime.lifecycle import validate_config

    recipe = (ACCEPTANCE / "providers.md").read_text().split(
        "## Experimental AGY integrated acceptance", 1)[1]
    firm, sandbox = re.findall(r"```toml\n(.*?)```", recipe, re.S)[:2]
    configured = validate_config(tomllib.loads(firm))
    configured["accounts"]["agy-dedicated"]["auth_file"] = str(auth)
    profile, accounts = common.selected_profile(configured, "agy", "agy")
    assert profile["effort"] == "medium"
    assert accounts["agy-dedicated"]["max_active"] == 2
    assert configured["summary"]["agy"]["effort"] == "medium"
    assert configured["llm"]["agy"]["effort"] == "high"
    directory = FirmDirectory(tmp_path)
    directory.config.write_text(sandbox)
    assert Config.load(directory).mac_image is None


def test_provider_capture_preserves_incremental_log_api(tmp_path):
    logs = native_stream()
    run = SimpleNamespace(run_id="run-one")
    calls = []

    def read(run, *, offset=0, until=None):
        calls.append((offset, until))
        return logs[offset:until]

    box = SimpleNamespace(logs=read)
    outputs = provider.capture_provider_logs(
        box, tmp_path, "agy", {run.run_id: {"native_model": "gemini-4-hydrogen-high"}})
    midpoint = len(logs) // 2
    assert box.logs(run, offset=0, until=midpoint) == logs[:midpoint]
    assert not outputs[run.run_id][0]["success"]
    assert box.logs(run, offset=midpoint, until=len(logs)) == logs[midpoint:]
    assert outputs[run.run_id][0]["success"]
    assert calls == [(0, midpoint), (midpoint, len(logs))]
    saved = (tmp_path / "run-one.output.json").read_text()
    assert "synthetic-" not in saved and not list(tmp_path.glob("*.log"))


@pytest.fixture
def entry_point(tmp_path, monkeypatch, umask):
    """Run a check's main offline: no sandbox, and its umask restored afterwards."""
    stops = []

    def down(force=False):
        stops.append(force)

    box = SimpleNamespace(
        file_server=SimpleNamespace(database_identity=lambda: None),
        start=lambda spec: pytest.fail("a run was started"),
        follow=lambda run: iter(()), configure_runtime=lambda port: None,
        down=down, state=lambda: "stopped",
    )

    def run(module, profile, source):
        (tmp_path / "providers.toml").write_text(source)
        monkeypatch.setattr(module, "Sandbox", lambda config: box)
        monkeypatch.setattr(Config, "load", lambda path: None)
        (tmp_path / "firm").mkdir(mode=0o700, exist_ok=True)
        monkeypatch.setattr(sys, "argv", [
            "check", "--root", str(tmp_path / "firm"), "--evidence", str(tmp_path / "evidence"),
            "--provider-config", str(tmp_path / "providers.toml"), "--profile", profile,
        ])
        module.main()

    run.box, run.stops = box, stops
    return run


CODEX_SOURCE = (
    '[profiles.codex]\nprovider = "codex"\nmodel = "gpt-6.1-terra"\neffort = "medium"\n'
    'accounts = ["personal"]\n'
    '[accounts.personal]\nprovider = "codex"\nmax_active = 2\nauth_file = "{auth}"\n'
)
LLM_SOURCE = '[llm.codex]\nmodel = "gpt-6.1-terra"\neffort = "high"\n'


def codex_login(tmp_path):
    """A synthetic Codex login the runtime's own credential check accepts."""
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"OPENAI_API_KEY": "synthetic-key"}))
    auth.chmod(0o600)
    return auth


CHECKS = [provider, summary, llm_cli]
IDS = ["provider", "summary", "llm_cli"]


@pytest.mark.parametrize("module", CHECKS, ids=IDS)
def test_an_unusable_login_is_refused_before_any_evidence_exists(tmp_path, entry_point, module):
    source = CODEX_SOURCE.format(auth=tmp_path / "missing.json") + LLM_SOURCE
    with pytest.raises(SystemExit, match="Provider preflight failed"):
        entry_point(module, "codex", source)
    assert not (tmp_path / "evidence").exists()  # The same command can be retried.


@pytest.mark.parametrize("module", CHECKS, ids=IDS)
def test_any_provider_preflight_failure_is_refused_before_any_evidence_exists(
        tmp_path, entry_point, monkeypatch, module):
    """The runtime's own preflight decides, not a copy of part of it."""
    from firm_runtime.providers import Providers

    failure = {"scope": "profile", "dependency": "codex", "code": "synthetic_refusal"}
    monkeypatch.setattr(Providers, "preflight",
                        lambda self: {"checked_accounts": [], "failures": [failure]})
    source = CODEX_SOURCE.format(auth=codex_login(tmp_path)) + LLM_SOURCE
    with pytest.raises(SystemExit, match="synthetic_refusal"):
        entry_point(module, "codex", source)
    assert not (tmp_path / "evidence").exists()


class Dispatcher:
    """The dispatcher at the check's boundary: each tick completes the founder's period."""

    interrupt_on_exit = False

    def __init__(self, runtime, *args, **kwargs):
        self.runtime = runtime

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.interrupt_on_exit:
            raise KeyboardInterrupt  # Ctrl-C while the dispatcher stops
        return False

    def start(self):
        pass

    def tick(self):
        with self.runtime.store.transaction() as db:
            db.execute(
                "INSERT OR IGNORE INTO activations(activation_id,employee_id,session_id,"
                "state,wake_snapshot,context_json,created_at) "
                "SELECT 'a1',employee_id,'s1','completed','[]','{}',0 FROM roles "
                "WHERE employee_id!='owner'"
            )


class Server:
    port = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def interrupted_shutdown(entry_point):
    def down(force=False):
        entry_point.stops.append(force)
        raise KeyboardInterrupt  # Ctrl-C while the VMs stop

    entry_point.box.down = down


@pytest.mark.parametrize("phase", ["dispatcher stop", "VM shutdown"])
def test_llm_cli_verdict_fails_when_shutdown_is_interrupted(
        tmp_path, entry_point, monkeypatch, phase):
    monkeypatch.setattr(Dispatcher, "interrupt_on_exit", phase == "dispatcher stop")
    if phase == "VM shutdown":
        interrupted_shutdown(entry_point)
    monkeypatch.setattr(llm_cli, "SandboxDispatcher", Dispatcher)
    monkeypatch.setattr(llm_cli, "LocalServer", lambda app: Server())
    monkeypatch.setattr(llm_cli, "sanitize_evidence", lambda *args: {"passed": True})
    monkeypatch.setattr(llm_cli.probe, "drain", lambda runtime, dispatcher: None)
    source = CODEX_SOURCE.format(auth=codex_login(tmp_path)) + LLM_SOURCE
    with pytest.raises(KeyboardInterrupt):
        entry_point(llm_cli, "codex", source)
    assert json.loads((tmp_path / "evidence" / "result.json").read_text())["passed"] is False
    assert entry_point.stops == [True]  # The VMs are stopped whatever came before.


@pytest.mark.parametrize("interrupted", [False, True])
def test_provider_verdict_passes_only_after_the_vms_stopped(
        tmp_path, entry_point, monkeypatch, interrupted):
    logs = {"check": b"VM_PROVIDER_OK\n"}
    entry_point.box.start = lambda spec: SimpleNamespace(run_id="check")
    entry_point.box.wait = lambda run, timeout: {"exit_code": 0}
    entry_point.box.logs = lambda run, *, offset=0, until=None: logs[run.run_id][offset:until]
    if interrupted:
        interrupted_shutdown(entry_point)
    monkeypatch.setattr(provider, "SandboxDispatcher", Dispatcher)
    monkeypatch.setattr(provider, "LocalServer", lambda app: Server())
    monkeypatch.setattr(provider.probe, "drain", lambda runtime, dispatcher: None)
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            entry_point(provider, "codex", CODEX_SOURCE.format(auth=codex_login(tmp_path)))
    else:
        entry_point(provider, "codex", CODEX_SOURCE.format(auth=codex_login(tmp_path)))
    result = json.loads((tmp_path / "evidence" / "result.json").read_text())
    assert result["artifact"] == "VM_PROVIDER_OK" and entry_point.stops == [True]
    assert result["passed"] is not interrupted


def test_recall_nonce_is_only_seeded_in_fresh_role_input():
    calls = []
    box = SimpleNamespace(start=lambda spec: calls.append(spec))
    provider.seed_recall_nonce(box, "synthetic-recall-nonce")
    original = RunSpec("role", ("agy",), env={"FIRM_AGY_MODE": "role"},
                       stdin=b'{"event":"user","message":{"content":"original"}}')
    box.start(original)
    assert "synthetic-recall-nonce" in json.loads(calls[0].stdin)["message"]["content"]
    assert "synthetic-recall-nonce" not in original.stdin.decode()
    assert "synthetic-recall-nonce" not in provider.AGY_MANDATE + provider.AGY_RECALL
    check = RunSpec("role", ("/bin/cat", "provider-validation.txt"))
    box.start(check)
    assert calls[1] is check


@pytest.mark.parametrize("matches", [True, False])
@pytest.mark.parametrize("spacing", ["", " ", "\n"])
def test_resume_recall_requires_exact_previous_nonce_without_saving_response(
        tmp_path, matches, spacing):
    nonce = "synthetic-recall-nonce"
    response = "RECALLED:" + spacing + (nonce if matches else "wrong")
    logs = native_stream().replace(
        b"synthetic-secret-response", json.dumps(response)[1:-1].encode())
    box = SimpleNamespace(logs=lambda run, **kwargs: logs)
    run = SimpleNamespace(run_id="run-one")
    outputs = provider.capture_provider_logs(
        box, tmp_path, "agy", {run.run_id: {"native_model": "gemini-4-hydrogen-high"}},
        "synthetic-native-id", nonce)
    box.logs(run)
    assert outputs[run.run_id][0]["recall_matches"] is matches
    saved = (tmp_path / "run-one.output.json").read_text()
    assert nonce not in saved and response not in saved
