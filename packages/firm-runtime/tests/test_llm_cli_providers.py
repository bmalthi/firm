"""Each provider's shim end to end against the broker: a fresh run, a resumed
one, its staged credentials, scrubbed environment and private CLI state.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

from llm_cli_test_support import (
    LoopbackBroker,
    llm_runtime,
    prepare_guest,
    run_shim,
    write_fake_exe,
)

from firm_runtime.guest import llm_cli
from firm_runtime.prompt_resources import prompt
from firm_runtime.store import OWNER


@contextmanager
def _provider_guest(tmp_path, provider, cli):
    """A started firm, its broker, and a guest whose real ``provider`` CLI is ``cli``."""
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(fake_bin, provider, cli)
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    with LoopbackBroker(runtime) as broker:
        state_dir, _creds_dir, sessions_dir, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        yield SimpleNamespace(
            runtime=runtime,
            founder=founder,
            state_dir=state_dir,
            sessions_dir=sessions_dir,
            bin_dir=bin_dir,
            env=env,
        )


def _claude_cli(record):
    return f"""
import json, os, sys
from pathlib import Path
rec_path = Path({json.dumps(str(record))})
seen = json.loads(rec_path.read_text()) if rec_path.exists() else []
cfg_dir = Path(os.environ["CLAUDE_CONFIG_DIR"])
assert os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") == "claude-oauth-token"
assert not (cfg_dir / ".credentials.json").exists()
instr_idx = sys.argv.index("--system-prompt-file") + 1
instructions = Path(sys.argv[instr_idx]).read_text()
seen.append({{
    "argv": sys.argv[1:],
    "env_scrubbed": {{
        "FIRM_LLM_CHILD": os.environ.get("FIRM_LLM_CHILD"),
        "FIRM_ACTIVATION_TOKEN": os.environ.get("FIRM_ACTIVATION_TOKEN"),
        "FIRM_GITHUB_URL": os.environ.get("FIRM_GITHUB_URL"),
        "GH_TOKEN": os.environ.get("GH_TOKEN"),
        "ANTHROPIC_API_KEY": os.environ.get("ANTHROPIC_API_KEY"),
    }},
    "instructions": instructions,
    "rm_prompt_off": os.environ.get("CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS"),
    "projects_is_symlink": (cfg_dir / "projects").is_symlink(),
}})
rec_path.write_text(json.dumps(seen))
(cfg_dir / "projects" / "turn.txt").write_text("turn-" + str(len(seen)))
sess = "11111111-1111-4111-8111-111111111111"
print(json.dumps({{"type": "system", "subtype": "init", "session_id": sess}}))
print(json.dumps({{
    "type": "assistant",
    "message": {{
        "id": "m1", "model": "claude-opus", "usage": {{"input_tokens": 11, "output_tokens": 5}}
    }},
}}))
print(json.dumps({{
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "session_id": sess,
    "result": f"claude answer {{len(seen)}}",
    "usage": {{"input_tokens": 11, "output_tokens": 5}},
}}))
"""


def _codex_cli(record):
    return f"""
import json, os, sys
from pathlib import Path
rec_path = Path({json.dumps(str(record))})
seen = json.loads(rec_path.read_text()) if rec_path.exists() else []
codex_home = Path(os.environ["CODEX_HOME"])
auth_data = json.loads((codex_home / "auth.json").read_text())
assert auth_data["tokens"]["access_token"] == "codex-access"
instr_arg = [a for a in sys.argv if a.startswith("model_instructions_file=")][0]
instr_path = json.loads(instr_arg.split("=", 1)[1])
instructions = Path(instr_path).read_text()
seen.append({{
    "argv": sys.argv[1:],
    "env_scrubbed": {{
        "FIRM_LLM_CHILD": os.environ.get("FIRM_LLM_CHILD"),
        "OPENAI_API_KEY": os.environ.get("OPENAI_API_KEY"),
        "GH_TOKEN": os.environ.get("GH_TOKEN"),
    }},
    "instructions": instructions,
    "sessions_is_symlink": (codex_home / "sessions").is_symlink(),
    "images_is_symlink": (codex_home / "generated_images").is_symlink(),
}})
rec_path.write_text(json.dumps(seen))
rollout = codex_home / "sessions" / "rollout-1.jsonl"
n = len(seen)
with rollout.open("a") as fh:
    fh.write(json.dumps({{"type": "turn_context", "payload": {{"model": "gpt-6.1-sol"}}}}) + "\\n")
    fh.write(json.dumps({{
        "type": "event_msg",
        "payload": {{
            "type": "token_count",
            "info": {{
                "last_token_usage": {{
                    "input_tokens": 20, "cached_input_tokens": 4, "output_tokens": 9
                }},
                "total_token_usage": {{
                    "input_tokens": 20 * n, "cached_input_tokens": 4 * n, "output_tokens": 9 * n
                }},
            }},
        }},
    }}) + "\\n")
