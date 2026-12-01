"""Exercise the shared launch boundary with all three real native adapters."""

import hashlib
import json
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from runtime_test_support import agy_account as account
from runtime_test_support import agy_stream as stream
from runtime_test_support import encode, make_runtime
from runtime_test_support import sample_invocation as invocation

from firm_runtime.errors import FirmError
from firm_runtime.guest import agy_launch
from firm_runtime.prompt_assembly import render_invocation, standing
from firm_runtime.provider_contract import (
    ProviderSetupError,
    RoleLaunchRequest,
    auth_repair,
    incident_code,
)
from firm_runtime.provider_registry import provider_implementation
from firm_runtime.provider_support import MCP_TIMEOUT_SECONDS
from firm_runtime.providers import Providers, provider_adapter
from firm_runtime.summaries import SummaryLaunch, summary_role_id
from firm_runtime.tool_catalog import TOOL_DESCRIPTIONS
from firm_sandbox import Layout


def worker_logs(name):
    session = "11111111-1111-4111-8111-111111111111"
    if name == "claude":
        events = [
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "Done",
                "session_id": session,
            }
        ]
    else:
        events = [
            {"type": "thread.started", "thread_id": session},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Done"}},
            {"type": "turn.completed"},
        ]
    return "\n".join(json.dumps(event) for event in events).encode()


@pytest.mark.parametrize("code,kept", [
    ("oauth_org_not_allowed", "oauth_org_not_allowed"),
    ("OAuth_Org_Not_Allowed", "oauth_org_not_allowed"),
    ("credential_refresh_rejected", "credential_refresh_rejected"),
    ("Credential_Invalid", "credential_invalid"),
    # The prefix alone proves nothing: a guest launcher event could carry such a token.
    ("credential_private_token", None),
    ("credential_refresh_unavailable", None),
    ("some_unknown_code", None),
    ("unsafe private /path", None),
    ("../etc/passwd", None),
    ("", None),
    (None, None),
    (7, None),
])
def test_incident_code_keeps_only_recognized_or_credential_codes(code, kept):
    assert incident_code(code) == kept


@pytest.mark.parametrize("code,repair", [
    ("oauth_org_not_allowed", "organization"),
    ("account_on_hold", "account"),
    ("credential_refresh_rejected", "sign_in"),
    ("invalid_api_key", "sign_in"),
    (None, "sign_in"),
])
def test_auth_repair_says_whether_signing_in_can_help(code, repair):
    assert auth_repair(code) == repair


@pytest.fixture(params=["claude", "codex", "agy"])
def real_provider(tmp_path, request):
    name = request.param
    if name == "agy":
        auth = account(tmp_path, expiry=4102444800)
        model = "gemini-4-hydrogen"
    else:
        auth = tmp_path / "auth"
        auth.write_text(
            '{"tokens":{"access_token":"synthetic-access"}}'
            if name == "codex" else "synthetic-access"
        )
        auth.chmod(0o600)
        model = "owner-model"
    profile = {"provider": name, "model": model, "effort": "high", "accounts": ["personal"]}
    settings = {"provider": name, "auth_file": str(auth), "max_active": 2}
    adapter = provider_adapter(profile, settings)
    return name, adapter, profile, settings


