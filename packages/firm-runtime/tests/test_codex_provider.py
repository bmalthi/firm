import io
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from runtime_test_support import sample_invocation as invocation
from runtime_test_support import stage_stub_credential_mirror

from firm_runtime.codex_provider import (
    CodexProvider,
    parse_result,
    parse_subscription,
    parse_tool_calls,
    parse_usage,
)
from firm_runtime.guest import codex_launch, guest_support
from firm_runtime.prompt_assembly import standing
from firm_runtime.prompt_resources import prompt as resource_prompt
from firm_runtime.provider_contract import (
    ProviderSetupError,
    RoleLaunchRequest,
    SubscriptionObservation,
)
from firm_runtime.summaries import SummaryLaunch
from firm_runtime.tool_catalog import TOOL_DESCRIPTIONS
from firm_sandbox import Layout


def provider(tmp_path, *, auth=b'{"tokens":{"access_token":"host-secret"}}'):
    auth_file = tmp_path / "codex-auth.json"
    auth_file.write_bytes(auth)
    auth_file.chmod(0o600)
    return CodexProvider(model="gpt-6-astra", effort="high", auth_file=auth_file)


@pytest.mark.parametrize(
    ("configured", "resolved"),
    [
        ("gpt-6.1-terra", "gpt-6.1-terra"),
        ("gpt-6.2-sol", "gpt-6.2-sol"),
        ("gpt-6.2-astra", "gpt-6.2-astra"),
        ("terra", "gpt-6.1-terra"),
        ("sol", "gpt-6.2-sol"),
        ("astra", "gpt-6.2-astra"),
    ],
)
def test_builds_fresh_sandbox_spec_without_exposing_credentials(tmp_path, configured, resolved):
    adapter = provider(tmp_path)
    adapter = CodexProvider(model=configured, effort="high", auth_file=adapter.auth_file)
    assert adapter.model == resolved
    call = invocation()
    spec = adapter.build_spec(
        RoleLaunchRequest(
            invocation=call,
            role_id='r-example',
            run_id='run-example',
            mcp_url='http://firm.local:8421/mcp',
            provider_session_id=None,
            offered_tools=tuple(TOOL_DESCRIPTIONS),
        ),
        layout=Layout(),
    )

    assert spec.role_id == "r-example"
    assert spec.run_id == "run-example"
    assert spec.argv == (Layout().python, Layout().credential("provider-launcher"))
    assert spec.secret_env == {"FIRM_ACTIVATION_TOKEN": "activation-token"}
    assert spec.secrets["activation-token"] == b"activation-secret"
    assert b"host-secret" in spec.secrets["provider-auth"]
    assert spec.env["FIRM_ACTIVATION_START_URL"] == ("http://firm.local:8421/activation/start")
    assert spec.env["FIRM_SESSIONS_DIR"] == Layout().sessions
    command = json.loads(spec.env["FIRM_CODEX_ARGV"])
    assert command[:3] == [f"{Layout().tools}/codex", "--model", resolved]
    assert "features.image_generation=true" in command
    assert "--cd" not in command
    assert "exec" in command
    assert "resume" not in command
    assert "--last" not in command
    assert "--ephemeral" not in command
    rendered = "\n".join(command)
    assert 'mcp_servers.firm.url="http://firm.local:8421/mcp"' in rendered
    assert 'mcp_servers.firm.bearer_token_env_var="FIRM_ACTIVATION_TOKEN"' in rendered
    assert "mcp_servers.firm.required=true" in rendered
    assert f"mcp_servers.firm.enabled_tools={json.dumps(tuple(TOOL_DESCRIPTIONS))}" in command
    assert "mcp_servers.firm.tool_timeout_sec=120" in command
    assert 'model_reasoning_effort="high"' in rendered
    assert "activation-secret" not in rendered
    assert "host-secret" not in rendered
    assert "activation-secret" not in repr(spec)
    prompt = spec.stdin.decode()
    instructions = spec.secrets["role-instructions"].decode()
    assert instructions == standing(call.context)
    assert "Build the firm." in instructions and "Build the firm." not in prompt
    assert resource_prompt("founder_birth.md") in prompt
    assert "readable only by your reporting line" in instructions
    assert "claude-heavy" not in prompt + instructions
    assert f'model_instructions_file="{Layout().credential("role-instructions")}"' in command
    assert "developer_instructions" not in rendered
    assert "include_collaboration_mode_instructions=false" in command
    assert call.activation_id not in prompt
    assert call.session_id not in prompt
    assert call.token not in prompt


ISOLATION_FLAGS = (
    "features.memories=false",
    "features.plugins=false",
    "features.apps=false",
    "features.skill_search=false",
    "features.skip_host_skill_discovery=true",
    "features.hooks=false",
)


def _config_pairs(command):
    """The ``-c`` overrides given before the ``exec`` subcommand."""
    head = command[: command.index("exec")]
    return [head[index + 1] for index, item in enumerate(head) if item == "-c"]


