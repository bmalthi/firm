"""The shims' offline argument validation, telemetry buffer and child
environment staging, without a broker or a child process.
"""

from __future__ import annotations

import os

import pytest

from firm_runtime.guest import guest_support, llm_cli


def _refused(capsys, provider, args, fragment):
    assert llm_cli._validate_and_parse(provider, args) == 2, (provider, args)
    stderr = capsys.readouterr().err
    assert fragment in stderr, (provider, args, stderr)


@pytest.mark.parametrize(
    "provider,args",
    [
        ("claude", ["-p", "-mopus", "hi"]),
        ("claude", ["-p", "-m=opus", "hi"]),
        ("agy", ["-p", "-mgemini-4-neon", "hi"]),
        ("codex", ["exec", "-mgpt-5", "hi"]),
        ("codex", ["exec", '-cmodel="o3"', "hi"]),
        ("codex", ["exec", '-c=model="o3"', "hi"]),
        ("codex", ["exec", "--config=model_provider=oss", "hi"]),
        ("codex", ["-c", 'profile="cheap"', "exec", "hi"]),
        ("codex", ["exec", "-p", "cheap", "hi"]),
        ("codex", ["exec", "-pcheap", "hi"]),
        ("codex", ["exec", "--oss", "hi"]),
        ("claude", ["-p", "--fallback-model", "haiku", "hi"]),
        ("claude", ["-p", "--agents", "{}", "hi"]),
    ],
)
def test_attached_and_indirect_model_overrides_are_refused(capsys, provider, args):
    _refused(capsys, provider, args, "model selection is managed by the firm")


@pytest.mark.parametrize(
    "args",
    [
        ["exec", "-c", 'model_instructions_file="/tmp/other.md"', "hi"],
        ["exec", "hi", "-c", 'approval_policy="on-request"'],
        ["exec", "-c", 'sandbox_mode="read-only"', "hi"],
        ["exec", "-c", 'model_reasoning_effort="low"', "hi"],
        ["-c", 'cli_auth_credentials_store="keyring"', "exec", "hi"],
    ],
)
def test_codex_config_firm_sets_is_refused_before_or_after_exec(capsys, args):
    _refused(capsys, "codex", args, "is managed by the firm")


def test_codex_unmanaged_config_passes_through_after_exec():
    parsed = llm_cli._validate_and_parse("codex", ["exec", "-c", "foo.bar=1", "hi"])
    assert parsed["post_exec"] == ["-c", "foo.bar=1", "hi"]


@pytest.mark.parametrize(
    "provider,args",
    [
        ("claude", ["-p", "--settings", "{}", "hi"]),
        ("claude", ["-p", "--setting-sources=user", "hi"]),
        ("agy", ["-p", "--agent", "mine", "hi"]),
        ("agy", ["-p", "--print-timeout", "5s", "hi"]),
        ("agy", ["-p", "--output-format=text", "hi"]),
    ],
)
def test_flags_that_replace_firm_run_framing_are_refused(capsys, provider, args):
    _refused(capsys, provider, args, "is managed by the firm")


@pytest.mark.parametrize(
    "provider,args",
    [
        ("claude", ["-p", "hi", "--tools"]),
        ("agy", ["-p", "hi", "--tools"]),
        ("claude", ["-p", "hi", "--resume"]),
        ("agy", ["-p", "hi", "--conversation"]),
        ("codex", ["exec", "hi", "-c"]),
        ("codex", ["exec", "hi", "--add-dir"]),
        ("claude", ["-p", "hi", "--append-system-prompt"]),
    ],
)
def test_trailing_value_flag_without_value_is_refused(capsys, provider, args):
    _refused(capsys, provider, args, f"missing value for {args[-1]}")


@pytest.mark.parametrize("flag", ["-c", "--continue"])
def test_agy_continue_is_refused_rather_than_marking_a_fresh_run_resumed(capsys, flag):
    _refused(capsys, "agy", ["-p", flag, "hi"], "pass --resume SESSION_ID")


def test_claude_continue_still_resumes():
    parsed = llm_cli._validate_and_parse("claude", ["-p", "-c", "more"])
    assert parsed["resumed"] is True
    assert parsed["forwarded"] == ["-c", "more"]


@pytest.mark.parametrize(
    "spelling",
    [
        ["--resume", "sess-1"],
        ["--resume=sess-1"],
        ["-r", "sess-1"],
        ["-r=sess-1"],
        ["-rsess-1"],
    ],
)
def test_claude_resume_is_detected_in_every_spelling(spelling):
    parsed = llm_cli._validate_and_parse("claude", ["-p", *spelling, "more"])
    assert parsed["resumed"] is True
    assert parsed["has_positional"] is True
    assert parsed["forwarded"] == [*spelling, "more"]


def test_unknown_agy_options_never_join_the_instruction_text(capsys):
    _refused(capsys, "agy", ["-p", "--weird", "hi"], "unsupported agy option --weird")
    parsed = llm_cli._validate_and_parse("agy", ["-p", "-", "hi"])
    assert parsed["positionals"] == ["-", "hi"]