@pytest.mark.parametrize("resumed", [False, True])
def test_real_role_request_preserves_native_mcp_and_resume_behavior(
    real_provider, monkeypatch, resumed
):
    name, adapter, _, _ = real_provider
    call = invocation()
    native = str(uuid4()) if resumed else None
    request = RoleLaunchRequest(
        invocation=call, role_id="r-contract", run_id="run-contract",
        mcp_url="http://firm.local:8421/mcp", provider_session_id=native,
        offered_tools=("peek", "handoff"),
    )
    assert adapter.validate_credentials() is None
    spec = adapter.build_spec(request, layout=Layout())
    assert (spec.role_id, spec.run_id) == ("r-contract", "run-contract")
    assert spec.secrets["activation-token"] == call.token.encode()
    assert spec.secrets["role-instructions"] == standing(call.context).encode()
    assert spec.secret_env["FIRM_ACTIVATION_TOKEN"] == "activation-token"
    assert "summary-token" not in spec.secrets
    assert spec.env["FIRM_ACTIVATION_START_URL"] == "http://firm.local:8421/activation/start"
    command = json.loads(spec.env[f"FIRM_{name.upper()}_ARGV"])
    assert spec.argv == (Layout().python, Layout().credential("provider-launcher"))
    assert "provider-auth" in spec.secrets
    if name == "claude":
        assert command[command.index("--mcp-config") + 1] == Layout().credential("provider-mcp")
        assert spec.env["FIRM_CLAUDE_MCP_URL"] == request.mcp_url
        assert spec.env["FIRM_CLAUDE_MCP_TIMEOUT"] == str(MCP_TIMEOUT_SECONDS)
        assert "--strict-mcp-config" in command
        flag = "--resume" if resumed else "--session-id"
        assert command[command.index(flag) + 1] == (native if resumed else call.session_id)
        assert "--tools" not in command  # Native shell/file tools remain available.
        denied = command[command.index("--disallowedTools") + 1:command.index("--mcp-config")]
        assert denied == ["SendMessage", "ListAgents", "Task", "Agent", "Workflow", *[
            f"mcp__firm__{tool}" for tool in TOOL_DESCRIPTIONS
            if tool not in request.offered_tools
        ]]
    elif name == "codex":
        config = [command[i + 1] for i, value in enumerate(command) if value == "-c"]
        assert [value for value in config if value.startswith("mcp_servers.")] == [
            f'mcp_servers.firm.url="{request.mcp_url}"',
            'mcp_servers.firm.bearer_token_env_var="FIRM_ACTIVATION_TOKEN"',
            "mcp_servers.firm.required=true",
            'mcp_servers.firm.enabled_tools=["peek", "handoff"]',
            f"mcp_servers.firm.tool_timeout_sec={MCP_TIMEOUT_SECONDS}",
        ]
        assert ("resume" in command) == resumed
        if resumed:
            assert command[-2] == native
        assert 'sandbox_mode="danger-full-access"' in config
    else:
        assert spec.env["FIRM_AGY_NATIVE_ID"] == (native or "")
        assert json.loads(spec.env["FIRM_AGY_MCP_TOOLS"]) == list(request.offered_tools)
        for key, value in spec.env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("FIRM_ACTIVATION_TOKEN", call.token)
        assert agy_launch._mcp_settings("role") == {"mcpServers": {"firm": {
            "serverUrl": request.mcp_url,
            "headers": {"Authorization": "Bearer " + call.token},
            "timeoutSeconds": MCP_TIMEOUT_SECONDS,
            "enabledTools": list(request.offered_tools),
            "tools": {tool: {"eager": True} for tool in request.offered_tools},
        }}}
        assert type(agy_launch._mcp_settings("role")["mcpServers"]["firm"]["timeoutSeconds"]) is int
    expected = render_invocation(call, native)
    actual = json.loads(spec.stdin)["message"]["content"] if name == "agy" else spec.stdin.decode()
    assert actual == expected
    with pytest.raises(FrozenInstanceError):
        request.run_id = "changed"
    call.context["launch_annotation"] = "mutable"
    assert request.invocation.context["launch_annotation"] == "mutable"


@pytest.mark.parametrize("tools", [tuple(TOOL_DESCRIPTIONS), ("peek", "send"), ()])
def test_real_role_catalog_policy_handles_full_subset_and_empty(real_provider, tools):
    name, adapter, _, _ = real_provider
    request = RoleLaunchRequest(
        invocation=invocation(), role_id="r-policy", run_id="run-policy",
        mcp_url="http://firm.local:8421/mcp", provider_session_id=None,
        offered_tools=tools,
    )
    if name == "agy" and not tools:
        with pytest.raises(ProviderSetupError) as caught:
            adapter.build_spec(request, layout=Layout())
        assert (caught.value.category, caught.value.code) == ("config", "unsupported_mcp_catalog")
        return
    spec = adapter.build_spec(request, layout=Layout())
    command = json.loads(spec.env[f"FIRM_{name.upper()}_ARGV"])
    if name == "codex":
        assert f"mcp_servers.firm.enabled_tools={json.dumps(tools)}" in command
        assert f"mcp_servers.firm.tool_timeout_sec={MCP_TIMEOUT_SECONDS}" in command
    elif name == "claude":
        denied = {value for value in command if value.startswith("mcp__firm__")}
        assert denied == {f"mcp__firm__{tool}" for tool in TOOL_DESCRIPTIONS if tool not in tools}
        assert command[command.index("--mcp-config") + 1] == Layout().credential("provider-mcp")
        assert spec.env["FIRM_CLAUDE_MCP_TIMEOUT"] == str(MCP_TIMEOUT_SECONDS)
    else:
        assert spec.env["FIRM_AGY_MCP_TIMEOUT"] == str(MCP_TIMEOUT_SECONDS)