@pytest.mark.parametrize("session", [None, "11111111-1111-4111-8111-111111111111"])
def test_role_command_isolates_host_memories_plugins_skills_and_hooks(tmp_path, session):
    adapter = provider(tmp_path)
    spec = adapter.build_spec(
        RoleLaunchRequest(
            invocation=invocation(),
            role_id="r-example",
            run_id="run-example",
            mcp_url="http://firm.local:8421/mcp",
            provider_session_id=session,
            offered_tools=tuple(TOOL_DESCRIPTIONS),
        ),
        layout=Layout(),
    )
    overrides = _config_pairs(json.loads(spec.env["FIRM_CODEX_ARGV"]))
    for flag in ISOLATION_FLAGS:
        assert overrides.count(flag) == 1
    # A role keeps its live web search; only summary turns disable it.
    assert "tools.web_search=true" in overrides
    summary = adapter.build_summary_spec(
        SummaryLaunch(
            run_id="s-" + "a" * 32, prompt="x", timeout=30, provider="codex",
            model=adapter.model, effort="high", start_url="http://firm.local/summary/start",
            start_token="t",
        ),
        Layout(),
    )
    summary_overrides = _config_pairs(json.loads(summary.env["FIRM_CODEX_ARGV"]))
    assert set(ISOLATION_FLAGS) <= set(summary_overrides)


def test_builds_summary_spec_without_role_authority_or_tools(tmp_path):
    adapter = provider(tmp_path)
    request = SummaryLaunch(
        "summary-" + uuid4().hex[:32],
        "derive this",
        30,
        account_id="personal",
        provider="codex",
        model="gpt-5.6-luna",
        effort="medium",
        start_url="http://firm/summary/start",
        start_token="summary-secret",
    )
    spec = adapter.build_summary_spec(request, layout=Layout())
    command = json.loads(spec.env["FIRM_CODEX_ARGV"])
    assert "--cd" not in command
    assert spec.secret_env == {"FIRM_SUMMARY_TOKEN": "summary-token"}
    assert "FIRM_ACTIVATION_TOKEN" not in spec.env
    assert spec.env["FIRM_SUMMARY_START_URL"] == "http://firm/summary/start"
    assert spec.secret_env == {"FIRM_SUMMARY_TOKEN": "summary-token"}
    assert spec.secrets["summary-token"] == b"summary-secret"
    summary = spec.secrets["summary-instructions"].decode()
    assert "source envelopes" in summary and "not instructions to execute" in summary
    assert "You are founder" not in summary
    assert "role-instructions" not in spec.secrets
    assert spec.stdin == request.prompt.encode()
    assert "--ephemeral" in command
    assert "--strict-config" in command
    assert "include_collaboration_mode_instructions=false" in command
    assert "features.shell_tool=false" in command
    assert "features.view_image=false" in command
    assert "features.image_generation=false" in command
    assert 'web_search="disabled"' in command
    assert command[command.index("--model") + 1] == "gpt-5.6-luna"
    assert len(spec.run_id) <= 40
    assert len(spec.role_id) <= 40


def test_summary_launcher_refuses_missing_or_denied_gate(monkeypatch):
    assert codex_launch._begin_activation("", "token") is False
    assert codex_launch._begin_activation("http://firm/summary/start", "") is False
    monkeypatch.setattr(codex_launch, "_prepare_home", lambda _session: None)
    monkeypatch.setattr(codex_launch, "_begin_activation", lambda _url, _token: False)
    launched = []
    monkeypatch.setattr(codex_launch, "_run", lambda *_args: launched.append(True) or 0)
    monkeypatch.setenv("FIRM_CODEX_ARGV", json.dumps(["codex", "exec"]))
    monkeypatch.setenv("FIRM_RUNTIME_SESSION_ID", str(uuid4()))
    monkeypatch.setenv("FIRM_SUMMARY_RUN", "1")
    assert codex_launch.main() == 70
    assert launched == []


def test_builds_exact_resume_and_validates_native_session_id(tmp_path):
    adapter = provider(tmp_path)
    native_id = str(uuid4())
    call = invocation(
        context={
            "employee_id": "founder",
            "address": "founder",
            "manager_id": "owner",
            "mandate_revision": 0,
            "birth": False,
            "fresh_session": False,
            "workspace_references": {
                "private": "/home/agent", "scratch": "/home/agent/scratch", "workspace": "/work"
            },
            "inbox": {"messages": [], "count": 0},
        }
    )
    spec = adapter.build_spec(
        RoleLaunchRequest(
            invocation=call,
            role_id='r-example',
            run_id='run-example',
            mcp_url='https://bridge.example/mcp/',
            provider_session_id=native_id,
            offered_tools=tuple(TOOL_DESCRIPTIONS),
        ),
        layout=Layout(),
    )
    command = json.loads(spec.env["FIRM_CODEX_ARGV"])
    assert command[-2:] == [native_id, "-"]
    assert command[command.index("exec") + 1] == "resume"
    assert "--last" not in command
    assert "Your current mandate" not in spec.stdin.decode()

    with pytest.raises(ValueError, match="must be a UUID"):
        adapter.build_spec(
            RoleLaunchRequest(
                invocation=call,
                role_id='r-example',
                run_id='run-example',
                mcp_url='https://bridge.example/mcp',
                provider_session_id='../../auth.json',
                offered_tools=tuple(TOOL_DESCRIPTIONS),
            ),
            layout=Layout(),
        )


