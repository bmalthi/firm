"""Guest LLM CLI shims (`claude`, `codex`, `agy`): installation, local guards,
secret scrubbing, cleanup, cancellation and settlement through the broker.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess

import pytest
from llm_cli_test_support import (
    LoopbackBroker,
    llm_runtime,
    prepare_guest,
    run_main,
    run_shim,
    write_fake_exe,
)

from firm_runtime.guest import llm_cli


def test_install_shims_layout_permissions_and_symlink_guards(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    creds_dir = tmp_path / "creds"
    private_home = tmp_path / "private"
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    bin_dir = llm_cli.install_shims(state_dir, creds_dir, private_home, "http://127.0.0.1:8765/llm/")
    assert bin_dir == state_dir / "bin"
    assert stat.S_IMODE(bin_dir.stat().st_mode) == 0o700

    cfg_path = state_dir / "llm-config.json"
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg == {
        "llm_url": "http://127.0.0.1:8765/llm",
        "credentials_url": "http://127.0.0.1:8765/credentials",
        "credentials_dir": str(creds_dir),
        "state_dir": str(state_dir),
        "private_home": str(private_home),
    }

    for provider in ("claude", "codex", "agy"):
        shim = bin_dir / provider
        assert stat.S_IMODE(shim.stat().st_mode) == 0o700
        text = shim.read_text(encoding="utf-8")
        assert f"--config '{cfg_path}' {provider} \"$@\"" in text or (
            f"--config {cfg_path} {provider} \"$@\"" in text
        )

    assert os.environ["PATH"] == f"{bin_dir}:/usr/bin:/bin"
    # Second install does not duplicate bin_dir on PATH.
    llm_cli.install_shims(state_dir, creds_dir, private_home, "http://127.0.0.1:8765/llm")
    assert os.environ["PATH"].split(os.pathsep).count(str(bin_dir)) == 1

    # Reject relative paths and symlinks.
    with pytest.raises(ValueError, match="absolute"):
        llm_cli.install_shims("rel/state", creds_dir, private_home, "http://127.0.0.1:8765/llm")
    with pytest.raises(ValueError, match="end in /llm"):
        llm_cli.install_shims(state_dir, creds_dir, private_home, "http://127.0.0.1:8765/other")

    symlink_target = tmp_path / "target-file"
    symlink_target.write_text("x", encoding="utf-8")
    (bin_dir / "claude").unlink()
    (bin_dir / "claude").symlink_to(symlink_target)
    with pytest.raises(ValueError, match="regular file"):
        llm_cli.install_shims(state_dir, creds_dir, private_home, "http://127.0.0.1:8765/llm")


def test_local_guards_help_version_and_validation(tmp_path):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    for cli in ("claude", "codex", "agy"):
        write_fake_exe(
            fake_bin,
            cli,
            (
                "import json, os, sys\n"
                "print(json.dumps({'argv': sys.argv[1:], "
                "'firm_vars': sorted(k for k in os.environ if k.startswith('FIRM_')), "
                "'gh': os.environ.get('GH_TOKEN')}))\n"
            ),
        )

    _state_dir, creds_dir, _private_home, bin_dir, env = prepare_guest(
        tmp_path,
        "missing-token-ignored-for-help",
        "http://127.0.0.1:9/llm",
        fake_bin=fake_bin,
    )
    # Remove activation-token to verify --help / --version do not hit broker or credentials.
    (creds_dir / "activation-token").unlink()

    for provider, flag in (
        ("claude", "--help"),
        ("claude", "--version"),
        ("codex", "help"),
        ("agy", "-V"),
    ):
        res = run_shim(bin_dir, provider, [flag], env)
        assert res.returncode == 0, res.stderr
        payload = json.loads(res.stdout)
        assert payload["argv"] == [flag]
        assert payload["firm_vars"] == []
        assert payload["gh"] is None

    # Nested child guard.
    nested = run_shim(bin_dir, "claude", ["-p", "hello"], {**env, "FIRM_LLM_CHILD": "1"})
    assert nested.returncode == 2
    assert "nested LLM CLI calls are disabled" in nested.stderr

    # Model override rejection across providers.
    for provider, bad_args in (
        ("claude", ["-p", "--model", "haiku", "hi"]),
        ("claude", ["-p", "-m", "opus", "hi"]),
        ("claude", ["-p", "--model=sonnet", "hi"]),
        ("codex", ["exec", "--model", "gpt-5", "hi"]),
        ("codex", ["exec", '-c', 'model="o3"', "hi"]),
        ("agy", ["-p", "--model=gemini-4-hydrogen-low", "hi"]),
    ):
        res = run_shim(bin_dir, provider, bad_args, env)
        assert res.returncode == 2, (provider, bad_args)
        assert "model selection is managed by the firm" in res.stderr

    # MCP override rejection.
    for provider, bad_args in (
        ("claude", ["-p", "--mcp-config", "mcp.json", "hi"]),
        ("claude", ["-p", "--strict-mcp-config", "hi"]),
        ("codex", ["exec", "-c", "mcp_servers={}", "hi"]),
        ("codex", ["exec", "-c", "mcp_servers.foo.command=true", "hi"]),
        ("agy", ["-p", "--mcp-config=foo.json", "hi"]),
    ):
        res = run_shim(bin_dir, provider, bad_args, env)
        assert res.returncode == 2, (provider, bad_args)
        assert "MCP configuration is managed by the firm" in res.stderr

    # Interactive mode rejection.
    for provider, bad_args in (
        ("claude", ["hello"]),
        ("claude", []),
        ("codex", []),
        ("codex", ["chat", "hello"]),
        ("agy", ["hello"]),
    ):
        res = run_shim(bin_dir, provider, bad_args, env)
        assert res.returncode == 2, (provider, bad_args)
        assert "interactive mode is unavailable" in res.stderr

    # Unknown agy session refused before hitting broker.
    unknown_agy = run_shim(bin_dir, "agy", ["-p", "--resume", "missing-conv-1", "hi"], env)
    assert unknown_agy.returncode == 2
    assert "unknown agy session" in unknown_agy.stderr

    assert llm_cli._agy_native_model("gemini-4-neon", "high") == "gemini-4-neon-high"
    assert llm_cli._agy_native_model("gemini-4-hydrogen", "xhigh") == "gemini-4-carbon-high"
    assert llm_cli._agy_native_model("gemini-4-carbon", "medium") == "gemini-4-carbon-medium"

    # Codex exec -C /dir resume SESSION_ID puts -C in pre_exec and detects resumed=True.
    parsed = llm_cli._validate_and_parse(
        "codex", ["exec", "-C", "/tmp/work", "resume", "sess-1", "continue"]
    )
    assert isinstance(parsed, dict)
    assert parsed["resumed"] is True
    assert parsed["pre_exec"] == ["-C", "/tmp/work"]
    assert parsed["post_exec"] == ["sess-1", "continue"]


def test_shim_cleans_run_dir_on_failure_restores_oauth_and_handles_refusals(
    tmp_path, monkeypatch
):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(
        fake_bin,
        "claude",
        """