@pytest.mark.parametrize("changes", [
    {"offered_tools": ("unknown_tool",)}, {"offered_tools": ("peek*",)},
    {"offered_tools": ("peek", "peek")}, {"offered_tools": (1,)},
    {"offered_tools": "peek"},
])
def test_real_role_rejects_invalid_mcp_policy_before_launch(real_provider, changes):
    _, adapter, _, _ = real_provider
    request = RoleLaunchRequest(
        invocation=invocation(), role_id="r-policy", run_id="run-policy",
        mcp_url="http://firm.local:8421/mcp", provider_session_id=None,
        offered_tools=tuple(TOOL_DESCRIPTIONS),
    )
    with pytest.raises(ProviderSetupError) as caught:
        adapter.build_spec(replace(request, **changes), layout=Layout())
    assert (caught.value.category, caught.value.code) == ("config", "invalid_invocation")


def test_role_mcp_settings_returns_fixed_timeout():
    from firm_runtime.provider_support import role_mcp_settings

    request = SimpleNamespace(offered_tools=("peek",))
    assert role_mcp_settings(request) == (("peek",), MCP_TIMEOUT_SECONDS)


def test_real_summary_builders_disable_tools_and_have_no_role_authority(real_provider):
    name, adapter, _, _ = real_provider
    request = SummaryLaunch(
        run_id="s-" + uuid4().hex, prompt="Read this exact input.", timeout=30,
        provider=name, model=adapter.model, effort="high",
        start_url="http://firm.local:8421/summary/start", start_token="summary-secret",
        instructions="Summarize only the supplied input.",
        tools_enabled=False, kind="summary",
    )
    spec = adapter.build_summary_spec(request, Layout())
    assert spec.secrets["summary-token"] == b"summary-secret"
    assert spec.secrets["summary-instructions"] == request.instructions.encode()
    assert spec.secret_env["FIRM_SUMMARY_TOKEN"] == "summary-token"
    assert "activation-token" not in spec.secrets
    assert "FIRM_ACTIVATION_TOKEN" not in spec.secret_env
    command = json.loads(spec.env[f"FIRM_{name.upper()}_ARGV"])
    if name == "claude":
        assert "--strict-mcp-config" in command
        assert "--mcp-config" not in command
        assert command[command.index("--tools") + 1] == ""
    elif name == "codex":
        assert "mcp_servers={}" in command
        assert "features.multi_agent=false" in command and "agents.enabled=false" in command
        assert "--dangerously-bypass-approvals-and-sandbox" not in command
        assert "features.shell_tool=false" in command
        assert 'web_search="disabled"' in command
    else:
        assert spec.env["FIRM_AGY_MODE"] == "tool_free"
        assert spec.env["FIRM_AGY_MCP_URL"] == ""
        assert agy_launch._mcp_settings("tool_free") is None
        settings = agy_launch._settings("tool_free")
        assert "mcp(*)" in settings["permissions"]["deny"]
        assert settings["toolPermission"] == "strict"


def provider_runtime(tmp_path, profile, account_settings):
    runtime = make_runtime(
        tmp_path,
        {
            "max_active": 2, "staffing": False, "founder_profile": "main",
            "profiles": {"main": profile}, "accounts": {"personal": account_settings},
        },
        name="contract", mandate="Build.",
    )
    return runtime


@pytest.mark.parametrize("same_provider", [False, True])
def test_retained_execution_uses_captured_model_and_only_matching_current_credentials(
    tmp_path, real_provider, same_provider
):
    name, original, profile, settings = real_provider
    runtime = provider_runtime(tmp_path, profile, settings)
    providers = Providers(runtime)
    runtime.start()
    call = runtime.admit()
    with runtime.store.transaction() as db:
        config = runtime.store.config(db)
        config["profiles"]["main"].update(model="edited-model", effort="low")
        config["accounts"]["personal"].update(
            provider=name if same_provider else ("codex" if name != "codex" else "claude"),
            auth_file=str(tmp_path / "rotated-auth"),
        )
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
    retained = providers.for_session(call.session_id)
    assert retained.name == name and retained.model == original.model
    assert retained.effort == "high"
    expected_auth = tmp_path / "rotated-auth" if same_provider else original.auth_file
    assert retained.auth_file == expected_auth
    # Active failures retain configured/native launch attribution; raw parsing cannot infer it.
    assert provider_implementation(name).parse_result(b"", 1).error.model is None
    expected_model = "gemini-4-hydrogen-high" if name == "agy" else "owner-model"
    assert retained.parse_result(b"", 1).error.model == expected_model