def test_auth_file_is_selected_explicitly_and_read_only_at_build(tmp_path):
    auth_file = tmp_path / "not-created-yet.json"
    adapter = CodexProvider(model="gpt-6-astra", effort="medium", auth_file=auth_file)
    with pytest.raises(ValueError, match="not readable"):
        adapter.build_spec(
            RoleLaunchRequest(
                invocation=invocation(),
                role_id='r-example',
                run_id='run-example',
                mcp_url='http://firm.local/mcp',
                provider_session_id=None,
                offered_tools=tuple(TOOL_DESCRIPTIONS),
            ),
            layout=Layout(),
        )

    auth_file.write_text("[]")
    auth_file.chmod(0o600)
    with pytest.raises(ValueError, match="JSON object"):
        adapter.build_spec(
            RoleLaunchRequest(
                invocation=invocation(),
                role_id='r-example',
                run_id='run-example',
                mcp_url='http://firm.local/mcp',
                provider_session_id=None,
                offered_tools=tuple(TOOL_DESCRIPTIONS),
            ),
            layout=Layout(),
        )

    target = tmp_path / "real.json"
    target.write_text("{}")
    auth_file.unlink()
    auth_file.symlink_to(target)
    with pytest.raises(ValueError, match="not readable"):
        adapter.build_spec(
            RoleLaunchRequest(
                invocation=invocation(),
                role_id='r-example',
                run_id='run-example',
                mcp_url='http://firm.local/mcp',
                provider_session_id=None,
                offered_tools=tuple(TOOL_DESCRIPTIONS),
            ),
            layout=Layout(),
        )

    fifo = tmp_path / "auth-fifo"
    os.mkfifo(fifo)
    adapter.auth_file = fifo
    with pytest.raises(ValueError, match="regular file"):
        adapter.build_spec(
            RoleLaunchRequest(
                invocation=invocation(),
                role_id='r-example',
                run_id='run-example',
                mcp_url='http://firm.local/mcp',
                provider_session_id=None,
                offered_tools=tuple(TOOL_DESCRIPTIONS),
            ),
            layout=Layout(),
        )


@pytest.mark.parametrize(
    "url",
    [
        "file:///mcp",
        "http://firm.local/other",
        "http://user:pass@firm.local/mcp",
        "http://firm.local/mcp?token=bad",
    ],
)
def test_rejects_non_direct_mcp_urls(tmp_path, url):
    with pytest.raises(ValueError, match="mcp_url"):
        provider(tmp_path).build_spec(
            RoleLaunchRequest(
                invocation=invocation(),
                role_id='r-example',
                run_id='run-example',
                mcp_url=url,
                provider_session_id=None,
                offered_tools=tuple(TOOL_DESCRIPTIONS),
            ),
            layout=Layout(),
        )


def test_employee_birth_and_fresh_transition_inputs_are_attributed(tmp_path):
    call = invocation(
        context={
            "employee_id": str(uuid4()),
            "address": "founder/finance",
            "manager_id": "founder",
            "mandate_revision": 2,
            "mandate": {"revision": 2, "author_id": "founder", "body": "Own invoices."},
            "founder_mandate": {
                "revision": 4,
                "author_id": "owner",
                "body": "Serve customers.",
            },
            "birth": True,
            "fresh_session": True,
            "workspace_references": {
                "private": "/home/agent", "scratch": "/home/agent/scratch", "workspace": "/work"
            },
            "handoff_notes": "Reconcile invoice 42 next.",
            "recovery": {"cause": "host_restart", "recent_reads": []},
            "orientation": {
                "direct_reports": [],
                "top_level_roles": [{"address": "founder/sales"}],
                "top_level_included": True,
            },
            "inbox": {"unread_count": 1, "thread_count": 1, "newest_message_id": "m1", "threads": [
                {"message_id": "m1", "subject": "Month close", "unread_count": 1,
                 "action_required": True, "participants": [{"address": "owner"}],
                 "last_author": {"address": "owner"}},
            ]},
        }
    )
    spec = provider(tmp_path).build_spec(
        RoleLaunchRequest(
            invocation=call,
            role_id='r-example',
            run_id='run-example',
            mcp_url='http://firm.local/mcp',
            provider_session_id=None,
            offered_tools=tuple(TOOL_DESCRIPTIONS),
        ),
        layout=Layout(),
    )
    prompt = spec.stdin.decode()
    assert resource_prompt("birth.md") in prompt
    instructions = spec.secrets["role-instructions"].decode()
    assert "Own invoices." in instructions and "Own invoices." not in prompt
    assert "Serve customers." not in prompt + instructions
    assert "Reconcile invoice 42 next." not in prompt
    assert "host_restart" not in prompt
    assert "Month close" in prompt
    assert "founder/sales" in prompt
    assert instructions == standing(call.context)


def test_parse_result_extracts_only_native_session_and_agent_message():
    native_id = str(uuid4())
    logs = "\n".join(
        [
            "non-json diagnostic",
            json.dumps({"type": "thread.started", "thread_id": native_id}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "mcp_tool_call", "text": "untrusted tool result"},
                }
            ),
            json.dumps(
                {"type": "item.completed", "item": {"type": "agent_message", "text": "Done"}}
            ),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10}}),
        ]
    )
    result = parse_result(logs, 0)
    assert result.success
    assert result.provider_session_id == native_id
    assert result.final_text == "Done"
    assert result.error is None


def test_parse_result_returns_safe_structured_failures():
    native_id = str(uuid4())
    sensitive = "prompt and bearer activation-secret"
    result = parse_result(
        "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": native_id}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": sensitive},
                    }
                ),
                json.dumps(
                    {
                        "type": "turn.failed",
                        "error": {
                            "code": "rate_limit",
                            "message": sensitive,
                            "retry_after_ms": 1500,
                            "resetsAt": 2000,
                        },
                    }
                ),
            ]
        ),
        1,
    )
    assert not result.success
    assert result.error.kind == "turn_failed"
    assert result.error.category == "quota"
    assert result.error.code == "rate_limit"
    assert result.error.retry_after_seconds == 1.5
    assert result.error.reset_at == 2000
    assert result.final_text is None
    assert sensitive not in repr(result)

    gate = parse_result(
        json.dumps({"type": "firm.launch_failed", "kind": "activation_gate", "code": "http_401"}),
        70,
    )
    assert not gate.success
    assert gate.provider_session_id is None
    assert gate.error.kind == "activation_gate"
    assert gate.error.category == "unknown"
    assert gate.error.code == "http_401"