import json, sys
print(json.dumps({
    "type": "result", "subtype": "error_during_execution", "is_error": True, "result": "boom"
}))
sys.exit(1)
""",
    )

    runtime, founder = llm_runtime(tmp_path, llm_config={"enabled": False})
    with LoopbackBroker(runtime) as broker:
        _state_dir, _creds_dir, _private, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        # With [llm] enabled = false -> exit 2
        disabled = run_shim(bin_dir, "claude", ["-p", "hi"], env)
        assert disabled.returncode == 2
        assert "LLM CLI tools are disabled" in disabled.stderr

    # Re-enable with working config, test failed child exit cleans run_dir.
    runtime2, founder2 = llm_runtime(tmp_path / "r2")
    with LoopbackBroker(runtime2) as broker2:
        state_dir2, creds_dir2, _private_home2, bin_dir2, env2 = prepare_guest(
            tmp_path / "r2", founder2.token, broker2.llm_url, fake_bin=fake_bin
        )
        # Also verify CLAUDE_CODE_OAUTH_TOKEN is restored when invoking main() in-process.
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "caller-prior-token")
        rc = run_main(
            fake_bin, "--config", str(state_dir2 / "llm-config.json"), "claude", "-p", "fail"
        )
        assert rc != 0
        assert os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") == "caller-prior-token"
        assert list((state_dir2 / "llm").iterdir()) == []

        # Bad activation token -> exit 75
        (creds_dir2 / "activation-token").write_text("bad-token\n", encoding="utf-8")
        expired = run_shim(bin_dir2, "claude", ["-p", "hi"], env2)
        assert expired.returncode == 75
        assert "exist only during your work period" in expired.stderr
        assert list((state_dir2 / "llm").iterdir()) == []


def test_cross_provider_env_scrubbing_and_safe_stdin(tmp_path):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(
        fake_bin,
        "claude",
        """