@pytest.mark.parametrize("kind,records", [("summary", "summaries"), ("staffing", "staffing")])
def test_summary_runner_builds_a_slot_bound_no_authority_spec_and_records_its_inputs(
    tmp_path, real_provider, kind, records
):
    name, adapter, profile, settings = real_provider
    runtime = provider_runtime(tmp_path, profile, settings)
    layouts = []

    class Sandbox:
        def layout(self, role_id):
            layouts.append(role_id)
            return Layout()

    runner = Providers(runtime).summary_runner(Sandbox(), mcp_url="http://firm.local/mcp")
    # The runner's start() supplies its gate URL; the reservation supplies the token.
    request = SummaryLaunch(
        f"run-{kind}", "Sources to condense.", 30, provider=name, account_id="personal",
        model=adapter.model, effort="high", kind=kind, stateless_slot=1,
        instructions="Choose who to staff." if kind == "staffing" else None,
        start_url=runner.start_url, start_token="summary-start-secret",
    )
    spec = runner.build_spec(request)

    assert layouts == [summary_role_id(request.run_id, 1)] == [spec.role_id]
    assert spec.stateless and spec.organization is None
    assert "FIRM_ACTIVATION_TOKEN" not in {**spec.env, **spec.secret_env}
    directory = tmp_path / "inputs" / records / request.run_id
    assert (directory / "sources.txt").read_bytes() == (spec.stdin or b"")
    provenance = json.loads((directory / "provenance.json").read_text())
    assert {key: provenance[key] for key in ("run_id", "provider", "model")} == {
        "run_id": request.run_id, "provider": name, "model": adapter.model,
    }
    assert provenance["offered_role_tools"] == []
    assert [path.name for path in (tmp_path / "inputs").iterdir()] == [records]
    assert all(b"summary-start-secret" not in path.read_bytes() for path in directory.iterdir())


def test_stateless_summary_and_llm_parsing_survive_changed_accounts_and_credentials(
    tmp_path, real_provider, monkeypatch
):
    name, adapter, profile, settings = real_provider
    runtime = provider_runtime(tmp_path, profile, settings)
    providers = Providers(runtime)
    runner = providers.summary_runner(object(), mcp_url="http://firm.local/mcp")
    request = SummaryLaunch("captured-summary", "Input", 30, provider=name, account_id="personal")
    runtime.start()
    call = runtime.admit()
    runtime.mark_started(call.activation_id)
    with runtime.store.transaction() as db:
        now = runtime.store.clock()
        db.execute(
            "INSERT INTO summary_runs(run_id,started_at,state,input_bytes,account_id,provider,"
            "model,deadline,token_hash,provider_started_at,kind,caller_activation_id) "
            "VALUES('captured-llm',?,'running',0,'personal',?,?,?,?,?,'llm',?)",
            (now, name, adapter.model, now + 60, hashlib.sha256(b"llm-tok").hexdigest(), now,
             call.activation_id),
        )
        config = runtime.store.config(db)
        config["accounts"]["personal"] = {"provider": "changed", "auth_file": "/missing"}
        config["profiles"]["main"].update(provider="changed", model="changed", effort="invalid")
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
    monkeypatch.setattr(
        type(adapter), "__init__", lambda *a, **kw: pytest.fail("constructed adapter")
    )
    output = encode(stream(usage={"input_tokens": 100, "output_tokens": 20})).encode() \
        if name == "agy" else worker_logs(name)
    expected = "FIRM_OK" if name == "agy" else "Done"
    assert runner.parse_output(request, output, 0).text == expected
    assert runtime.llm_service.finish("llm-tok", exit_code=0, logs=output)["status"] == "completed"
    with pytest.raises(FirmError, match="summary account/provider binding changed"):
        runner.build_spec(request)
    assert adapter.parse_subscription(b"") is None