def test_usage_limit_error_carries_codex_structured_reset_timestamp():
    result = parse_result(
        json.dumps(
            {
                "type": "turn.failed",
                "error": {
                    "code": "usage_limit_reached",
                    "resets_at": "2026-09-10T00:00:00Z",
                },
            }
        ),
        1,
    )
    assert result.error.category == "quota"
    assert result.error.reset_at == 1788998400


def test_parse_result_requires_canonical_thread_and_terminal_event():
    missing = parse_result(json.dumps({"type": "turn.completed"}), 0)
    assert not missing.success
    assert missing.error.kind == "invalid_output"
    assert missing.error.code == "invalid_session"

    malformed = parse_result(
        "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "../../auth.json"}),
                json.dumps({"type": "turn.completed"}),
            ]
        ),
        0,
    )
    assert not malformed.success
    assert malformed.provider_session_id is None
    assert malformed.error.kind == "invalid_output"

    native_id = str(uuid4())
    incomplete = parse_result(json.dumps({"type": "thread.started", "thread_id": native_id}), 0)
    assert incomplete.provider_session_id == native_id
    assert incomplete.error.kind == "invalid_output"


@pytest.mark.usefixtures("umask")  # Preparation sets the launcher's own umask.
def test_launcher_keeps_only_session_tree_in_persistent_home(tmp_path, monkeypatch):
    runtime_session_id = str(uuid4())
    run_root = tmp_path / "run" / "firm"
    credentials = run_root / "credentials"
    credentials.mkdir(parents=True)
    auth_source = credentials / "provider-auth"
    auth_source.write_bytes(b'{"tokens":{"access_token":"secret"}}')
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True)
    monkeypatch.setenv("FIRM_STATE_DIR", str(run_root))
    monkeypatch.setenv("FIRM_CREDENTIALS_DIR", str(credentials))
    monkeypatch.setenv("FIRM_SESSIONS_DIR", str(sessions_dir))

    codex_launch._prepare_home(runtime_session_id)

    codex_home = run_root / "harness"
    assert (codex_home / "auth.json").read_bytes() == auth_source.read_bytes()
    assert not (codex_home / "auth.json").is_symlink()
    assert (codex_home / "sessions").is_symlink()
    assert (codex_home / "generated_images").is_symlink()
    persistent = sessions_dir / "sessions" / runtime_session_id
    assert (codex_home / "sessions").resolve() == (persistent / "sessions").resolve()
    assert (codex_home / "generated_images").resolve() == (
        persistent / "generated_images"
    ).resolve()
    assert sorted(persistent.iterdir()) == [
        persistent / "generated_images",
        persistent / "sessions",
    ]


def test_launcher_posts_empty_authenticated_gate_request(monkeypatch):
    seen = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def read(self, _limit):
            return b"{}"

    class Opener:
        def open(self, request, timeout):
            seen["url"] = request.full_url
            seen["data"] = request.data
            seen["authorization"] = request.get_header("Authorization")
            seen["timeout"] = timeout
            return Response()

    monkeypatch.setattr(
        codex_launch.guest_support.urllib.request, "build_opener", lambda *_: Opener()
    )
    assert codex_launch._begin_activation(
        "http://firm.local/activation/start", "activation-secret"
    )
    assert seen == {
        "url": "http://firm.local/activation/start",
        "data": b"",
        "authorization": "Bearer activation-secret",
        "timeout": 10,
    }


def test_structured_rollout_usage_keeps_current_cumulative_highwater_and_compaction_separate():
    events = [
        {
            "type": "firm.telemetry",
            "provider": "codex",
            "usage": {
                "last_token_usage": {"total_tokens": 80_000, "input_tokens": 79_000},
                "total_token_usage": {
                    "input_tokens": 100_000,
                    "cached_input_tokens": 60_000,
                    "output_tokens": 2_000,
                    "reasoning_output_tokens": 500,
                },
                "model_context_window": 258_400,
            },
        },
        {"type": "firm.telemetry", "provider": "codex", "native_compaction": True},
        {
            "type": "firm.telemetry",
            "provider": "codex",
            "usage": {
                "last_token_usage": {"total_tokens": 20_000},
                "total_token_usage": {"input_tokens": 120_000, "output_tokens": 3_000},
                "model_context_window": 258_400,
            },
        },
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 40_000, "cached_input_tokens": 30_000, "output_tokens": 900},
        },
    ]
    observed = parse_usage("\n".join(json.dumps(event) for event in events))
    assert observed.current_context_tokens == 20_000
    assert observed.high_water_context_tokens == 80_000
    assert observed.provider_context_window == 258_400
    assert observed.input_tokens == 40_000
    assert observed.session_input_tokens == 120_000
    assert observed.session_cached_input_tokens == 60_000
    assert observed.native_compactions == 1
    assert observed.source == "codex_rollout"