import json, sys
sess = "11111111-1111-4111-8111-111111111111"
stdin_data = sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "session_id": sess}))
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "session_id": sess,
    "result": "claude:" + repr(stdin_data),
}))
""",
    )
    write_fake_exe(
        fake_bin,
        "codex",
        """
import json, os, sys
if sys.argv[1:] == ["--help"]:
    print(json.dumps({
        "oauth": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"),
        "cfg": os.environ.get("CLAUDE_CONFIG_DIR"),
        "gemini": os.environ.get("GEMINI_API_KEY"),
    }))
    sys.exit(0)
stdin_data = sys.stdin.read()
env_seen = {
    "oauth": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"),
    "cfg": os.environ.get("CLAUDE_CONFIG_DIR"),
    "gemini": os.environ.get("GEMINI_API_KEY"),
    "stdin": stdin_data,
}
print(json.dumps({"type": "thread.started", "thread_id": "22222222-2222-4222-8222-222222222222"}))
print(json.dumps({
    "type": "item.completed",
    "item": {"id": "i1", "type": "agent_message", "text": json.dumps(env_seen)},
}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}))
""",
    )
    write_fake_exe(
        fake_bin,
        "agy",
        """
import json, os, sys
payload = json.loads(sys.stdin.readline())
print(json.dumps({"event": "init", "conversation_id": "a-1", "init": {"model": "m"}}))
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": "a-1",
        "status": "SUCCESS",
        "response": "agy:" + payload["message"]["content"],
    },
}))
""",
    )

    runtime, founder = llm_runtime(tmp_path, max_active=2)
    with LoopbackBroker(runtime) as broker:
        _state_dir, _creds_dir, _private, bin_dir, env = prepare_guest(
            tmp_path,
            founder.token,
            broker.llm_url,
            fake_bin=fake_bin,
            base_env={
                "CLAUDE_CODE_OAUTH_TOKEN": "parent-claude-token",
                "CLAUDE_CONFIG_DIR": "/tmp/parent-claude-dir",
                "GEMINI_API_KEY": "parent-gemini-key",
            },
        )

        # --help scrubs parent Claude env vars and cloud keys
        h = run_shim(bin_dir, "codex", ["--help"], env)
        assert h.returncode == 0
        assert json.loads(h.stdout) == {"oauth": None, "cfg": None, "gemini": None}

        # Redirected shell while-read loop does not lose remaining lines to codex exec
        list_file = tmp_path / "items.txt"
        list_file.write_text("first\nsecond\n", encoding="utf-8")
        loop_cmd = (
            f'while IFS= read -r line; do {bin_dir}/codex exec "check $line"; '
            f"done < {list_file}"
        )
        loop_proc = subprocess.run(
            ["/bin/sh", "-c", loop_cmd],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert loop_proc.returncode == 0, loop_proc.stderr
        items = [json.loads(line) for line in loop_proc.stdout.strip().splitlines()]
        assert items == [
            {"oauth": None, "cfg": None, "gemini": None, "stdin": ""},
            {"oauth": None, "cfg": None, "gemini": None, "stdin": ""},
        ]

        # Open idle pipe passed to positional invocations must not hang
        for provider, args in (
            ("claude", ["-p", "hello"]),
            ("codex", ["exec", "hello"]),
            ("agy", ["-p", "hello"]),
        ):
            r_fd, w_fd = os.pipe()
            try:
                proc = subprocess.run(
                    [str(bin_dir / provider), *args],
                    env=env,
                    stdin=r_fd,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                assert proc.returncode == 0, (provider, proc.stderr)
            finally:
                os.close(r_fd)
                os.close(w_fd)


def test_signal_stops_the_child_through_the_self_pipe(tmp_path):
    import signal
    import time

    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    pid_file = tmp_path / "child.pid"
    write_fake_exe(
        fake_bin,
        "claude",
        f"""