def test_registry_metadata_imports_do_not_load_native_adapters():
    script = '''
import sys
import firm_runtime.provider_definitions
import firm_runtime.provider_contract
import firm_runtime.provider_registry
assert not any("firm_runtime." + name + "_provider" in sys.modules
               for name in ("claude", "codex", "agy"))
from firm_runtime.provider_registry import provider_implementation
provider_implementation("codex")
assert "firm_runtime.codex_provider" in sys.modules
assert "firm_runtime.claude_provider" not in sys.modules
assert "firm_runtime.agy_provider" not in sys.modules
'''
    subprocess.run([sys.executable, "-c", script], check=True)
    with pytest.raises(FirmError, match="unsupported provider in retained binding"):
        provider_implementation("unknown")


GUEST_PROBE = '''import importlib.abc, json, runpy, sys
from pathlib import Path
class RefuseHost(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition(".")[0] in ("firm_runtime", "firm_sandbox"):
            raise AssertionError("guest imported host package")
sys.meta_path.insert(0, RefuseHost())
root = Path(sys.argv[1])
results = {}
for name in sorted(path.name for path in root.iterdir()):
    if name.endswith("-launcher") or name == "llm-cli":
        module = runpy.run_path(str(root / name))
        helper = module["guest_support"]
        settings = helper.agy_settings("tool_free")
        decoded = helper.strict_json.json_object('{"a":1,"a":2}')
        results[name] = [helper.safe_http_code(404), settings["toolPermission"], decoded]
assert not any(n.partition(".")[0] in ("firm_runtime", "firm_sandbox") for n in sys.modules)
print(json.dumps(results))
'''


def test_every_spec_stages_the_guest_helpers_and_launchers_load_them_without_the_host(
    real_provider, tmp_path
):
    from firm_runtime.guest import support_files
    from firm_runtime.llm_service import LlmService

    name, adapter, _, _ = real_provider
    role = adapter.build_spec(
        RoleLaunchRequest(
            invocation=invocation(), role_id="r", run_id="run",
            mcp_url="http://firm.local:8421/mcp", provider_session_id=None,
            offered_tools=("peek",),
        ),
        layout=Layout(),
    )
    summary = adapter.build_summary_spec(
        SummaryLaunch(
            run_id="s-" + uuid4().hex, prompt="x", timeout=30, provider=name,
            model=adapter.model, effort="high", start_url="http://firm.local/summary/start",
            start_token="t",
        ),
        Layout(),
    )
    _env, llm_secrets, _ = LlmService.launch_settings("http://firm.local/llm")
    helpers = support_files()
    assert set(helpers) == {"guest-support", "strict-json"}
    for secrets in (role.secrets, summary.secrets, llm_secrets):
        assert {name: secrets[name] for name in helpers} == helpers
    guest = tmp_path / "guest"
    guest.mkdir()
    for staged, data in {**role.secrets, **llm_secrets}.items():
        if staged.endswith("-launcher") or staged == "llm-cli" or staged in helpers:
            (guest / staged).write_bytes(data)
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", GUEST_PROBE, str(guest)],
        capture_output=True, text=True, cwd=guest, check=True, timeout=20,
    )
    loaded = json.loads(result.stdout)
    assert set(loaded) == {"provider-launcher", "llm-cli"}
    # The staged decoder is the strict one: a duplicate key is no object.
    assert all(value == ["http_404", "strict", None] for value in loaded.values())


def test_reset_timestamps_are_bounded_like_relative_delays(monkeypatch):
    from firm_runtime import provider_contract
    from firm_runtime.provider_contract import MAX_RETRY_AFTER_SECONDS, reset_at

    monkeypatch.setattr(provider_contract.time, "time", lambda: 1_000_000.0)
    bound = 1_000_000.0 + MAX_RETRY_AFTER_SECONDS
    assert reset_at({"resets_at": 32503680000}) == bound
    assert reset_at({"reset_at": "3000-01-01T00:00:00Z"}) == bound
    assert reset_at({"resetsAt": 1_000_100}) == 1_000_100
    assert reset_at({"resetAt": 5}) == 5


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_forged_far_future_reset_in_role_logs_cannot_hold_an_account_for_years(provider):
    import time

    from firm_runtime import claude_provider, codex_provider
    from firm_runtime.provider_contract import MAX_RETRY_AFTER_SECONDS

    detail = {"code": "usage_limit_reached", "resets_at": 32503680000}
    if provider == "claude":
        logs = json.dumps({"type": "result", "subtype": "error", "is_error": True,
                           "error": detail, "session_id": str(uuid4())})
        parsed = claude_provider.parse_result(logs, 1)
    else:
        logs = json.dumps({"type": "turn.failed", "error": detail})
        parsed = codex_provider.parse_result(logs, 1)
    assert parsed.error.category == "quota"
    assert parsed.error.reset_at <= time.time() + MAX_RETRY_AFTER_SECONDS