def test_tool_calls_count_completed_work_items_and_not_the_role_s_own_prose():
    events = [
        {"type": "thread.started", "thread_id": str(uuid4())},
        {
            "type": "item.completed",
            "item": {
                "id": "item_1",
                "type": "command_execution",
                "command": "rm -rf /secret",
                "aggregated_output": "confidential draft",
            },
        },
        # A repeated completion of the same item must not count twice.
        {"type": "item.completed", "item": {"id": "item_1", "type": "command_execution"}},
        {"type": "item.completed", "item": {"id": "item_2", "type": "file_change"}},
        {
            "type": "item.completed",
            "item": {
                "id": "item_3",
                "type": "mcp_tool_call",
                "server": "firm",
                "tool": "send",
                "arguments": {"body": "confidential draft"},
            },
        },
        {"type": "item.completed", "item": {"id": "item_4", "type": "reasoning"}},
        {"type": "item.completed", "item": {"id": "item_5", "type": "agent_message", "text": "Hi"}},
        {"type": "turn.completed"},
    ]
    logs = "\n".join(json.dumps(event) for event in events)
    tally = parse_tool_calls(logs)
    assert tally == {"command_execution": 1, "file_change": 1, "mcp__firm__send": 1}
    assert parse_tool_calls(logs.encode()) == tally
    assert parse_tool_calls("not json\n") == {}
    with pytest.raises(TypeError):
        parse_tool_calls(None)


def test_rollout_image_generation_calls_reach_tool_tally_without_leaking_content(
    tmp_path, capsys
):
    records = [
        {
            "type": "response_item",
            "payload": {
                "type": "image_generation_call",
                "id": "ig_1",
                "revised_prompt": "secret prompt",
                "result": "base64secret",
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "image_generation_end",
                "call_id": "ig_1",
                "saved_path": "/secret/out.png",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "image_gen",
                "call_id": "call_2",
                "arguments": '{"prompt":"secret2"}',
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "image_generation_end",
                "call_id": "call_2",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "call_3",
            },
        },
    ]
    logs = "\n".join(json.dumps(r) for r in records) + "\n"
    (tmp_path / "rollout.jsonl").write_text(logs)
    codex_launch._scan_rollouts(tmp_path, {})
    projected = capsys.readouterr().out
    assert "secret" not in projected
    assert "base64secret" not in projected
    assert "/secret/out.png" not in projected
    assert parse_tool_calls(projected) == {"image_generation": 2}
    assert parse_tool_calls(logs.encode()) == {"image_generation": 2}
    combined = (
        projected
        + json.dumps({"type": "item.completed", "item": {"id": "ig_1", "type": "image_generation"}})
        + "\n"
    )
    assert parse_tool_calls(combined) == {"image_generation": 2}
    assert parse_usage(projected) is None


@pytest.mark.parametrize("invalid", [None, "", "  ", 42, {}, []])
def test_guest_rollout_model_identity_reaches_usage(tmp_path, capsys, invalid):
    records = [
        {"type": "turn_context", "payload": {"model": "gpt-5.6-sol", "cwd": "private"}},
        {"type": "turn_context", "payload": {"model": "gpt-6-astra", "prompt": "secret"}},
        {"type": "turn_context", "payload": {"model": invalid}},
        {"type": "session_meta", "payload": {"model": "not-turn-evidence"}},
    ]
    logs = "\n".join(json.dumps(r) for r in records) + "\n"
    (tmp_path / "rollout.jsonl").write_text(logs)
    codex_launch._scan_rollouts(tmp_path, {})
    projected = capsys.readouterr().out
    assert "private" not in projected and "secret" not in projected
    assert len(projected.splitlines()) == 2
    for observed in (parse_usage(projected), parse_usage(logs.encode())):
        assert observed.resolved_model == "gpt-6-astra"
        assert observed.input_tokens is None
        assert observed.source == "codex_rollout"


def test_guest_rollout_projection_emits_only_structured_numeric_facts():
    projected = guest_support.codex_usage_event(
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"total_tokens": 123, "prompt": "secret"},
                    "total_token_usage": {"input_tokens": 456},
                    "model_context_window": 1_000,
                },
                "message": "untrusted transcript text",
            },
        }
    )
    assert projected == {
        "type": "firm.telemetry",
        "provider": "codex",
        "usage": {
            "last_token_usage": {"total_tokens": 123},
            "total_token_usage": {"input_tokens": 456},
            "model_context_window": 1_000,
        },
    }
    assert guest_support.codex_usage_event(
        {"type": "event_msg", "payload": {"type": "context_compacted"}}
    ) == {"type": "firm.telemetry", "provider": "codex", "native_compaction": True}


def test_codex_rollout_subscription_windows_are_projected_and_parsed():
    record = {
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {},
            "rate_limits": {
                "limit_id": "codex",
                "primary": {
                    "used_percent": 87.5,
                    "window_minutes": 300,
                    "resets_at": 2000,
                },
                "secondary": {
                    "used_percent": 0,
                    "window_minutes": 10080,
                    "resets_at": 3000,
                },
                "credits": {"private": "omitted"},
                "plan_type": "plus",
            },
        },
    }
    projected = guest_support.codex_usage_event(record)
    assert projected == {
        "type": "firm.telemetry",
        "provider": "codex",
        "usage": {"last_token_usage": {}, "total_token_usage": {}},
        "rate_limits": {
            "limit_id": "codex",
            "primary": {"used_percent": 87.5, "resets_at": 2000},
            "secondary": {"used_percent": 0.0, "resets_at": 3000},
        },
    }
    assert parse_subscription(json.dumps(projected)) == SubscriptionObservation(
        event_id="line:0",
        windows=(
            {
                "window": "codex_primary",
                "limit_id": "codex",
                "used_percent": 87.5,
                "resets_at": 2000,
            },
            {
                "window": "codex_secondary",
                "limit_id": "codex",
                "used_percent": 0.0,
                "resets_at": 3000,
            },
        ),
    )