import os, time
from pathlib import Path
Path({json.dumps(str(pid_file))}).write_text(str(os.getpid()))
time.sleep(60)
""",
    )
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    with LoopbackBroker(runtime) as broker:
        state_dir, _creds, _private, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        shim = subprocess.Popen(
            [str(bin_dir / "claude"), "-p", "wait"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 15
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert pid_file.exists(), shim.stderr.read() if shim.poll() is not None else ""
            child = int(pid_file.read_text())
            shim.send_signal(signal.SIGTERM)
            _out, err = shim.communicate(timeout=15)
        finally:
            if shim.poll() is None:
                shim.kill()
                shim.communicate()
        assert shim.returncode == 75, err
        assert "was cancelled" in err
        with pytest.raises(ProcessLookupError):
            os.kill(child, 0)
        assert list((state_dir / "llm").iterdir()) == []
    with runtime.store.read() as db:
        row = db.execute("SELECT state,reason FROM summary_runs WHERE kind='llm'").fetchone()
    assert tuple(row) == ("unavailable", "cancelled")


def test_child_is_spawned_before_any_runner_thread_starts(tmp_path, monkeypatch):
    import threading

    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(
        fake_bin,
        "claude",
        """
import json
sess = "11111111-1111-4111-8111-111111111111"
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "session_id": sess, "result": "ok"}))
""",
    )
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    seen = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        seen.append(sorted(thread.name for thread in threading.enumerate()))
        return real_popen(*args, **kwargs)

    with LoopbackBroker(runtime) as broker:
        state_dir, _creds, _private, _bin_dir, _env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        monkeypatch.setattr(llm_cli.subprocess, "Popen", popen)
        rc = run_main(fake_bin, "--config", str(state_dir / "llm-config.json"), "claude", "-p", "x")
    assert rc == 0
    (names,) = seen
    assert not any(name.endswith(("(_poll)", "(heartbeat_loop)")) for name in names)


def test_local_setup_failure_still_settles_the_run(tmp_path):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(fake_bin, "codex", "raise SystemExit('must not run')\n")
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    with LoopbackBroker(runtime) as broker:
        state_dir, _creds, private_home, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (private_home / ".firm").mkdir()
        (private_home / ".firm" / "cli").symlink_to(elsewhere, target_is_directory=True)
        result = run_shim(bin_dir, "codex", ["exec", "hi"], env)
        assert result.returncode == 1, result.stderr
        assert "could not be prepared" in result.stderr
        assert list((state_dir / "llm").iterdir()) == []
    with runtime.store.read() as db:
        row = db.execute("SELECT state,reason FROM summary_runs WHERE kind='llm'").fetchone()
    assert tuple(row) == ("unavailable", "launcher_setup")
    assert list(elsewhere.iterdir()) == []


_STUB_MIRROR = """
from pathlib import Path


class MirrorUnavailable(Exception):
    pass


class CredentialMirror:
    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        {enter}

    def __exit__(self, *args):
        Path({record!r}).write_text("exited")

    def start_polling(self):
        pass