@pytest.mark.parametrize(
    "provider,args",
    [
        ("claude", ["-p", "--system-prompt", "-h", "hi"]),
        ("agy", ["-p", "--system-prompt", "--help", "hi"]),
        ("codex", ["exec", "-C", "-V", "hi"]),
    ],
)
def test_help_flag_as_another_flags_value_is_not_a_help_request(provider, args):
    parsed = llm_cli._validate_and_parse(provider, args)
    assert parsed["help_or_version"] is False


def test_help_requests_are_still_recognized():
    for provider, args in (
        ("claude", ["-p", "-h"]),
        ("codex", ["help"]),
        ("codex", ["exec", "--help"]),
        ("agy", ["--version"]),
    ):
        assert llm_cli._validate_and_parse(provider, args) == {"help_or_version": True}
    assert llm_cli._validate_and_parse("codex", ["exec", "help"])["help_or_version"] is False


def test_system_prompt_file_must_be_a_bounded_regular_utf8_file(tmp_path, capsys):
    good = tmp_path / "prompt.md"
    good.write_text("Be brief.", encoding="utf-8")
    for args in (
        ["-p", "--system-prompt-file", str(good), "hi"],
        ["-p", f"--system-prompt-file={good}", "hi"],
    ):
        assert llm_cli._validate_and_parse("claude", args)["system_prompt"] == "Be brief."
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    large = tmp_path / "large.md"
    large.write_bytes(b"x" * (llm_cli.MAX_SYSTEM_PROMPT_BYTES + 1))
    binary = tmp_path / "binary.md"
    binary.write_bytes(b"\xff\xfe")
    for path in (fifo, tmp_path, tmp_path / "missing", large, binary):
        # A FIFO without a writer must not hang the call.
        _refused(
            capsys, "agy", ["-p", "--system-prompt-file", str(path), "hi"],
            "must name a readable regular UTF-8 file",
        )
    exact = tmp_path / "exact.md"
    exact.write_bytes(b"y" * llm_cli.MAX_SYSTEM_PROMPT_BYTES)
    parsed = llm_cli._validate_and_parse("claude", ["-p", "--system-prompt-file", str(exact), "x"])
    assert len(parsed["system_prompt"]) == llm_cli.MAX_SYSTEM_PROMPT_BYTES


def test_telemetry_buffer_never_renders_more_than_finish_accepts():
    buffer = llm_cli._TelemetryBuffer(limit=1000)
    buffer.add("s" * 400)
    buffer.add("m" * 400)
    buffer.add("t" * 400)
    rendered = buffer.render()
    assert len(rendered.encode()) <= 1000
    assert rendered.endswith("t" * 400 + "\n")
    assert rendered.startswith("s" * 400)

    # Two large lines alone used to exceed the limit; the newest one always stays.
    buffer = llm_cli._TelemetryBuffer(limit=1000)
    buffer.add("s" * 600)
    buffer.add("t" * 600)
    assert buffer.render() == "t" * 600 + "\n"

    buffer.add("x" * 1001)
    assert buffer.render() == "t" * 600 + "\n"


def test_telemetry_buffer_counts_bytes_after_utf8_replacement():
    buffer = llm_cli._TelemetryBuffer(limit=12)
    # Three invalid bytes become three 3-byte replacement characters plus a newline.
    buffer.add(b"\xff\xff\xff")
    assert len(buffer.render().encode()) == 10
    buffer.add(b"\xff\xff\xff")
    assert len(buffer.render().encode()) <= 12


def test_default_telemetry_bound_matches_the_finish_limit():
    from firm_runtime.llm_service import MAX_LLM_LOG_BYTES

    assert llm_cli.MAX_LOG_BYTES == MAX_LLM_LOG_BYTES


def test_claude_setup_token_is_staged_only_into_the_child_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    env: dict[str, str] = {}
    llm_cli._stage_credentials("claude", {"kind": "oauth-token", "data": "tok"}, tmp_path, env)
    assert env == {"CLAUDE_CODE_OAUTH_TOKEN": "tok"}
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ
    auth = llm_cli._stage_credentials(
        "claude",
        {"kind": "credentials-json", "data": {"claudeAiOauth": {"accessToken": "a"}}},
        tmp_path,
        env,
    )
    assert env == {} and auth.stat().st_mode & 0o777 == 0o600


def test_agy_llm_child_environment_keeps_shell_docker_and_git_identity(tmp_path):
    source = {
        "PATH": "/usr/bin",
        "SHELL": "/bin/bash",
        "DOCKER_HOST": "unix:///run/user/1/docker.sock",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1/bus",
        "XDG_RUNTIME_DIR": "/run/user/1",
        "GIT_AUTHOR_NAME": "role",
        "GIT_COMMITTER_EMAIL": "role@example.invalid",
        "GIT_ASKPASS": "/not/for/llm",
        "GEMINI_API_KEY": "secret",
    }
    env = guest_support.agy_environment(tmp_path, source, "llm")
    for key in (
        "SHELL", "DOCKER_HOST", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR",
        "GIT_AUTHOR_NAME", "GIT_COMMITTER_EMAIL",
    ):
        assert env[key] == source[key]
    assert "GIT_ASKPASS" not in env and "GEMINI_API_KEY" not in env
    assert env["HOME"] == str(tmp_path)