def test_account_credentials_validate_without_a_profile(tmp_path):
    from firm_runtime.providers import validate_account_credentials

    codex = tmp_path / "codex.json"
    codex.write_text('{"tokens":{"access_token":"a"}}')
    codex.chmod(0o600)
    claude = tmp_path / "claude"
    claude.write_text("setup-token")
    claude.chmod(0o600)
    validate_account_credentials("codex", codex)
    validate_account_credentials("claude", str(claude))
    validate_account_credentials("agy", account(tmp_path, expiry=4102444800))
    for provider, path, code in (
        ("codex", tmp_path / "missing", "credential_unreadable"),
        ("claude", tmp_path / "missing", "credential_unreadable"),
        ("other", codex, "credential_provider_invalid"),
    ):
        with pytest.raises(ProviderSetupError) as caught:
            validate_account_credentials(provider, path)
        assert caught.value.code == code


def test_preflight_checks_accounts_only_llm_uses(tmp_path):
    good = tmp_path / "good"
    good.write_text("synthetic-access")
    good.chmod(0o600)
    runtime = provider_runtime(
        tmp_path,
        {"provider": "claude", "model": "m", "effort": "high", "accounts": ["personal"]},
        {"provider": "claude", "auth_file": str(good), "max_active": 1},
    )
    with runtime.store.transaction() as db:
        config = runtime.store.config(db)
        config["accounts"]["llm_only"] = {
            "provider": "codex", "auth_file": str(tmp_path / "missing"), "max_active": 1,
        }
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
    report = Providers(runtime).preflight()
    assert report["checked_accounts"] == ["personal"]
    assert report["failures"] == [
        {"scope": "account", "dependency": "llm_only", "code": "credential_unreadable"}
    ]
    (incident,) = runtime.accounts.status()["incidents"]
    assert (incident["dependency"], incident["kind"]) == ("llm_only", "auth")


_SESSION = "11111111-1111-4111-8111-111111111111"


def _adapter(name):
    from firm_runtime import agy_provider, claude_provider, codex_provider

    return {"claude": claude_provider, "codex": codex_provider, "agy": agy_provider}[name]