"""


def _stub_mirror(creds_dir, record, *, available):
    enter = "return self" if available else "raise MirrorUnavailable"
    (creds_dir / "credential-mirror").write_text(
        _STUB_MIRROR.format(enter=enter, record=str(record)), encoding="utf-8"
    )


def _llm_row(runtime):
    with runtime.store.read() as db:
        row = db.execute("SELECT state,reason FROM summary_runs WHERE kind='llm'").fetchone()
    return tuple(row)


def test_unavailable_credentials_settle_the_run_and_still_show_the_mail_notice(tmp_path):
    from firm_runtime.store import OWNER

    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(fake_bin, "claude", "raise SystemExit('must not run')\n")
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    with LoopbackBroker(runtime) as broker:
        state_dir, creds_dir, _private, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        _stub_mirror(creds_dir, tmp_path / "mirror-exit", available=False)
        runtime.owner.send_mail(OWNER, [founder.employee_id], "Check inbox", request_id="m-1")
        result = run_shim(bin_dir, "claude", ["-p", "hi"], env)
        assert list((state_dir / "llm").iterdir()) == []
    assert result.returncode == 75, result.stderr
    assert "claude credentials are currently unavailable" in result.stderr
    assert "New mail:" in result.stderr
    assert not (tmp_path / "mirror-exit").exists()
    assert _llm_row(runtime) == ("unavailable", "provider_failure")


@pytest.mark.parametrize("finish", [(200, {"status": "already_settled"}), (503, {})])
def test_credential_refusal_is_printed_when_the_host_gives_no_reason(
    tmp_path, monkeypatch, capsys, finish
):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(fake_bin, "claude", "raise SystemExit('must not run')\n")
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    real_http = llm_cli._http_json

    def http(url, token, payload=None, **kwargs):
        if url.endswith("/finish"):
            real_http(url, token, payload, **kwargs)
            return finish
        return real_http(url, token, payload, **kwargs)

    with LoopbackBroker(runtime) as broker:
        state_dir, creds_dir, _private, _bin_dir, _env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        _stub_mirror(creds_dir, tmp_path / "mirror-exit", available=False)
        monkeypatch.setattr(llm_cli, "_http_json", http)
        rc = run_main(fake_bin, "--config", str(state_dir / "llm-config.json"), "claude", "-p", "x")
    assert rc == 75
    assert "claude credentials are currently unavailable" in capsys.readouterr().err


def test_refused_login_is_reported_plainly_and_is_not_a_transient_refusal(capsys):
    rc = llm_cli._report_outcome(
        "codex", "medium", 60, None, {"status": "unavailable", "reason": "authentication"},
        200, None, 1,
    )
    err = capsys.readouterr().err
    assert "the provider refused the codex login" in err
    assert "credentials are currently unavailable" not in err
    assert rc == 1


def test_agy_token_too_close_to_expiry_releases_the_mirror_and_settles(
    tmp_path, monkeypatch, capsys
):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(fake_bin, "agy", "raise SystemExit('must not run')\n")
    runtime, founder = llm_runtime(tmp_path, max_active=2)

    def too_close(_path):
        raise ValueError("token expires too soon")

    with LoopbackBroker(runtime) as broker:
        state_dir, creds_dir, _private, _bin_dir, _env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        _stub_mirror(creds_dir, tmp_path / "mirror-exit", available=True)
        monkeypatch.setattr(llm_cli.guest_support, "agy_print_timeout", too_close)
        rc = run_main(fake_bin, "--config", str(state_dir / "llm-config.json"), "agy", "-p", "x")
        assert list((state_dir / "llm").iterdir()) == []
    assert rc == 75
    assert "agy credentials are currently unavailable" in capsys.readouterr().err
    assert (tmp_path / "mirror-exit").read_text() == "exited"
    assert _llm_row(runtime) == ("unavailable", "provider_failure")


def test_empty_agy_prompt_is_refused_before_start_and_a_blank_one_is_sent(tmp_path):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(
        fake_bin,
        "agy",
        """