tid = "22222222-2222-4222-8222-222222222222"
print(json.dumps({{"type": "thread.started", "thread_id": tid}}))
print(json.dumps({{
    "type": "item.completed",
    "item": {{"id": "i1", "type": "agent_message", "text": f"codex answer {{n}}"}},
}}))
print(json.dumps({{
    "type": "turn.completed",
    "usage": {{"input_tokens": 20, "cached_input_tokens": 4, "output_tokens": 9}},
}}))
"""


def _agy_cli(record):
    return f"""
import json, os, sys
from pathlib import Path
rec_path = Path({json.dumps(str(record))})
seen = json.loads(rec_path.read_text()) if rec_path.exists() else []
home = Path(os.environ["HOME"])
auth_data = json.loads((home / ".gemini/antigravity-cli/antigravity-oauth-token").read_text())
assert auth_data["token"]["access_token"] == "synthetic-access"
settings = json.loads((home / ".gemini/antigravity-cli/settings.json").read_text())
agent_idx = sys.argv.index("--agent") + 1
agent_name = sys.argv[agent_idx]
agent_md = (home / ".gemini/config/agents" / f"{{agent_name}}.md").read_text()
stdin_line = json.loads(sys.stdin.readline())
seen.append({{
    "argv": sys.argv[1:],
    "stdin": stdin_line,
    "settings": settings,
    "agent_md": agent_md,
    "env_keys": sorted(os.environ.keys()),
    "conversations_is_symlink": (home / ".gemini/antigravity-cli/conversations").is_symlink(),
    "brain_is_symlink": (home / ".gemini/antigravity-cli/brain").is_symlink(),
}})
rec_path.write_text(json.dumps(seen))
conv_id = "agy-conv-1"
(home / ".gemini/antigravity-cli/conversations" / f"{{conv_id}}.db").write_text("sqlite-bytes")
print(json.dumps({{
    "event": "init", "conversation_id": conv_id, "init": {{"model": "gemini-4-hydrogen-high"}}
}}))
print(json.dumps({{
    "event": "step_update",
    "step_update": {{"conversation_id": conv_id, "step_index": 0, "step_type": "agent_response"}},
}}))
print(json.dumps({{
    "event": "result",
    "result": {{
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": f"agy answer {{len(seen)}}",
        "usage": {{"input_tokens": 14, "output_tokens": 6}},
    }},
}}))
"""


def test_claude_fresh_and_resumed_runs_scrub_the_env_and_keep_projects_private(tmp_path):
    record = tmp_path / "claude-seen.json"
    with _provider_guest(tmp_path, "claude", _claude_cli(record)) as guest:
        # Deliver owner mail so finished calls include a controls_notice on stderr.
        guest.runtime.owner.send_mail(
            OWNER, [guest.founder.employee_id], "Please check mail.", request_id="m1"
        )

        # Fresh run with --system-prompt, then a resume with --tools "".
        r1 = run_shim(
            guest.bin_dir,
            "claude",
            ["-p", "--effort", "high", "--system-prompt", "Be concise.", "Inspect repo"],
            guest.env,
        )
        assert r1.returncode == 0, r1.stderr
        assert r1.stdout == "claude answer 1\n"
        assert "firm: session 11111111-1111-4111-8111-111111111111" in r1.stderr
        assert "New mail:" in r1.stderr
        assert list((guest.state_dir / "llm").iterdir()) == []

        r2 = run_shim(
            guest.bin_dir,
            "claude",
            ["-p", "--tools", "", "--resume", "11111111-1111-4111-8111-111111111111", "More"],
            guest.env,
        )
        assert r2.returncode == 0, r2.stderr
        assert r2.stdout == "claude answer 2\n"
        turn_file = guest.sessions_dir / "cli" / "claude" / "projects" / "turn.txt"
        assert turn_file.read_text() == "turn-2"

    claude_calls = json.loads(record.read_text())
    assert claude_calls[0]["rm_prompt_off"] == "1"
    assert claude_calls[1]["rm_prompt_off"] == "1"
    assert claude_calls[0]["env_scrubbed"] == {
        "FIRM_LLM_CHILD": "1",
        "FIRM_ACTIVATION_TOKEN": None,
        "FIRM_GITHUB_URL": None,
        "GH_TOKEN": None,
        "ANTHROPIC_API_KEY": None,
    }
    assert "Workflow" in claude_calls[0]["argv"]
    assert "--effort" in claude_calls[0]["argv"]
    assert claude_calls[0]["argv"][claude_calls[0]["argv"].index("--effort") + 1] == "high"
    assert "Be concise." in claude_calls[0]["instructions"]
    assert claude_calls[0]["instructions"].startswith(prompt("runtime_llm.md"))
    tools_idx = claude_calls[1]["argv"].index("--tools")
    assert claude_calls[1]["argv"][tools_idx + 1] == ""
    assert "--resume" in claude_calls[1]["argv"]


def test_codex_fresh_and_resumed_runs_record_each_turns_own_usage(tmp_path):
    record = tmp_path / "codex-seen.json"
    with _provider_guest(tmp_path, "codex", _codex_cli(record)) as guest:
        # Fresh run, then a --no-tools resume that reads incremental rollout telemetry.
        c1 = run_shim(
            guest.bin_dir, "codex", ["exec", "--effort", "high", "Summarize git log"], guest.env
        )
        assert c1.returncode == 0, c1.stderr
        assert c1.stdout == "codex answer 1\n"
        assert "firm: session 22222222-2222-4222-8222-222222222222" in c1.stderr
        assert list((guest.state_dir / "llm").iterdir()) == []

        c2 = run_shim(
            guest.bin_dir,
            "codex",
            [
                "exec",
                "-C",
                str(tmp_path),
                "resume",
                "--no-tools",
                "22222222-2222-4222-8222-222222222222",
                "And tests",
            ],
            guest.env,
        )
        assert c2.returncode == 0, c2.stderr
        assert c2.stdout == "codex answer 2\n"
        codex_home = guest.sessions_dir / "cli" / "codex"
        assert (codex_home / "sessions" / "rollout-1.jsonl").exists()
        assert (codex_home / "generated_images").is_dir()

        # The resumed run records its last_token_usage (20), not the cumulative 40.
        with guest.runtime.store.read() as db:
            codex_rows = db.execute(
                "SELECT input_tokens,cached_input_tokens,output_tokens FROM summary_runs "
                "WHERE kind='llm' AND provider='codex' ORDER BY started_at"
            ).fetchall()
        assert [tuple(r) for r in codex_rows] == [(20, 4, 9), (20, 4, 9)]

    codex_calls = json.loads(record.read_text())
    assert codex_calls[0]["env_scrubbed"] == {
        "FIRM_LLM_CHILD": "1",
        "OPENAI_API_KEY": None,
        "GH_TOKEN": None,
    }
    assert codex_calls[0]["sessions_is_symlink"] is True
    assert codex_calls[0]["images_is_symlink"] is True
    assert "features.image_generation=true" in codex_calls[0]["argv"]
    assert "features.apps=false" in codex_calls[0]["argv"]
    assert "--dangerously-bypass-approvals-and-sandbox" in codex_calls[0]["argv"]
    assert 'model_reasoning_effort="high"' in codex_calls[0]["argv"]
    assert "-C" in codex_calls[1]["argv"]
    assert codex_calls[1]["argv"].index("-C") < codex_calls[1]["argv"].index("exec")
    assert "resume" in codex_calls[1]["argv"]
    assert "features.shell_tool=false" in codex_calls[1]["argv"]
    assert "features.image_generation=false" in codex_calls[1]["argv"]
    assert "--dangerously-bypass-approvals-and-sandbox" not in codex_calls[1]["argv"]


def test_agy_fresh_strict_and_resumed_runs_use_their_own_tool_lists(tmp_path):
    record = tmp_path / "agy-seen.json"
    with _provider_guest(tmp_path, "agy", _agy_cli(record)) as guest:
        # Fresh run in strict mode (--tools ""), then a resume with a custom tool list.
        a1 = run_shim(
            guest.bin_dir,
            "agy",
            ["-p", "--tools", "", "--system-prompt", "Extra rule.", "Answer directly"],
            guest.env,
        )
        assert a1.returncode == 0, a1.stderr
        assert a1.stdout == "agy answer 1\n"
        assert "firm: session agy-conv-1" in a1.stderr
        assert list((guest.state_dir / "llm").iterdir()) == []
        agy_home = guest.sessions_dir / "cli" / "agy"
        assert (agy_home / "conversations" / "agy-conv-1.db").is_file()
        assert (agy_home / "brain").is_dir()

        a2 = run_shim(
            guest.bin_dir,
            "agy",
            ["-p", "--tools", "view_file,grep_search", "--resume", "agy-conv-1", "Follow up"],
            guest.env,
        )
        assert a2.returncode == 0, a2.stderr
        assert a2.stdout == "agy answer 2\n"

    assert "generate_image" in llm_cli.AGY_NATIVE_TOOLS
    agy_calls = json.loads(record.read_text())
    model_idx = agy_calls[0]["argv"].index("--model") + 1
    assert agy_calls[0]["argv"][model_idx] == "gemini-4-neon-medium"
    assert agy_calls[0]["settings"]["toolPermission"] == "strict"
    assert "run_command(*)" in agy_calls[0]["settings"]["permissions"]["deny"]
    assert "tools: []" in agy_calls[0]["agent_md"]
    assert "Extra rule." in agy_calls[0]["agent_md"]
    assert "FIRM_ACTIVATION_TOKEN" not in agy_calls[0]["env_keys"]
    assert "GH_TOKEN" not in agy_calls[0]["env_keys"]
    assert "FIRM_LLM_CHILD" in agy_calls[0]["env_keys"]
    assert "--conversation" in agy_calls[1]["argv"]
    assert agy_calls[1]["stdin"] == {"event": "user", "message": {"content": "Follow up"}}
    assert agy_calls[1]["settings"]["toolPermission"] == "always-proceed"
    assert agy_calls[1]["brain_is_symlink"] is True
    assert 'tools: ["view_file", "grep_search"]' in agy_calls[1]["agent_md"]