def _completed_turn(name, text="Done"):
    if name == "claude":
        return [
            {"type": "system", "subtype": "init", "session_id": _SESSION},
            {"type": "result", "subtype": "success", "is_error": False,
             "session_id": _SESSION, "result": text},
        ]
    if name == "codex":
        return [
            {"type": "thread.started", "thread_id": _SESSION},
            {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
            {"type": "turn.completed"},
        ]
    events = stream()
    events[-1]["result"]["response"] = text
    return events


def _ndjson(*lines):
    return "".join(
        (line if isinstance(line, str) else json.dumps(line, ensure_ascii=False)) + "\n"
        for line in lines
    )


def _read_everything(module, logs, exit_code):
    """Every parser the host runs over a role's log; none may raise."""
    result = module.parse_result(logs, exit_code)
    module.parse_usage(logs)
    module.parse_tool_calls(logs)
    module.parse_subscription(logs)
    return result


ADAPTERS = ["claude", "codex", "agy"]
HOSTILE_LINES = {
    "deep_nesting": (
        '{"type":"assistant","message":{"content":[{"type":"tool_use","input":'
        + "[" * 20000 + "]" * 20000 + "}]}}"
    ),
    "long_integer": '{"type":"assistant","n":' + "9" * 5000 + "}",
    "overflowing_retry": '{"type":"system","code":"x","retry_after":1' + "0" * 400 + "}",
    "duplicate_key": '{"type":"error","type":"result"}',
    "nonfinite": '{"type":"assistant","n":NaN}',
}


@pytest.mark.parametrize("name", ADAPTERS)
@pytest.mark.parametrize("char", [" ", " ", "\u0085"], ids=["2028", "2029", "0085"])
def test_line_separators_inside_json_strings_keep_the_completed_turn(name, char):
    module = _adapter(name)
    text = f"one{char}two"
    text_logs = _ndjson(*_completed_turn(name, text))
    for logs in (text_logs, text_logs.encode()):
        result = _read_everything(module, logs, 0)
        assert result.success and result.final_text == text


@pytest.mark.parametrize("name", ADAPTERS)
@pytest.mark.parametrize("line", HOSTILE_LINES.values(), ids=HOSTILE_LINES)
def test_a_hostile_role_line_is_skipped_by_every_parser(name, line):
    module = _adapter(name)
    events = _completed_turn(name)
    logs = _ndjson(events[0], line, *events[1:])
    result = _read_everything(module, logs, 0)
    assert result.success and result.final_text == "Done"
    assert module.parse_tool_calls(logs) == {}


UNHASHABLE_LINES = [
    {"type": []},
    {"type": "firm.launch_failed", "kind": []},
    {"type": "firm.launch_failed", "kind": {"a": 1}},
    {"event": []},
    {"event": {"a": 1}},
    {"type": "event_msg", "payload": {"type": []}},
    {"type": "item.completed", "item": {"type": []}},
    {"type": "item.completed", "item": {"type": {}}},
    {"type": "response_item", "payload": {"type": "function_call", "name": []}},
]
SUMMARY_PARSERS = {"claude": "ClaudeProvider", "codex": "CodexProvider", "agy": "AgyProvider"}


@pytest.mark.parametrize("name", ADAPTERS)
@pytest.mark.parametrize("line", UNHASHABLE_LINES, ids=json.dumps)
def test_an_unhashable_role_value_never_raises_from_a_parser(name, line):
    module = _adapter(name)
    events = _completed_turn(name)
    logs = _ndjson(events[0], line, *events[1:])
    for exit_code in (0, 1):
        _read_everything(module, logs, exit_code)
        getattr(module, SUMMARY_PARSERS[name]).parse_summary(logs, exit_code)


@pytest.mark.parametrize("name", ADAPTERS)
def test_counters_past_the_bound_are_unknown_rather_than_stored(name):
    from firm_runtime.provider_contract import MAX_TOKEN_COUNT

    module = _adapter(name)
    huge = 10**20
    events = _completed_turn(name)
    if name == "claude":
        events.insert(1, {"type": "assistant", "session_id": _SESSION, "message": {
            "id": "m1", "model": "claude-x",
            "usage": {"input_tokens": huge, "output_tokens": 5},
        }})
        events[-1]["modelUsage"] = {"claude-x": {"contextWindow": huge}}
        events[-1]["model_context_window"] = huge
    elif name == "codex":
        events.insert(1, {"type": "firm.telemetry", "provider": "codex", "usage": {
            "last_token_usage": {"total_tokens": huge},
            "total_token_usage": {"input_tokens": huge, "output_tokens": 5},
            "model_context_window": huge,
        }})
        events[-1]["usage"] = {"input_tokens": huge, "output_tokens": 5}
    else:
        events.insert(1, {"event": "step_update", "step_update": {
            "conversation_id": "synthetic-id", "step_type": "agent_response", "step_index": 0,
            "usage": {"input_tokens": huge, "output_tokens": 5},
        }})
        events[-1]["result"]["usage"] = {"input_tokens": huge, "output_tokens": 5}
    logs = _ndjson(*events)
    result = _read_everything(module, logs, 0)
    assert result.success
    usage = module.parse_usage(logs)
    counters = {key: value for key, value in vars(usage).items() if type(value) is int}
    assert counters and all(value <= MAX_TOKEN_COUNT for value in counters.values())
    assert 5 in counters.values()


def test_token_bounds_cover_single_counters_sums_and_the_usage_contract():
    from firm_runtime.provider_contract import (
        MAX_TOKEN_COUNT,
        ProviderUsage,
        token_count,
        token_sum,
    )

    assert token_count({"n": MAX_TOKEN_COUNT}, "n") == MAX_TOKEN_COUNT
    assert token_count({"n": MAX_TOKEN_COUNT + 1}, "n") is None
    assert token_sum(None, None) is None
    assert token_sum(MAX_TOKEN_COUNT, None) == MAX_TOKEN_COUNT
    assert token_sum(MAX_TOKEN_COUNT, 1) is None
    with pytest.raises(ValueError, match="bounded"):
        ProviderUsage(input_tokens=MAX_TOKEN_COUNT + 1)
    with pytest.raises(ValueError, match="model"):
        ProviderUsage(resolved_model="m" * 129)


@pytest.mark.parametrize("name", ADAPTERS)
def test_an_overflowing_retry_wait_is_ignored_not_raised(name):
    module = _adapter(name)
    huge = 10**400
    if name == "claude":
        events = [
            {"type": "system", "subtype": "init", "session_id": _SESSION},
            {"type": "result", "subtype": "error", "is_error": True, "session_id": _SESSION,
             "error": {"code": "rate_limit_error", "retry_after": huge}, "reset_at": huge},
        ]
    elif name == "codex":
        events = [{"type": "turn.failed",
                   "error": {"code": "rate_limit_exceeded", "retry_after": huge,
                             "retry_after_ms": huge, "resets_at": huge}}]
    else:
        events = [{"type": "error",
                   "error": {"code": "rate_limit_exceeded", "retry_after": huge}}]
    result = _read_everything(module, _ndjson(*events), 1)
    assert not result.success and result.error.category == "quota"
    assert result.error.retry_after_seconds is None and result.error.reset_at is None


def test_bounded_numbers_refuse_integers_too_large_for_a_float():
    from firm_runtime.provider_contract import reset_at, retry_after_seconds
    from firm_sandbox.strict_json import number

    assert number({"n": 10**400}, "n") is None
    assert retry_after_seconds({"retry_after": 10**400, "retry_after_ms": 10**400}) is None
    assert reset_at({"reset_at": 10**400}) is None


@pytest.mark.parametrize("name", ADAPTERS)
@pytest.mark.parametrize("identifier", [5, [], {"a": 1}, True])
def test_a_non_string_session_id_is_invalid_output_not_an_error(name, identifier):
    module = _adapter(name)
    events = _completed_turn(name)
    if name == "claude":
        events.insert(1, {"type": "system", "session_id": identifier})
    elif name == "codex":
        events[0]["thread_id"] = identifier
    else:
        events[0]["conversation_id"] = identifier
    result = _read_everything(module, _ndjson(*events), 0)
    assert not result.success and result.error.kind == "invalid_output"


def test_canonical_uuid_rejects_non_strings_with_value_error():
    from firm_runtime.provider_support import canonical_uuid

    for value in (5, 5.0, [], b"11111111-1111-4111-8111-111111111111", None):
        with pytest.raises(ValueError, match="must be a UUID"):
            canonical_uuid(value, "session")
    assert canonical_uuid(_SESSION, "session") == _SESSION


@pytest.mark.parametrize("name", ADAPTERS)
@pytest.mark.parametrize("kind", ["activation_gate", "launcher_setup"])
@pytest.mark.parametrize("code", ["unauthenticated", "rate_limit_exceeded", "model_not_found"])
def test_a_launch_failure_line_never_classifies_a_provider_fault(name, kind, code):
    module = _adapter(name)
    logs = _ndjson(
        *_completed_turn(name), {"type": "firm.launch_failed", "kind": kind, "code": code}
    )
    result = module.parse_result(logs, 0)
    assert not result.success
    assert (result.error.kind, result.error.code, result.error.category) == (
        kind, code, "unknown"
    )


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_a_reported_model_name_is_bounded(name):
    module = _adapter(name)
    events = _completed_turn(name)
    for model, kept in (("m" * 400_000, None), ("bad model", None), ("model-7[1m]", "model-7[1m]")):
        if name == "claude":
            line = {"type": "assistant", "session_id": _SESSION, "message": {
                "id": "m1", "model": model, "usage": {"input_tokens": 1, "output_tokens": 1},
            }}
        else:
            line = {"type": "firm.telemetry", "provider": "codex", "model": model}
        usage = module.parse_usage(_ndjson(events[0], line, *events[1:]))
        assert (usage.resolved_model if usage else None) == kept


def test_summary_usage_keeps_only_a_bounded_model_name():
    from firm_runtime.summaries import SummaryService

    assert SummaryService._safe_usage({"resolved_model": "m" * 400_000}) is None
    assert SummaryService._safe_usage({"resolved_model": "claude-x"}) == {
        "resolved_model": "claude-x"
    }