import json, sys
payload = json.loads(sys.stdin.readline())
print(json.dumps({"event": "init", "conversation_id": "a-1", "init": {"model": "m"}}))
print(json.dumps({"event": "result", "result": {
    "conversation_id": "a-1", "status": "SUCCESS",
    "response": "agy:" + repr(payload["message"]["content"]),
}}))
""",
    )
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    with LoopbackBroker(runtime) as broker:
        _state_dir, _creds, _private, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        empty = run_shim(bin_dir, "agy", ["-p", ""], env)
        assert empty.returncode == 2
        assert "missing instruction for agy" in empty.stderr
        with runtime.store.read() as db:
            count = db.execute("SELECT COUNT(*) FROM summary_runs WHERE kind='llm'").fetchone()
        assert count[0] == 0

        blank = run_shim(bin_dir, "agy", ["-p", " "], env)
        assert blank.returncode == 0, blank.stderr
        assert blank.stdout.strip() == "agy:' '"


def test_hostile_json_lines_in_child_output_are_skipped(tmp_path):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(
        fake_bin,
        "claude",
        """
import json
print("[" * 200000 + "]" * 200000)
print('{"n": ' + "9" * 5000 + "}")
sess = "11111111-1111-4111-8111-111111111111"
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "session_id": sess, "result": "still here"}))
""",
    )
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    with LoopbackBroker(runtime) as broker:
        _state_dir, _creds, _private, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        result = run_shim(bin_dir, "claude", ["-p", "hi"], env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "still here"


def test_a_number_that_overflows_to_infinity_never_reaches_the_telemetry(tmp_path, monkeypatch):
    # 1e999 is valid JSON that Python decodes to inf; relayed, it would print Infinity
    # and the host would refuse the whole telemetry line.
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(
        fake_bin,
        "claude",
        """
import json
sess = "11111111-1111-4111-8111-111111111111"
print('{"type": "rate_limit_event", "uuid": "u1", "rate_limit_info": {"resetsAt": 1e999}}')
print('{"type": "system", "subtype": "init", "session_id": "' + sess + '", "n": -1e999}')
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "session_id": sess, "result": "finite"}))
""",
    )
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    finished = []
    finish = runtime.llm_service.finish

    def record(*args, **kwargs):
        finished.append(kwargs["logs"])
        return finish(*args, **kwargs)

    monkeypatch.setattr(runtime.llm_service, "finish", record)
    with LoopbackBroker(runtime) as broker:
        _state_dir, _creds, _private, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        result = run_shim(bin_dir, "claude", ["-p", "hi"], env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "finite"
    (logs,) = finished
    assert "Infinity" not in logs
    assert [json.loads(line)["type"] for line in logs.splitlines()] == ["result"]


@pytest.mark.parametrize("provider", ["claude", "codex", "agy"])
def test_unhashable_and_non_finite_child_lines_never_reach_the_telemetry(
    tmp_path, monkeypatch, provider
):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(
        fake_bin,
        provider,
        """
import json
print(json.dumps({"type": []}))
print('{"type": "error", "n": NaN}')
print('{"type": "firm.launch_failed", "n": -Infinity}')
""",
    )
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    finished = []
    finish = runtime.llm_service.finish

    def record(*args, **kwargs):
        finished.append(kwargs["logs"])
        return finish(*args, **kwargs)

    monkeypatch.setattr(runtime.llm_service, "finish", record)
    with LoopbackBroker(runtime) as broker:
        _state_dir, _creds, _private, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        args = ["exec", "hi"] if provider == "codex" else ["-p", "hi"]
        result = run_shim(bin_dir, provider, args, env)
    assert "Traceback" not in result.stderr, result.stderr
    (logs,) = finished
    for line in logs.splitlines():
        json.loads(line, parse_constant=lambda name: pytest.fail(f"{name} in the telemetry"))


_MCP_EMPTY = '{"mcpServers":{}}'


@pytest.mark.parametrize(
    ("args", "tail"),
    [
        (["-p", "hi"], ["--mcp-config", _MCP_EMPTY, "--", "hi"]),
        (["-p", "--tools", "", "hi"], ["--tools", "", "--", "hi"]),
        (["-p", "hi", "--tools", ""], ["--tools", "", "--", "hi"]),
        (["-p", "--tools", "", "--", "hi"], ["--tools", "", "--", "hi"]),
        (["-p", "--resume", "ID", "more"], ["--resume", "ID", "--", "more"]),
        (["-p", "--name", "x", "hi"], ["--name", "x", "--", "hi"]),
    ],
)
def test_claude_prompt_follows_one_double_dash_after_every_option(tmp_path, args, tail):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(
        fake_bin,
        "claude",
        """