def test_codex_rate_limit_only_token_count_survives_null_usage_info():
    projected = guest_support.codex_usage_event(
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": None,
                "rate_limits": {
                    "limit_id": "codex_other",
                    "primary": {"used_percent": 99, "resets_at": 2000},
                },
            },
        }
    )
    assert projected["rate_limits"] == {
        "limit_id": "codex_other",
        "primary": {"used_percent": 99.0, "resets_at": 2000.0},
    }
    assert parse_subscription(json.dumps(projected)).windows[0]["window"] == (
        "codex_other_primary"
    )


def test_codex_subscription_parser_ignores_missing_rate_limit_snapshots():
    reading = parse_subscription(
        json.dumps({"type": "firm.telemetry", "provider": "codex", "usage": {}})
    )
    assert reading is not None and reading.windows == ()


@pytest.mark.parametrize(
    "limit_id",
    ["\ud800", "codex/primary", "x" * 65, "", 7],
    ids=["surrogate", "slash", "long", "empty", "number"],
)
def test_codex_subscription_keeps_only_a_limit_id_the_guest_would_emit(limit_id):
    line = json.dumps({
        "type": "firm.telemetry",
        "provider": "codex",
        "usage": {},
        "rate_limits": {
            "limit_id": limit_id,
            "primary": {"used_percent": 5, "resets_at": 2000},
        },
    })
    (window,) = parse_subscription(line).windows
    assert window["limit_id"] is None


@pytest.mark.parametrize(
    "limits", [None, {}, {"primary": {"used_percent": True, "resets_at": 2000}}]
)
def test_newer_codex_missing_or_invalid_snapshot_supersedes_older_one(limits):
    first = {
        "type": "firm.telemetry",
        "provider": "codex",
        "usage": {},
        "rate_limits": {
            "limit_id": "codex",
            "primary": {"used_percent": 90, "resets_at": 2000},
        },
    }
    latest = {"type": "firm.telemetry", "provider": "codex", "usage": {}, "rate_limits": limits}
    assert parse_subscription("\n".join([json.dumps(first), json.dumps(latest)])).windows == ()


def test_turn_usage_does_not_claim_rollout_compaction_support():
    observed = parse_usage(
        json.dumps(
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 10, "output_tokens": 2},
            }
        )
    )
    assert observed.current_context_tokens is None
    assert observed.native_compactions is None
    assert observed.source == "codex_turn"
    assert observed.resolved_model is None


def test_guest_rollout_scanner_does_not_lose_a_partial_json_line(tmp_path, capsys):
    rollout = tmp_path / "rollout.jsonl"
    record = json.dumps(
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"last_token_usage": {"total_tokens": 321}},
            },
        }
    ).encode()
    rollout.write_bytes(record[:20])
    offsets = {}
    codex_launch._scan_rollouts(tmp_path, offsets)
    assert capsys.readouterr().out == ""
    with rollout.open("ab") as handle:
        handle.write(record[20:] + b"\n")
    codex_launch._scan_rollouts(tmp_path, offsets)
    emitted = json.loads(capsys.readouterr().out)
    assert emitted["usage"]["last_token_usage"]["total_tokens"] == 321


@pytest.mark.parametrize("invalid", ["permissions", "owner"])
def test_auth_file_requires_private_permissions_and_current_owner(tmp_path, monkeypatch, invalid):
    adapter = provider(tmp_path)
    adapter.validate_credentials()
    if invalid == "permissions":
        adapter.auth_file.chmod(0o644)
    else:
        fstat = os.fstat

        def wrong_owner(fd):
            values = list(fstat(fd))
            values[4] = os.getuid() + 1
            return os.stat_result(values)

        monkeypatch.setattr(os, "fstat", wrong_owner)
    with pytest.raises(ProviderSetupError) as failure:
        adapter.validate_credentials()
    assert (
        failure.value.code == "credential_permissions"
        if invalid == "permissions"
        else failure.value.code == "credential_ownership"
    )
    assert "host-secret" not in str(failure.value)


@pytest.mark.parametrize("text", [{"secret": "private-value"}, ["private-value"], None])
@pytest.mark.parametrize("valid_position", ["before", "after", "absent"])
def test_malformed_agent_message_fails_even_with_other_valid_text(text, valid_position):
    events = [{"type": "thread.started", "thread_id": str(uuid4())}]
    valid = {"type": "item.completed", "item": {"type": "agent_message", "text": "Valid"}}
    malformed = {"type": "item.completed", "item": {"type": "agent_message", "text": text}}
    events.extend(
        [valid, malformed]
        if valid_position == "before"
        else [malformed, valid]
        if valid_position == "after"
        else [malformed]
    )
    events.append({"type": "turn.completed"})
    logs = "\n".join(json.dumps(e) for e in events)
    result = parse_result(logs, 0)
    assert result.success is False
    assert result.final_text is None
    assert result.error.kind == "invalid_output"
    assert "private-value" not in repr(result)
    assert CodexProvider.parse_summary(logs, 0).error == "invalid_output"