import json, sys
print(json.dumps({"type": "system", "subtype": "init",
                  "session_id": "11111111-1111-4111-8111-111111111111"}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "session_id": "11111111-1111-4111-8111-111111111111",
                  "result": json.dumps(sys.argv[1:])}))
""",
    )
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    with LoopbackBroker(runtime) as broker:
        _state_dir, _creds, _private, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        result = run_shim(bin_dir, "claude", args, env)
    assert result.returncode == 0, result.stderr
    argv = json.loads(result.stdout)
    assert argv[-len(tail) :] == tail
    assert argv.count("--") == 1


def test_claude_piped_stdin_and_a_positional_instruction_both_arrive(tmp_path):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(
        fake_bin,
        "claude",
        """
import json, sys
data = sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init",
                  "session_id": "11111111-1111-4111-8111-111111111111"}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "session_id": "11111111-1111-4111-8111-111111111111",
                  "result": json.dumps({"argv": sys.argv[1:], "stdin": data})}))
""",
    )
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    with LoopbackBroker(runtime) as broker:
        _state_dir, _creds, _private, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        result = run_shim(
            bin_dir, "claude", ["-p", "--tools", "", "Repeat it"], env, input="the sky is green"
        )
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout)
    assert seen["argv"][-4:] == ["--tools", "", "--", "Repeat it"]
    assert seen["stdin"] == "the sky is green"


def test_claude_stdin_without_a_positional_gets_no_double_dash():
    parsed = llm_cli._validate_and_parse("claude", ["-p", "--tools", ""])
    assert isinstance(parsed, dict)
    assert parsed["has_positional"] is False
    assert parsed["forwarded"] == ["--tools", ""]


def test_codex_drops_caller_duplicates_of_the_flags_the_wrapper_adds(tmp_path):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(
        fake_bin,
        "codex",
        """
import json, sys
print(json.dumps({"type": "thread.started",
                  "thread_id": "22222222-2222-4222-8222-222222222222"}))
print(json.dumps({"type": "item.completed",
                  "item": {"id": "i1", "type": "agent_message", "text": json.dumps(sys.argv[1:])}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}))
""",
    )
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    with LoopbackBroker(runtime) as broker:
        _state_dir, _creds, _private, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        result = run_shim(
            bin_dir,
            "codex",
            ["exec", "--skip-git-repo-check", "--ignore-rules", "--ignore-user-config", "x"],
            env,
        )
    assert result.returncode == 0, result.stderr
    argv = json.loads(result.stdout)
    for flag in ("--skip-git-repo-check", "--ignore-rules", "--ignore-user-config"):
        assert argv.count(flag) == 1, flag


def test_child_that_exits_with_an_error_is_not_reported_as_a_credentials_problem(tmp_path):
    fake_bin = tmp_path / "real-bin"
    fake_bin.mkdir()
    write_fake_exe(fake_bin, "claude", "import sys\nsys.exit(3)\n")
    runtime, founder = llm_runtime(tmp_path, max_active=2)
    with LoopbackBroker(runtime) as broker:
        _state_dir, _creds, _private, bin_dir, env = prepare_guest(
            tmp_path, founder.token, broker.llm_url, fake_bin=fake_bin
        )
        result = run_shim(bin_dir, "claude", ["-p", "hi"], env)
    assert result.returncode == 3, result.stderr
    assert (
        "firm: claude stopped before answering; "
        "check the command's arguments, then retry or continue directly"
    ) in result.stderr
    assert "credentials" not in result.stderr
    assert "process_exit" not in result.stderr
    assert _llm_row(runtime) == ("unavailable", "process_exit")