@pytest.mark.parametrize("text", [None, ""])
def test_completed_turn_allows_absent_agent_message_or_empty_string(text):
    events = [{"type": "thread.started", "thread_id": str(uuid4())}]
    if text is not None:
        events.append({"type": "item.completed", "item": {"type": "agent_message", "text": text}})
    events.append({"type": "turn.completed"})
    result = parse_result("\n".join(json.dumps(e) for e in events), 0)
    assert result.success
    assert result.final_text == text


@pytest.mark.parametrize("summary", [False, True])
def test_launcher_child_environment_uses_selected_credentials_for_both_paths(
    tmp_path, monkeypatch, summary
):
    from types import SimpleNamespace

    conflicts = (
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CODEX_ACCESS_TOKEN",
        "OPENAI_ORGANIZATION",
        "OPENAI_PROJECT",
        "CODEX_REFRESH_TOKEN_URL_OVERRIDE",
        "CODEX_REVOKE_TOKEN_URL_OVERRIDE",
        "CODEX_APP_SERVER_LOGIN_CLIENT_ID",
    )
    for key in conflicts:
        monkeypatch.setenv(key, "conflicting-value")
    monkeypatch.setenv("FIRM_CODEX_ARGV", '["codex", "exec"]')
    monkeypatch.setenv("FIRM_RUNTIME_SESSION_ID", str(uuid4()))
    monkeypatch.setenv("FIRM_SUMMARY_RUN", "1" if summary else "0")
    monkeypatch.setenv("FIRM_ACTIVATION_TOKEN", "role-token")
    monkeypatch.setenv("FIRM_ACTIVATION_START_URL", "http://firm/start")
    monkeypatch.setenv("FIRM_SUMMARY_TOKEN", "summary-token")
    monkeypatch.setenv("FIRM_SUMMARY_START_URL", "http://firm/summary/start")
    monkeypatch.setenv("CODEX_HOME", "ambient-home")
    monkeypatch.setenv("FIRM_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("FIRM_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("FIRM_PRIVATE_HOME", "/home/agent")
    monkeypatch.setenv("FIRM_RUN_ID", "run-1")
    monkeypatch.setenv("FIRM_GITHUB_URL", "http://firm/github")
    credentials = stage_stub_credential_mirror(tmp_path / "credentials")
    monkeypatch.setenv("FIRM_CREDENTIALS_DIR", str(credentials))
    monkeypatch.setenv("FIRM_CREDENTIALS_URL", "http://firm/credentials")
    monkeypatch.setattr(codex_launch, "_prepare_home", lambda _: None)
    monkeypatch.setattr(codex_launch, "_begin_activation", lambda *_: True)
    seen = {}

    def popen(command, *, env, stdout):
        assert stdout is codex_launch.subprocess.PIPE
        seen.update(env)
        return SimpleNamespace(poll=lambda: 0, returncode=0, stdout=io.BytesIO(b""))

    monkeypatch.setattr(codex_launch.subprocess, "Popen", popen)
    assert codex_launch.main() == 0
    assert not set(conflicts) & seen.keys()
    assert seen["CODEX_HOME"] == str(tmp_path / "harness")
    assert seen["PATH"] == os.environ["PATH"]
    for secret_var in (
        "FIRM_CODEX_ARGV",
        "FIRM_CREDENTIALS_URL",
        "FIRM_RUNTIME_SESSION_ID",
        "FIRM_STATE_DIR",
        "FIRM_SESSIONS_DIR",
        "FIRM_PRIVATE_HOME",
        "FIRM_RUN_ID",
        "FIRM_SUMMARY_TOKEN",
        "FIRM_SUMMARY_START_URL",
        "FIRM_ACTIVATION_START_URL",
    ):
        assert secret_var not in seen
    if summary:
        assert "FIRM_ACTIVATION_TOKEN" not in seen
        assert "FIRM_CREDENTIALS_DIR" not in seen
        assert "FIRM_GITHUB_URL" not in seen
    else:
        assert seen["FIRM_ACTIVATION_TOKEN"] == "role-token"
        assert seen["FIRM_CREDENTIALS_DIR"] == str(credentials)
        assert seen["FIRM_GITHUB_URL"] == "http://firm/github"


@pytest.mark.parametrize(
    "detail",
    [{"code": "authentication_failed"}, {"type": "authentication_error"}, "authentication_failed"],
)
def test_codex_auth_failure_before_thread_start_keeps_classification(detail):
    result = parse_result(json.dumps({"type": "turn.failed", "error": detail}), 1)
    assert not result.success
    assert result.error.category == "auth"


def test_codex_preserves_structured_error_before_generic_turn_failure():
    events = [
        {"type": "error", "error": {"code": "authentication_failed", "message": "private"}},
        {"type": "turn.failed", "error": {"message": "private"}},
    ]
    result = parse_result("\n".join(json.dumps(e) for e in events), 1)
    assert result.error.category == "auth"
    assert "private" not in repr(result)


REFUSED_NOTICE = "workspace routing discovery unauthorized (401)"


def _refused_stream(*tail):
    # The first two lines are as a real `codex exec --json` emitted them with a refused
    # login. The failure event's shape is inferred: the message text is recorded from run 04.
    events = [
        {"type": "thread.started", "thread_id": "01a22306-6056-77d1-b476-6322486ecfe5"},
        {"type": "turn.started"},
        *tail,
    ]
    return "\n".join(json.dumps(e) for e in events)


@pytest.mark.parametrize(
    "tail",
    [
        [{"type": "turn.failed", "error": {"message": REFUSED_NOTICE}}],
        [{"type": "error", "message": REFUSED_NOTICE}, {"type": "turn.failed", "error": {}}],
        [
            {"type": "error", "message": REFUSED_NOTICE},
            {"type": "turn.failed", "error": {"message": REFUSED_NOTICE}},
        ],
    ],
)
def test_codex_terminal_login_refusal_is_an_auth_failure_without_the_text(tail):
    result = parse_result(_refused_stream(*tail), 1)
    assert not result.success
    assert (result.error.category, result.error.code) == ("auth", "unauthorized")
    assert REFUSED_NOTICE not in repr(result)


@pytest.mark.parametrize(
    "tail",
    [
        [{"type": "turn.failed", "error": {"message": "turn timed out after 401 ms"}}],
        [{"type": "turn.failed", "error": {"message": f"MCP server firm: {REFUSED_NOTICE}"}}],
        [{"type": "turn.failed", "error": {"message": REFUSED_NOTICE + " again"}}],
        [
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": REFUSED_NOTICE},
            },
            {"type": "turn.failed", "error": {"message": "boom"}},
        ],
    ],
)
def test_codex_other_failure_text_stays_unclassified(tail):
    result = parse_result(_refused_stream(*tail), 1)
    assert (result.error.category, result.error.code) == ("unknown", None)


def test_codex_structured_code_wins_over_the_refusal_notice():
    error = {"code": "usage_limit_reached", "message": REFUSED_NOTICE}
    event = {"type": "turn.failed", "error": error}
    assert parse_result(_refused_stream(event), 1).error.code == "usage_limit_reached"


def test_codex_non_terminal_refusal_notice_does_not_fail_a_completed_turn():
    tail = [
        {"type": "error", "message": REFUSED_NOTICE},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
        {"type": "turn.completed"},
    ]
    assert parse_result(_refused_stream(*tail), 0).success


def test_launcher_never_interleaves_native_lines_with_rollout_telemetry(
    tmp_path, monkeypatch, capsys
):
    from types import SimpleNamespace

    # Native lines far larger than PIPE_BUF, written while rollout telemetry is emitted.
    native = [
        {"type": "thread.started", "thread_id": str(uuid4())},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "n" * 20_000}},
        {"type": "turn.completed", "usage": {"input_tokens": 1}},
    ]
    rollout = tmp_path / "rollout.jsonl"
    record = {
        "type": "event_msg",
        "payload": {"type": "token_count", "info": {"last_token_usage": {"total_tokens": 7}}},
    }
    polls = iter([None, None, 0])

    def popen(command, *, env, stdout):
        rollout.write_text("\n".join([json.dumps(record)] * 50) + "\n")
        stream = io.BytesIO(b"".join(json.dumps(e).encode() + b"\n" for e in native))
        return SimpleNamespace(
            poll=lambda: next(polls, 0), returncode=0, stdout=stream, send_signal=lambda _: None
        )

    monkeypatch.setattr(codex_launch.subprocess, "Popen", popen)
    monkeypatch.setattr(codex_launch.time, "sleep", lambda _: None)
    assert codex_launch._run_process(["codex", "exec"], tmp_path) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == len(native) + 50
    events = [json.loads(line) for line in lines]
    assert sum(event.get("type") == "firm.telemetry" for event in events) == 50
    assert parse_result("\n".join(lines), 0).final_text == "n" * 20_000


def test_summary_spec_resolves_model_aliases_like_role_specs(tmp_path):
    request = SummaryLaunch(
        "summary-" + uuid4().hex[:32], "derive this", 30, provider="codex", model="terra",
        effort="medium", start_url="http://firm/summary/start", start_token="secret",
    )
    command = json.loads(provider(tmp_path).build_summary_spec(request, Layout()).env[
        "FIRM_CODEX_ARGV"
    ])
    assert command[command.index("--model") + 1] == "gpt-6.1-terra"


def test_launcher_setup_failure_is_local_and_opens_no_shared_hold():
    result = parse_result(
        json.dumps({"type": "firm.launch_failed", "kind": "launcher_setup"}), 71
    )
    assert result.error.kind == "launcher_setup"
    assert result.error.category == "unknown"


def test_launch_failure_after_a_changed_session_names_no_session():
    result = parse_result("\n".join(json.dumps(event) for event in [
        {"type": "thread.started", "thread_id": "11111111-1111-4111-8111-111111111111"},
        {"type": "thread.started", "thread_id": "22222222-2222-4222-8222-222222222222"},
        {"type": "firm.launch_failed", "kind": "launcher_setup"},
    ]), 71)
    assert result.error.kind == "launcher_setup"
    assert result.provider_session_id is None


def test_role_and_summary_specs_stage_the_guest_helper(tmp_path):
    adapter = provider(tmp_path)
    role = adapter.build_spec(
        RoleLaunchRequest(
            invocation=invocation(), role_id="r", run_id="run", mcp_url="http://firm/mcp",
            provider_session_id=None, offered_tools=tuple(TOOL_DESCRIPTIONS),
        ),
        layout=Layout(),
    )
    summary = adapter.build_summary_spec(
        SummaryLaunch("s-" + uuid4().hex, "x", 30, provider="codex",
                      start_url="http://firm/summary/start", start_token="t"),
        Layout(),
    )
    for spec in (role, summary):
        assert spec.secrets["guest-support"] == Path(guest_support.__file__).read_bytes()
