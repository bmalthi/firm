"""Host-brokered guest shims and runner for firm-managed `claude`, `codex`, and `agy` CLIs."""

from __future__ import annotations

import contextlib
import ctypes
import io
import json
import os
import runpy
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

if __package__:  # The host imports this module; the sandbox runs it beside its staged helper.
    from . import guest_support
else:
    guest_support = SimpleNamespace(
        **runpy.run_path(str(Path(__file__).with_name("guest-support")))
    )
strict_json = guest_support.strict_json

PROVIDERS = ("claude", "codex", "agy")
NATIVE_ID = guest_support.AGY_NATIVE_ID
MAX_LOG_BYTES = 512 * 1024
HEARTBEAT_INTERVAL = 25.0
DEFAULT_CLAUDE_TOOLS = "Bash,Read,Edit,Write,Glob,Grep,WebFetch,WebSearch,NotebookEdit"

AGY_NATIVE_TOOLS = guest_support.AGY_NATIVE_TOOLS

CODEX_VALUE_FLAGS = {
    "-c",
    "--config",
    "-C",
    "--cd",
    "-i",
    "--image",
    "-m",
    "--model",
    "-p",
    "--profile",
    "-s",
    "--sandbox",
    "-a",
    "--ask-for-approval",
    "-o",
    "--output-last-message",
    "--output-schema",
    "--effort",
    "--add-dir",
    "--color",
}
CLAUDE_VALUE_FLAGS = {
    "-m",
    "--model",
    "--effort",
    "--tools",
    "--allowedTools",
    "--allowed-tools",
    "--disallowedTools",
    "--disallowed-tools",
    "--system-prompt",
    "--system-prompt-file",
    "--append-system-prompt",
    "--append-system-prompt-file",
    "--resume",
    "-r",
    "--session-id",
    "--output-format",
    "--input-format",
    "--json-schema",
    "--max-turns",
    "--max-budget-usd",
    "--fallback-model",
    "--permission-mode",
    "--setting-sources",
    "--settings",
    "--mcp-config",
    "--add-dir",
    "--agent",
    "--agents",
    "--betas",
    "--debug-file",
    "--file",
    "-n",
    "--name",
    "--plugin-dir",
    "--plugin-url",
    "--autocompact",
    "--environment",
    "--permission-prompts",
    "--system-prompt-snapshot",
    "--remote-control-session-name-prefix",
}
AGY_VALUE_FLAGS = {
    "-m",
    "--model",
    "--effort",
    "--tools",
    "--system-prompt",
    "--system-prompt-file",
    "--resume",
    "-r",
    "--conversation",
    "--agent",
    "--input-format",
    "--output-format",
    "--print-timeout",
}
_VALUE_FLAGS = {"claude": CLAUDE_VALUE_FLAGS, "codex": CODEX_VALUE_FLAGS, "agy": AGY_VALUE_FLAGS}

MAX_SYSTEM_PROMPT_BYTES = 256 * 1024
_MODEL_REFUSAL = (
    "firm: model selection is managed by the firm; "
    "omit --model (use --effort to choose reasoning effort)"
)
_MCP_REFUSAL = (
    "firm: MCP configuration is managed by the firm and cannot be overridden in CLI calls"
)

_TRANSIENT_REFUSALS = {"firm_stopping", "busy", "capacity", "hold", "provider_failure"}


_directory = guest_support.safe_directory
_write_atomic = guest_support.write_atomic


def install_shims(
    state_dir: str | Path,
    credentials_dir: str | Path,
    sessions_dir: str | Path,
    llm_url: str,
) -> Path:
    """Install guest CLI shims and config under state_dir and prepend bin to PATH."""
    state = Path(state_dir)
    creds = Path(credentials_dir)
    sessions = Path(sessions_dir)
    for label, path in (
        ("state_dir", state),
        ("credentials_dir", creds),
        ("sessions_dir", sessions),
    ):
        if not path.is_absolute():
            raise ValueError(f"{label} must be an absolute path")
        _directory(path)

    clean_url = llm_url.rstrip("/")
    if not clean_url.endswith("/llm"):
        raise ValueError("llm_url must end in /llm")
    credentials_url = clean_url[: -len("/llm")] + "/credentials"

    config_path = state / "llm-config.json"
    config = {
        "llm_url": clean_url,
        "credentials_url": credentials_url,
        "credentials_dir": str(creds),
        "state_dir": str(state),
        "sessions_dir": str(sessions),
    }
    _write_atomic(config_path, json.dumps(config, indent=2).encode("utf-8"), 0o600)

    bin_dir = _directory(state / "bin")
    runner = creds / "llm-cli"
    for provider in PROVIDERS:
        script = (
            "#!/bin/sh\n"
            f"exec {shlex.quote(sys.executable)} {shlex.quote(str(runner))} "
            f"--config {shlex.quote(str(config_path))} {provider} \"$@\"\n"
        ).encode()
        _write_atomic(bin_dir / provider, script, 0o700)

    current_path = os.environ.get("PATH", "")
    parts = [part for part in current_path.split(os.pathsep) if part] if current_path else []
    bin_str = str(bin_dir)
    parts = [bin_str, *[part for part in parts if part != bin_str]]
    os.environ["PATH"] = os.pathsep.join(parts)
    return bin_dir


def _load_config(path_str: str) -> dict:
    config_path = Path(path_str)
    if not config_path.is_absolute():
        raise ValueError("config path must be absolute")
    details = config_path.lstat()
    if not stat.S_ISREG(details.st_mode):
        raise ValueError("llm-config.json must be a regular file")
    data = json.loads(config_path.read_text(encoding="utf-8"))
    for key in ("llm_url", "credentials_url", "credentials_dir", "state_dir", "sessions_dir"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise ValueError(f"missing {key} in llm-config.json")
    return data


def _find_real_binary(provider: str, bin_dir: Path) -> str:
    resolved_bin = bin_dir.resolve()
    parts = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        try:
            if Path(entry).resolve() == resolved_bin:
                continue
        except OSError:
            pass
        parts.append(entry)
    found = shutil.which(provider, path=os.pathsep.join(parts))
    if found:
        return found
    fallback = Path("/usr/local/bin") / provider
    if fallback.exists() and os.access(fallback, os.X_OK):
        return str(fallback)
    raise FileNotFoundError(f"real {provider} binary not found")


_PROVIDER_SCRUB_VARS = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "CLAUDECODE",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CONFIG_DIR",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CODEX_HOME",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CODEX_ACCESS_TOKEN",
        "OPENAI_ORGANIZATION",
        "OPENAI_PROJECT",
        "CODEX_REFRESH_TOKEN_URL_OVERRIDE",
        "CODEX_REVOKE_TOKEN_URL_OVERRIDE",
        "CODEX_APP_SERVER_LOGIN_CLIENT_ID",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    }
)


def _scrub_base_env(child_env: dict[str, str], *, child_marker: bool = True) -> dict[str, str]:
    result = {
        k: v
        for k, v in child_env.items()
        if not k.startswith(("FIRM_", "CLAUDE_CODE_")) and k not in _PROVIDER_SCRUB_VARS
    }
    if child_marker:
        result["FIRM_LLM_CHILD"] = "1"
    return result


def _claude_split_arguments(forwarded_head: list[str]) -> tuple[list[str], list[str]]:
    """Split the caller's Claude arguments into options (each value option with its one
    value) and positionals, so the positionals can follow a ``--``."""
    options: list[str] = []
    positionals: list[str] = []
    i = 0
    while i < len(forwarded_head):
        tok = forwarded_head[i]
        if tok in CLAUDE_VALUE_FLAGS and "=" not in tok:
            options.extend(forwarded_head[i : i + 2])
            i += 2
            continue
        if tok.startswith("-"):
            options.append(tok)
        else:
            positionals.append(tok)
        i += 1
    return options, positionals


def _stdin_fd() -> int | None:
    try:
        return sys.stdin.fileno()
    except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
        return None


def _claude_use_stdin(has_positional: bool) -> bool:
    if sys.stdin.isatty():
        return False
    if not has_positional:
        return True
    fd = _stdin_fd()
    if fd is None:
        return False
    try:
        st = os.fstat(fd)
    except OSError:
        return False
    if stat.S_ISCHR(st.st_mode):
        return False
    if stat.S_ISFIFO(st.st_mode) or stat.S_ISSOCK(st.st_mode):
        return bool(select.select([fd], [], [], 0.0)[0])
    return stat.S_ISREG(st.st_mode)


def _read_agy_stdin(has_positional: bool) -> bytes:
    if sys.stdin.isatty():
        return b""
    if not has_positional:
        return sys.stdin.buffer.read()
    fd = _stdin_fd()
    if fd is None:
        return b""
    try:
        st = os.fstat(fd)
    except OSError:
        return b""
    if stat.S_ISFIFO(st.st_mode) or stat.S_ISSOCK(st.st_mode):
        if select.select([fd], [], [], 0.0)[0]:
            return sys.stdin.buffer.read()
        return b""
    if stat.S_ISREG(st.st_mode):
        return sys.stdin.buffer.read()
    return b""


def _split_double_dash(args: list[str]) -> tuple[list[str], list[str], bool]:
    if "--" in args:
        idx = args.index("--")
        return args[:idx], args[idx + 1 :], True
    return list(args), [], False


def _is_help_or_version(provider: str, head: list[str]) -> bool:
    """Help or version anywhere a flag can be, never as another flag's value."""
    value_flags = _VALUE_FLAGS[provider]
    i = 0
    while i < len(head):
        arg = head[i]
        if arg in {"-h", "--help", "-V", "--version"}:
            return True
        if provider == "codex" and i == 0 and arg == "help":
            return True
        i += 2 if arg in value_flags else 1
    return False


def _option(arg: str) -> tuple[str, str | None]:
    """Split ``--name=value``, ``-x=value`` and attached ``-xvalue`` into name and value."""
    if arg.startswith("--"):
        name, separator, value = arg.partition("=")
        return name, value if separator else None
    if arg.startswith("-") and len(arg) > 2:
        return arg[:2], arg[3:] if arg[2] == "=" else arg[2:]
    return arg, None


def _refuse(message: str) -> int:
    print(message, file=sys.stderr)
    return 2


def _read_system_prompt_file(path: str) -> str:
    """A caller's prompt file: a regular UTF-8 file, never a FIFO or device, and bounded."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    with open(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("not a regular file")
        data = handle.read(MAX_SYSTEM_PROMPT_BYTES + 1)
    if len(data) > MAX_SYSTEM_PROMPT_BYTES:
        raise ValueError("too large")
    return data.decode("utf-8")


def _managed_codex_config(value: str) -> str | None:
    """The refusal for a ``-c key=value`` that would replace model or MCP settings."""
    key = value.split("=", 1)[0].strip()
    if key == "mcp_servers" or key.startswith("mcp_servers."):
        return _MCP_REFUSAL
    if key == "model":
        return _MODEL_REFUSAL
    return None


def _codex_parsed(
    forwarded_head: list[str],
    tail: list[str],
    has_dd: bool,
    effort: str | None,
    resumed: bool,
    no_tools: bool,
) -> dict | int:
    """Split Codex's forwarded arguments around ``exec``; refuse a call that has no ``exec``."""
    pre_exec: list[str] = []
    post_exec: list[str] = []
    codex_positionals: list[str] = []
    exec_found = False
    seen_positional = False
    j = 0
    while j < len(forwarded_head):
        tok = forwarded_head[j]
        if not exec_found:
            if tok in CODEX_VALUE_FLAGS and j + 1 < len(forwarded_head):
                pre_exec.extend([tok, forwarded_head[j + 1]])
                j += 2
                continue
            if tok.startswith("-"):
                pre_exec.append(tok)
                j += 1
                continue
            if tok != "exec":
                print(
                    'firm: interactive mode is unavailable; use codex exec "instruction" '
                    '(or codex exec resume SESSION_ID "follow-up")',
                    file=sys.stderr,
                )
                return 2
            exec_found = True
            j += 1
            continue
        if tok in {"-C", "--cd"} and j + 1 < len(forwarded_head):
            pre_exec.extend([tok, forwarded_head[j + 1]])
            j += 2
            continue
        if tok.startswith(("-C=", "--cd=")):
            pre_exec.append(tok)
            j += 1
            continue
        if tok == "resume" and not seen_positional:
            resumed = True
            seen_positional = True
            j += 1
            continue
        if tok in CODEX_VALUE_FLAGS and j + 1 < len(forwarded_head):
            post_exec.extend([tok, forwarded_head[j + 1]])
            j += 2
            continue
        if tok in {
            "--json",
            "--ephemeral",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ignore-rules",
        }:
            j += 1
            continue
        if not tok.startswith("-") or tok == "-":
            seen_positional = True
            codex_positionals.append(tok)
        post_exec.append(tok)
        j += 1
    if not exec_found:
        print(
            'firm: interactive mode is unavailable; use codex exec "instruction" '
            '(or codex exec resume SESSION_ID "follow-up")',
            file=sys.stderr,
        )
        return 2
    if has_dd:
        post_exec.append("--")
        post_exec.extend(tail)
        codex_positionals.extend(tail)
    wants_stdin = ("-" in codex_positionals) or (
        len(codex_positionals) <= (1 if resumed else 0)
    )
    return {
        "help_or_version": False,
        "effort": effort,
        "resumed": resumed,
        "wants_stdin": wants_stdin,
        "tools_enabled": not no_tools,
        "pre_exec": pre_exec,
        "post_exec": post_exec,
    }


def _validate_and_parse(provider: str, args: list[str]) -> dict | int:
    head, tail, has_dd = _split_double_dash(args)
    if _is_help_or_version(provider, head):
        return {"help_or_version": True}

    value_flags = _VALUE_FLAGS[provider]

    effort = None
    system_prompt = None
    tools_value = None
    tools_set = False
    no_tools = False
    has_print = False
    resumed = False
    resume_id = None
    forwarded_head: list[str] = []

    i = 0
    while i < len(head):
        arg = head[i]
        name, attached = _option(arg)
        if name in {"-m", "--model"}:
            return _refuse(_MODEL_REFUSAL)
        if name in {"--mcp-config", "--strict-mcp-config"}:
            return _refuse(_MCP_REFUSAL)
        if arg in value_flags and i + 1 >= len(head):
            return _refuse(f"firm: missing value for {arg}")
        if provider == "codex" and name in {"-c", "--config"}:
            refusal = _managed_codex_config(head[i + 1] if attached is None else attached)
            if refusal is not None:
                return _refuse(refusal)

        # Extract --effort
        if arg == "--effort":
            effort = head[i + 1]
            i += 2
            continue
        if arg.startswith("--effort="):
            effort = arg.split("=", 1)[1]
            i += 1
            continue

        # Handle --no-tools for codex
        if provider == "codex" and arg == "--no-tools":
            no_tools = True
            i += 1
            continue

        # Extract --system-prompt / --system-prompt-file for claude / agy
        if provider in {"claude", "agy"}:
            if arg == "--system-prompt":
                system_prompt = head[i + 1]
                i += 2
                continue
            if arg.startswith("--system-prompt="):
                system_prompt = arg.split("=", 1)[1]
                i += 1
                continue
            if name == "--system-prompt-file":
                path = head[i + 1] if attached is None else attached
                try:
                    system_prompt = _read_system_prompt_file(path)
                except (OSError, ValueError):
                    return _refuse(
                        "firm: --system-prompt-file must name a readable regular UTF-8 file "
                        f"of at most {MAX_SYSTEM_PROMPT_BYTES // 1024} KiB"
                    )
                i += 1 if attached is not None else 2
                continue

        # Print/non-interactive detection & stripping conflicting stream options
        if provider in {"claude", "agy"}:
            if arg in {"-p", "--print"}:
                has_print = True
                i += 1
                continue
            if provider == "agy" and arg.startswith("--print="):
                has_print = True
                val = arg.split("=", 1)[1]
                if val:
                    forwarded_head.append(val)
                i += 1
                continue
            if provider == "agy" and arg in {"--continue", "-c"}:
                # A fresh AGY conversation would otherwise be counted as resumed.
                return _refuse(
                    "firm: agy cannot continue an unnamed conversation; "
                    "pass --resume SESSION_ID"
                )
            if arg == "--tools":
                tools_value = head[i + 1]
                tools_set = True
                if provider == "claude":
                    forwarded_head.extend([arg, head[i + 1]])
                i += 2
                continue
            if arg.startswith("--tools="):
                tools_value = arg.split("=", 1)[1]
                tools_set = True
                if provider == "claude":
                    forwarded_head.append(arg)
                i += 1
                continue
            if name in {"--resume", "-r"}:
                # Every spelling counts: --resume ID, --resume=ID, -r ID, -r=ID and -rID.
                resumed = True
                resume_id = head[i + 1] if attached is None else attached
                if provider == "claude":
                    forwarded_head.extend([arg, head[i + 1]] if attached is None else [arg])
                i += 2 if attached is None else 1
                continue
            if arg in {"--continue", "-c"}:
                resumed = True
                forwarded_head.append(arg)
                i += 1
                continue
            if provider == "agy" and arg == "--conversation":
                resumed = True
                resume_id = head[i + 1]
                i += 2
                continue
            if provider == "agy" and arg.startswith("--conversation="):
                resumed = True
                resume_id = arg.split("=", 1)[1]
                i += 1
                continue
            if provider == "claude" and arg == "--output-format":
                i += 2
                continue
            if provider == "claude" and arg.startswith("--output-format="):
                i += 1
                continue
            if provider == "claude" and arg == "--verbose":
                i += 1
                continue
            if provider == "agy" and arg.startswith("-") and arg != "-":
                # Every other AGY argument becomes instruction text, so an option
                # Firm does not translate would silently join the prompt.
                return _refuse(f"firm: unsupported agy option {arg}")

        # Copy normal flag + value or positional
        forwarded_head.append(arg)
        if arg in value_flags:
            forwarded_head.append(head[i + 1])
            i += 2
            continue
        i += 1

    if provider in {"claude", "agy"} and not has_print:
        print(
            f"firm: interactive mode is unavailable; pass -p (for example: {provider} -p "
            f'"instruction", or {provider} -p --resume SESSION_ID "follow-up")',
            file=sys.stderr,
        )
        return 2

    if provider == "codex":
        return _codex_parsed(forwarded_head, tail, has_dd, effort, resumed, no_tools)

    if provider == "agy":
        positionals = list(forwarded_head)
        if tail:
            positionals.extend(tail)
        if resume_id is not None and not NATIVE_ID.fullmatch(resume_id):
            print(f"firm: unknown agy session {resume_id}", file=sys.stderr)
            return 2
        return {
            "help_or_version": False,
            "effort": effort,
            "resumed": resumed,
            "resume_id": resume_id,
            "tools_enabled": not (tools_set and tools_value == ""),
            "tools_value": tools_value if tools_set else None,
            "system_prompt": system_prompt,
            "positionals": positionals,
        }

    # claude
    # Claude's --tools and --mcp-config take several values, so a positional prompt right
    # after one is read as another value. The positionals therefore always follow one
    # "--", after every option (the wrapper's own included).
    options, positionals = _claude_split_arguments(forwarded_head)
    positionals.extend(tail)
    has_positional = bool(positionals)
    forwarded = [*options, "--", *positionals] if positionals else options
    return {
        "help_or_version": False,
        "effort": effort,
        "resumed": resumed,
        "has_positional": has_positional,
        "tools_set": tools_set,
        "system_prompt": system_prompt,
        "forwarded": forwarded,
    }


def _http_json(
    url: str, token: str, payload: dict | None = None, *, timeout: float = 30.0
) -> tuple[int, dict]:
    status, body = guest_support.call_host(
        url, token, payload=payload, method="POST", timeout=timeout
    )
    if status is None or (status == 200 and body is None):
        return 503, {}
    return status, body or {}


def _format_refusal(provider: str, response: dict, requested_effort: str | None) -> str:
    reason = response.get("reason")
    if reason == "llm_disabled":
        return "firm: LLM CLI tools are disabled in this firm's configuration"
    if reason == "provider_not_configured":
        msg = f"firm: {provider} is not configured for this firm"
        configured = response.get("configured") or []
        if configured:
            msg += f"; configured: {', '.join(configured)}"
        return msg
    if reason == "firm_stopping":
        return (
            "firm: the firm is stopping; "
            "save handoff notes if requested and finish this work period"
        )
    if reason == "busy":
        max_concurrent = response.get("max_concurrent", 2)
        return (
            f"firm: at most {max_concurrent} LLM CLI calls can run concurrently "
            "in your role; wait for one to finish"
        )
    if reason == "capacity":
        return (
            f"firm: no free account capacity is currently available for {provider}; "
            "wait or continue directly"
        )
    if reason == "hold":
        return (
            f"firm: the {provider} account is temporarily paused by Operations; "
            "continue directly or try another configured CLI"
        )
    if reason == "configuration":
        return (
            f"firm: {provider} CLI settings were rejected; "
            "continue directly or try another configured CLI"
        )
    if reason == "invalid_effort":
        supported = response.get("supported") or []
        return (
            f"firm: unsupported effort {requested_effort} for {provider}; "
            f"supported: {', '.join(supported)}"
        )
    if reason == "authentication":
        return (
            f"firm: the provider refused the {provider} login; retrying will not help; "
            "continue directly or try another configured CLI"
        )
    if reason == "provider_failure":
        return (
            f"firm: {provider} credentials are currently unavailable; "
            "try again later, continue directly or try another configured CLI"
        )
    if reason == "launcher_setup":
        return (
            f"firm: {provider} CLI could not be prepared in this sandbox; "
            "continue directly or try another configured CLI"
        )
    if reason == "process_exit":
        return (
            f"firm: {provider} stopped before answering; "
            "check the command's arguments, then retry or continue directly"
        )
    return f"firm: {provider} CLI call is currently unavailable ({reason or 'unknown'})"


class _TelemetryBuffer:
    """Keep compact telemetry lines within MAX_LOG_BYTES, preserving session/terminal events.

    The rendered total never exceeds the limit /llm/finish accepts. The oldest middle
    lines go first, then the session line itself; the newest line, normally the
    terminal event, always stays. A single line over the limit is dropped.
    """

    def __init__(self, limit: int = MAX_LOG_BYTES):
        self.limit = limit
        self._lock = threading.Lock()
        self._lines: list[bytes] = []
        self._bytes = 0

    def add(self, line: str | bytes) -> None:
        # Count the UTF-8 the host will receive, after any replacement characters.
        text = line if isinstance(line, str) else line.decode("utf-8", errors="replace")
        raw = text.encode("utf-8", errors="replace")
        if not raw.endswith(b"\n"):
            raw = raw + b"\n"
        with self._lock:
            if len(raw) > self.limit:
                return
            self._lines.append(raw)
            self._bytes += len(raw)
            while self._bytes > self.limit:
                removed = self._lines.pop(1 if len(self._lines) > 2 else 0)
                self._bytes -= len(removed)

    def render(self) -> str:
        with self._lock:
            return b"".join(self._lines).decode("utf-8", errors="replace")


_compact = strict_json.json_text
_text = strict_json.text


def _members(source: dict, keys: tuple[str, ...]) -> dict:
    """The members of a decoded object named in ``keys``, copied as the host will read them."""
    return {key: source[key] for key in keys if key in source}


def _project_claude_event(event: dict, telemetry: _TelemetryBuffer, state: dict) -> None:
    """Keep Claude's session, usage and error fields; take the answer from a successful result."""
    etype = _text(event, "type")
    if etype == "firm.launch_failed":
        telemetry.add(_compact(event))
        return
    projected = _members(
        event,
        ("type", "subtype", "is_error", "session_id", "uuid", "model_context_window",
         "context_window"),
    )
    if etype == "assistant":
        message = strict_json.mapping(event, "message")
        if message is not None:
            projected["message"] = _members(message, ("id", "model", "usage", "stop_reason"))
        projected.update(_members(event, ("error", "code", "error_code")))
        telemetry.add(_compact(projected))
    elif etype == "result":
        res_text = _text(event, "result")
        if strict_json.flag(event, "is_error") is False and _text(event, "subtype") == "success":
            if res_text is not None:
                state["answer"] = res_text
            elif "structured_output" in event:
                state["answer"] = json.dumps(event["structured_output"])
            projected["result"] = ""
        elif res_text is not None:
            projected["result"] = res_text[:512]
        elif event.get("result") is not None:
            projected["result"] = event["result"]
        projected.update(
            _members(event, ("usage", "model", "modelUsage", "error", "code", "error_code"))
        )
        telemetry.add(_compact(projected))
    elif etype in ("rate_limit_event", "error", "turn.failed", "system"):
        telemetry.add(_compact(event))
    elif "session_id" in event:
        telemetry.add(_compact(projected))


def _project_codex_event(event: dict, telemetry: _TelemetryBuffer, state: dict) -> None:
    """Keep Codex's thread, turn and error events; take the answer from an agent message."""
    etype = _text(event, "type")
    if etype in ("firm.launch_failed", "firm.telemetry", "thread.started", "turn.completed",
                 "turn.failed", "error"):
        telemetry.add(_compact(event))
    elif etype == "item.completed":
        item = strict_json.mapping(event, "item")
        if _text(item, "type") == "agent_message":
            answer = _text(item, "text")
            if answer is not None:
                state["answer"] = answer
                telemetry.add(
                    _compact(
                        {
                            "type": "item.completed",
                            "item": {"type": "agent_message", "text": ""},
                        }
                    )
                )
            else:
                telemetry.add(_compact(event))


def _project_agy_event(event: dict, telemetry: _TelemetryBuffer, state: dict) -> None:
    """Keep AGY's init, response-step and result events; take the answer from the result."""
    if _text(event, "type") in ("firm.launch_failed", "error"):
        telemetry.add(_compact(event))
        return
    kind = _text(event, "event")
    payload = strict_json.mapping(event, kind) if kind is not None else None
    if payload is None:
        return
    if kind == "init":
        telemetry.add(
            _compact(
                {
                    "event": "init",
                    "conversation_id": event.get("conversation_id"),
                    "init": {"model": payload.get("model")},
                }
            )
        )
    elif kind == "step_update" and _text(payload, "step_type") == "agent_response":
        telemetry.add(
            _compact(
                {
                    "event": "step_update",
                    "step_update": _members(
                        payload, ("conversation_id", "step_index", "step_type", "usage")
                    ),
                }
            )
        )
    elif kind == "result":
        response = _text(payload, "response")
        if _text(payload, "status") == "SUCCESS" and response is not None:
            state["answer"] = response
        projected_payload = _members(
            payload, ("conversation_id", "status", "finished_reason", "usage", "response")
        )
        if response is not None:
            projected_payload["response"] = ""
        error = _text(payload, "error")
        if error is not None:
            projected_payload["error"] = error[:512]
        elif "error" in payload:
            projected_payload["error"] = payload["error"]
        telemetry.add(_compact({"event": "result", "result": projected_payload}))


_PROJECTIONS = {
    "claude": _project_claude_event,
    "codex": _project_codex_event,
    "agy": _project_agy_event,
}


def _project_line(provider: str, line: bytes, telemetry: _TelemetryBuffer, state: dict) -> None:
    """Relay the telemetry one line of the child's output carries; other lines are dropped."""
    event = strict_json.json_object(line)
    if event is not None:
        _PROJECTIONS[provider](event, telemetry, state)


def _stage_credentials(provider: str, creds: dict, run_dir: Path, env: dict[str, str]) -> Path:
    """Stage the granted credential; a Claude setup token goes only into the child ``env``."""
    kind = creds.get("kind")
    data = creds.get("data")
    if provider == "claude":
        if kind == "oauth-token":
            env["CLAUDE_CODE_OAUTH_TOKEN"] = str(data)
            return run_dir / ".credentials.json"
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        if kind == "credentials-json":
            auth = run_dir / ".credentials.json"
            _write_atomic(auth, json.dumps(data).encode("utf-8"), 0o600)
            return auth
        raise ValueError("unsupported claude credential kind")
    if provider == "codex":
        if kind != "codex-json":
            raise ValueError("unsupported codex credential kind")
        auth = run_dir / "auth.json"
        _write_atomic(auth, json.dumps(data).encode("utf-8"), 0o600)
        return auth
    # agy
    if kind != "agy-access":
        raise ValueError("unsupported agy credential kind")
    auth = run_dir / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    _write_atomic(auth, json.dumps(data).encode("utf-8"), 0o600)
    return auth


def _agy_native_model(model: str, effort: str) -> str:
    # The granted model is already resolved by the host; only xhigh changes it.
    return "gemini-4-carbon-high" if effort == "xhigh" else f"{model}-{effort}"


def _agy_agent_tools(tools_enabled: bool, tools_value: str | None) -> list[str]:
    if not tools_enabled:
        return []
    if tools_value is not None:
        requested = [item.strip() for item in tools_value.split(",") if item.strip()]
        valid = [name for name in requested if name in AGY_NATIVE_TOOLS]
        if valid:
            return valid
    return list(AGY_NATIVE_TOOLS)


class _CredentialsUnavailable(Exception):
    """The run's provider credentials could not be made ready."""


def _load_pdeathsig():
    if sys.platform != "linux":
        return None
    try:
        libc = ctypes.CDLL("libc.so.6")
        prctl = libc.prctl
    except (OSError, AttributeError):
        return None

    def apply():
        prctl(1, signal.SIGKILL, 0, 0, 0)

    return apply


def _prepare_run(
    provider: str,
    parsed: dict,
    creds: dict,
    run_root: Path,
    sessions_dir: Path,
    creds_dir: Path,
    child_env: dict[str, str],
) -> tuple[Path, Path, str, Path]:
    """Make the run's directories and session links and stage the granted credential.

    Returns the run directory, the persisted session directory, the full instructions and
    the staged credential path.
    """
    run_dir = _directory(run_root / provider)

    cli_base = _directory(sessions_dir / "cli")
    provider_persist = _directory(cli_base / provider)
    persist_sub = {"claude": "projects", "codex": "sessions", "agy": "conversations"}[provider]
    persist_dir = _directory(provider_persist / persist_sub)

    worker_instructions = (creds_dir / "llm-instructions").read_text(encoding="utf-8")
    caller_prompt = parsed.get("system_prompt")
    full_instructions = (
        f"{worker_instructions.rstrip()}\n\n{caller_prompt}"
        if caller_prompt
        else worker_instructions
    )

    if provider == "agy":
        _directory(run_dir / ".gemini")
        _directory(run_dir / ".gemini" / "antigravity-cli")
        _directory(run_dir / ".gemini" / "config")
        _directory(run_dir / ".gemini" / "config" / "agents")

    auth_path = _stage_credentials(provider, creds, run_dir, child_env)
    if provider == "claude":
        (run_dir / "projects").symlink_to(persist_dir, target_is_directory=True)
    elif provider == "codex":
        images_dir = _directory(provider_persist / "generated_images")
        (run_dir / "sessions").symlink_to(persist_dir, target_is_directory=True)
        (run_dir / "generated_images").symlink_to(images_dir, target_is_directory=True)
    else:
        brain_dir = _directory(provider_persist / "brain")
        (run_dir / ".gemini" / "antigravity-cli" / "conversations").symlink_to(
            persist_dir, target_is_directory=True
        )
        (run_dir / ".gemini" / "antigravity-cli" / "brain").symlink_to(
            brain_dir, target_is_directory=True
        )
    return run_dir, persist_dir, full_instructions, auth_path


def _enter_mirror(
    creds_dir: Path, auth_path: Path, credentials_url: str, run_token: str, child_env: dict
):
    """Load the staged credential mirror and enter it, with polling left for after the spawn."""
    mirror_mod = runpy.run_path(str(creds_dir / "credential-mirror"))
    try:
        # Polling starts only after the child is spawned from this one thread.
        mirror = mirror_mod["CredentialMirror"](
            auth_path,
            url=credentials_url,
            token=run_token,
            env=child_env,
            start_polling=False,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            mirror.__enter__()
    except mirror_mod["MirrorUnavailable"]:
        raise _CredentialsUnavailable from None
    return mirror


def _claude_command(
    real_exe: str,
    parsed: dict,
    model: str,
    effort: str,
    run_dir: Path,
    full_instructions: str,
    child_env: dict[str, str],
) -> tuple[list[str], dict[str, str], int | object, bytes | None]:
    """Write Claude's instructions file and build its command, stdin and environment."""
    if _claude_use_stdin(bool(parsed["has_positional"])):
        popen_stdin = sys.stdin
    else:
        popen_stdin = subprocess.DEVNULL
    child_env["CLAUDE_CONFIG_DIR"] = str(run_dir)
    child_env["CLAUDE_CODE_MAX_RETRIES"] = "0"
    child_env["CLAUDE_CODE_DISABLE_TERMINAL_TITLE"] = "1"
    child_env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    child_env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "0"
    # No one can approve the shell deletes Claude Code refuses in bypass mode;
    # scrubbing CLAUDECODE / CLAUDE_CODE_* lets nested claude -p work uniformly.
    child_env["CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS"] = "1"
    instructions_file = run_dir / "instructions.md"
    _write_atomic(instructions_file, full_instructions.encode("utf-8"), 0o600)
    settings_json = json.dumps(
        {
            "autoMemoryEnabled": False,
            "claudeMdExcludes": ["**"],
            "crossSessionInbound": "refuse",
            "attribution": {"commit": "", "pr": ""},
        }
    )
    command = [
        real_exe,
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        model,
        "--effort",
        effort,
        "--setting-sources",
        "",
        "--permission-mode",
        "bypassPermissions",
        "--permission-prompts",
        "none",
        "--dangerously-skip-permissions",
        *(
            []
            if parsed["tools_set"]
            else ["--tools", DEFAULT_CLAUDE_TOOLS]
        ),
        "--disallowedTools",
        "SendMessage",
        "ListAgents",
        "Task",
        "Agent",
        "Workflow",
        "Skill",
        "--settings",
        settings_json,
        "--system-prompt-file",
        str(instructions_file),
        "--system-prompt-snapshot",
        "off",
        "--disable-slash-commands",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        *parsed["forwarded"],
    ]
    return command, child_env, popen_stdin, None


def _codex_command(
    real_exe: str,
    parsed: dict,
    model: str,
    effort: str,
    resumed: bool,
    run_dir: Path,
    full_instructions: str,
    child_env: dict[str, str],
) -> tuple[list[str], dict[str, str], int | object, bytes | None]:
    """Write Codex's instructions file and build its command, stdin and environment."""
    if parsed["wants_stdin"] and not sys.stdin.isatty():
        popen_stdin = sys.stdin
    else:
        popen_stdin = subprocess.DEVNULL
    child_env["CODEX_HOME"] = str(run_dir)
    instructions_file = run_dir / "instructions.md"
    _write_atomic(instructions_file, full_instructions.encode("utf-8"), 0o600)
    tools_enabled = bool(parsed["tools_enabled"])
    firm_cfg = [
        "-c",
        'approval_policy="never"',
        "-c",
        'sandbox_mode="danger-full-access"',
        "-c",
        f"model_instructions_file={json.dumps(str(instructions_file))}",
        "-c",
        "include_collaboration_mode_instructions=false",
        "-c",
        "project_doc_max_bytes=0",
        "-c",
        "skills.include_instructions=false",
        "-c",
        f"features.shell_tool={str(tools_enabled).lower()}",
        "-c",
        f"features.view_image={str(tools_enabled).lower()}",
        "-c",
        f"features.image_generation={str(tools_enabled).lower()}",
        "-c",
        'web_search="live"' if tools_enabled else 'web_search="disabled"',
        "-c",
        "project_root_markers=[]",
        "-c",
        "features.multi_agent=false",
        "-c",
        "agents.enabled=false",
        "-c",
        "mcp_servers={}",
        "-c",
        "features.memories=false",
        "-c",
        "features.plugins=false",
        "-c",
        "features.apps=false",
        "-c",
        "features.skill_search=false",
        "-c",
        "features.skip_host_skill_discovery=true",
        "-c",
        "features.hooks=false",
        "-c",
        'cli_auth_credentials_store="file"',
        "-c",
        f"model_reasoning_effort={json.dumps(effort)}",
    ]
    exec_opts = [
        "--json",
        "--ignore-user-config",
        "--ignore-rules",
        "--skip-git-repo-check",
        *(
            ["--dangerously-bypass-approvals-and-sandbox"]
            if tools_enabled
            else []
        ),
    ]
    command = [
        real_exe,
        "--model",
        model,
        *parsed["pre_exec"],
        *firm_cfg,
        "exec",
        *(["resume"] if resumed else []),
        *exec_opts,
        *parsed["post_exec"],
    ]
    return command, child_env, popen_stdin, None


def _agy_command(
    real_exe: str,
    parsed: dict,
    model: str,
    effort: str,
    timeout_seconds: int,
    run_dir: Path,
    auth_path: Path,
    full_instructions: str,
    child_env: dict[str, str],
    agy_prompt: str,
    telemetry: _TelemetryBuffer,
) -> tuple[list[str], dict[str, str], int | object, bytes | None]:
    """Write AGY's settings and agent files and build its command, stdin and environment.

    Raises ``_CredentialsUnavailable`` when the token is too close to expiry to start.
    """
    try:
        print_timeout = min(
            timeout_seconds, guest_support.agy_print_timeout(auth_path)
        )
    except (ValueError, OSError):
        raise _CredentialsUnavailable from None
    tool_free = not parsed["tools_enabled"]
    agent_name = "firm-tool_free" if tool_free else "firm-llm"
    agent_tools = _agy_agent_tools(not tool_free, parsed["tools_value"])
    _write_atomic(
        run_dir / ".gemini" / "antigravity-cli" / "settings.json",
        json.dumps(
            guest_support.agy_settings("tool_free" if tool_free else "llm")
        ).encode("utf-8"),
        0o600,
    )
    _write_atomic(
        run_dir / ".gemini" / "config" / "config.json",
        json.dumps({"userSettings": {"useAiCredits": False}}).encode("utf-8"),
        0o600,
    )
    _write_atomic(
        run_dir / ".gemini" / "config" / "agents" / f"{agent_name}.md",
        (
            f"---\nname: {agent_name}\n"
            "description: Firm-owned LLM CLI agent.\n"
            f"tools: {json.dumps(agent_tools)}\ninheritCustomizations: false\n"
            "mainAgent: true\nsubagent: false\n---\n" + full_instructions
        ).encode("utf-8"),
        0o600,
    )
    child_env = {
        **guest_support.agy_environment(run_dir, child_env, "llm"),
        "FIRM_LLM_CHILD": "1",
    }

    child_stdin = (
        json.dumps({"event": "user", "message": {"content": agy_prompt}}) + "\n"
    ).encode("utf-8")
    popen_stdin = subprocess.PIPE
    if parsed["resume_id"]:
        telemetry.add(
            _compact({"type": "firm.agy_expected_session", "conversation_id": parsed["resume_id"]})
        )
    command = [
        real_exe,
        "--print=",
        "--input-format=stream-json",
        "--output-format=stream-json",
        "--disable-slash-commands",
        "--agent",
        agent_name,
        "--model",
        _agy_native_model(model, effort),
        *(["--conversation", parsed["resume_id"]] if parsed["resume_id"] else []),
        "--print-timeout",
        f"{print_timeout}s",
    ]
    return command, child_env, popen_stdin, child_stdin


@contextlib.contextmanager
def _supervised_child(
    provider: str,
    command: list[str],
    child_env: dict[str, str],
    popen_stdin: int | object,
    child_stdin: bytes | None,
    mirror,
    *,
    timeout_seconds: int,
    llm_url: str,
    run_token: str,
    persist_dir: Path,
    rollout_offsets: dict,
    telemetry: _TelemetryBuffer,
):
    """Spawn the child under heartbeat, deadline and signal supervision; stop and reap it on exit.

    Yields the process, the progress marker for each output line and the stop-reason box.
    """
    progress_lock = threading.Lock()
    progress_flag = {"dirty": False}
    stop_event = threading.Event()
    stop_reason: dict[str, str | None] = {"value": None}
    deadline_mono = time.monotonic() + timeout_seconds
    process = None
    hb_thread = None
    # Self-pipe: the signal handler only writes a byte; the heartbeat thread,
    # never the interrupted main thread, takes locks and stops the child.
    wake_read, wake_write = os.pipe()
    os.set_blocking(wake_write, False)

    def wake(marker: bytes) -> None:
        try:
            os.write(wake_write, marker)
        except OSError:
            pass

    def mark_progress() -> None:
        with progress_lock:
            progress_flag["dirty"] = True

    def terminate_child(why: str) -> None:
        with progress_lock:
            if stop_reason["value"] is None:
                stop_reason["value"] = why
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return
        kill_at = time.monotonic() + 5.0
        while process.poll() is None and time.monotonic() < kill_at:
            time.sleep(0.1)
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    def heartbeat_loop() -> None:
        next_beat = time.monotonic() + HEARTBEAT_INTERVAL
        while not stop_event.is_set():
            if select.select([wake_read], [], [], 0.25)[0]:
                if b"s" in os.read(wake_read, 64):
                    terminate_child("cancelled")
                    return
            if stop_event.is_set():
                return
            now_m = time.monotonic()
            if now_m >= deadline_mono:
                terminate_child("timeout")
                return
            if now_m >= next_beat:
                with progress_lock:
                    had_progress = progress_flag["dirty"]
                    progress_flag["dirty"] = False
                status, hb_body = _http_json(
                    llm_url + "/heartbeat",
                    run_token,
                    {"progress": had_progress},
                    timeout=10.0,
                )
                if status == 200 and hb_body.get("status") == "stop":
                    terminate_child(hb_body.get("reason") or "cancelled")
                    return
                if provider == "codex":
                    guest_support.codex_scan_rollouts(
                        persist_dir, rollout_offsets, telemetry.add
                    )
                next_beat = time.monotonic() + HEARTBEAT_INTERVAL

    def forward_signal(_signum, _frame):
        wake(b"s")

    previous = {
        sig: signal.signal(sig, forward_signal)
        for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        # preexec_fn forks safely only while this is the process's one thread,
        # so the mirror's poller and the heartbeat start after the spawn.
        process = subprocess.Popen(
            command,
            env=child_env,
            stdin=popen_stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            preexec_fn=_load_pdeathsig(),
        )
        mirror.start_polling()
        hb_thread = threading.Thread(target=heartbeat_loop, daemon=True)
        hb_thread.start()
        if child_stdin is not None and process.stdin is not None:
            try:
                process.stdin.write(child_stdin)
                process.stdin.close()
            except BrokenPipeError:
                pass
        yield process, mark_progress, stop_reason
    finally:
        stop_event.set()
        wake(b"x")
        if hb_thread is not None:
            hb_thread.join(timeout=6.0)
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            process.wait()
        if process is not None and process.stdout is not None:
            process.stdout.close()
        if hb_thread is None or not hb_thread.is_alive():
            os.close(wake_read)
        os.close(wake_write)


def _report_outcome(
    provider: str,
    effort: str,
    timeout_seconds: int,
    answer: object,
    finish_body: dict,
    status_code: int,
    reason: str | None,
    exit_code: int,
) -> int:
    """Print the answer or the failure, then the host's notices; return the exit status."""
    finish_status = finish_body.get("status")
    session_id = finish_body.get("session_id")
    controls_notice = finish_body.get("controls_notice") or ""
    # A settled or unreachable host returns no reason; fall back to the local one.
    effective_reason = finish_body.get("reason") or reason

    if finish_status == "completed" and isinstance(answer, str):
        if answer:
            sys.stdout.write(answer if answer.endswith("\n") else answer + "\n")
            sys.stdout.flush()
    else:
        if effective_reason == "configuration":
            print(_format_refusal(provider, {"reason": "configuration"}, effort), file=sys.stderr)
        elif effective_reason in {"authentication", "provider_failure"}:
            print(
                _format_refusal(provider, {"reason": effective_reason}, effort), file=sys.stderr
            )
        elif effective_reason == "timeout" or reason == "timeout":
            print(f"firm: {provider} CLI call timed out after {timeout_seconds}s", file=sys.stderr)
        elif effective_reason == "cancelled" or reason == "cancelled":
            print(f"firm: {provider} CLI call was cancelled", file=sys.stderr)
        elif effective_reason in {"launcher_setup", "process_exit"}:
            print(_format_refusal(provider, {"reason": effective_reason}, effort), file=sys.stderr)
        elif effective_reason and effective_reason not in _TRANSIENT_REFUSALS:
            # The CLI ran and failed; the host stored the provider's short failure kind.
            print(
                f"firm: {provider} did not complete the call; "
                "try again later, continue directly or try another configured CLI",
                file=sys.stderr,
            )
        elif status_code != 200:
            print(f"firm: failed to finalize {provider} CLI call", file=sys.stderr)

    if session_id:
        print(f"firm: session {session_id}", file=sys.stderr)
    if controls_notice:
        print(controls_notice, file=sys.stderr)

    if finish_status == "completed":
        return 0
    if effective_reason in _TRANSIENT_REFUSALS or reason in {"timeout", "cancelled"}:
        return 75
    return exit_code if exit_code else 1


def _run_managed(
    provider: str,
    parsed: dict,
    grant: dict,
    config: dict,
    real_exe: str,
    agy_prompt: str,
) -> int:
    run_id = grant["run_id"]
    run_token = grant["run_token"]
    model = grant["model"]
    effort = grant["effort"]
    timeout_seconds = grant["timeout_seconds"]
    creds = grant["credentials"]

    state_dir = Path(config["state_dir"])
    creds_dir = Path(config["credentials_dir"])
    sessions_dir = Path(config["sessions_dir"])
    llm_url = config["llm_url"]
    credentials_url = config["credentials_url"]

    telemetry = _TelemetryBuffer()
    state: dict[str, object] = {"answer": None}
    reason: str | None = None
    exit_code = 1
    resumed = bool(parsed["resumed"])
    run_root: Path | None = None
    finish_body: dict = {}
    status_code = 0
    # The child's environment is built here and never written back to os.environ.
    child_env = _scrub_base_env(dict(os.environ))

    try:
        llm_root = _directory(state_dir / "llm")
        run_root = _directory(llm_root / run_id)
        run_dir, persist_dir, full_instructions, auth_path = _prepare_run(
            provider, parsed, creds, run_root, sessions_dir, creds_dir, child_env
        )
        mirror = _enter_mirror(creds_dir, auth_path, credentials_url, run_token, child_env)

        try:
            if provider == "claude":
                command, child_env, popen_stdin, child_stdin = _claude_command(
                    real_exe, parsed, model, effort, run_dir, full_instructions, child_env
                )
            elif provider == "codex":
                command, child_env, popen_stdin, child_stdin = _codex_command(
                    real_exe, parsed, model, effort, resumed, run_dir, full_instructions,
                    child_env,
                )
            else:
                command, child_env, popen_stdin, child_stdin = _agy_command(
                    real_exe, parsed, model, effort, timeout_seconds, run_dir, auth_path,
                    full_instructions, child_env, agy_prompt, telemetry,
                )

            rollout_offsets = (
                {p: p.stat().st_size for p in guest_support.codex_rollouts(persist_dir)}
                if provider == "codex"
                else {}
            )

            with _supervised_child(
                provider,
                command,
                child_env,
                popen_stdin,
                child_stdin,
                mirror,
                timeout_seconds=timeout_seconds,
                llm_url=llm_url,
                run_token=run_token,
                persist_dir=persist_dir,
                rollout_offsets=rollout_offsets,
                telemetry=telemetry,
            ) as (process, mark_progress, stop_reason):
                assert process.stdout is not None
                # A line over the limit arrives in pieces; none of them is read.
                inside_long_line = False
                for piece in iter(
                    lambda: process.stdout.readline(strict_json.MAX_JSON_LINE_BYTES + 1), b""
                ):
                    mark_progress()
                    if not inside_long_line:
                        _project_line(provider, piece, telemetry, state)
                    inside_long_line = not piece.endswith(b"\n")
                exit_code = process.wait()

            if provider == "codex":
                guest_support.codex_scan_rollouts(persist_dir, rollout_offsets, telemetry.add)

            if stop_reason["value"] is not None:
                reason = stop_reason["value"]
        finally:
            mirror.__exit__()
    except _CredentialsUnavailable:
        # The refusal is printed by the report step below, after the run is settled.
        reason = "provider_failure"
        exit_code = 75
    except (OSError, ValueError):
        # Local preparation failed (a replaced session link, a full disk, a missing
        # binary). The run is still settled below, as a local launcher failure.
        reason = "launcher_setup"
        exit_code = 1
    finally:
        status_code, finish_body = _http_json(
            llm_url + "/finish",
            run_token,
            {
                "exit_code": exit_code,
                "logs": telemetry.render(),
                "reason": reason,
                "resumed": resumed,
            },
            timeout=30.0,
        )
        if run_root is not None:
            shutil.rmtree(run_root, ignore_errors=True)

    return _report_outcome(
        provider,
        effort,
        timeout_seconds,
        state.get("answer"),
        finish_body,
        status_code,
        reason,
        exit_code,
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 3 or args[0] != "--config":
        print("usage: llm-cli --config PATH PROVIDER [ARGS...]", file=sys.stderr)
        return 2
    config_file, provider, rest = args[1], args[2], args[3:]
    if provider not in PROVIDERS:
        print(f"firm: unsupported LLM provider {provider}", file=sys.stderr)
        return 2

    if os.environ.get("FIRM_LLM_CHILD") == "1":
        print(
            "firm: nested LLM CLI calls are disabled; "
            "return your findings to the calling role session",
            file=sys.stderr,
        )
        return 2

    try:
        config = _load_config(config_file)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"firm: invalid LLM CLI configuration: {exc}", file=sys.stderr)
        return 2

    bin_dir = Path(config["state_dir"]) / "bin"
    parsed = _validate_and_parse(provider, rest)
    if isinstance(parsed, int):
        return parsed

    try:
        real_exe = _find_real_binary(provider, bin_dir)
    except FileNotFoundError:
        print(f"firm: {provider} CLI binary is unavailable", file=sys.stderr)
        return 2

    if parsed.get("help_or_version"):
        clean_env = _scrub_base_env(dict(os.environ), child_marker=False)
        proc = subprocess.run([real_exe, *rest], env=clean_env, check=False)
        return proc.returncode

    if provider == "agy" and parsed.get("resume_id"):
        db_path = (
            Path(config["sessions_dir"])
            / "cli"
            / "agy"
            / "conversations"
            / f"{parsed['resume_id']}.db"
        )
        try:
            details = db_path.lstat()
        except FileNotFoundError:
            details = None
        if details is None or not stat.S_ISREG(details.st_mode):
            print(f"firm: unknown agy session {parsed['resume_id']}", file=sys.stderr)
            return 2

    agy_prompt = ""
    if provider == "agy":
        # Positionals are sent as given (`agy -p " "` is a prompt); stdin is stripped.
        prompt_parts = list(parsed["positionals"])
        stdin_bytes = _read_agy_stdin(bool(prompt_parts))
        stdin_text = stdin_bytes.decode("utf-8", errors="replace").strip() if stdin_bytes else ""
        if not prompt_parts and stdin_text:
            agy_prompt = stdin_text
        elif prompt_parts and stdin_text:
            agy_prompt = "\n\n".join(prompt_parts) + "\n\n" + stdin_text
        else:
            agy_prompt = "\n\n".join(prompt_parts)
        if not agy_prompt:
            print("firm: missing instruction for agy", file=sys.stderr)
            return 2
    token_path = Path(config["credentials_dir"]) / "activation-token"
    try:
        token_details = token_path.lstat()
        if not stat.S_ISREG(token_details.st_mode):
            raise ValueError("invalid activation token file")
        activation_token = token_path.read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        print("firm: execution credentials are unavailable", file=sys.stderr)
        return 75

    status, response = _http_json(
        config["llm_url"] + "/start",
        activation_token,
        {
            "provider": provider,
            "effort": parsed["effort"],
            "resumed": bool(parsed["resumed"]),
        },
        timeout=30.0,
    )
    if status == 401:
        print("firm: LLM CLI tools exist only during your work period", file=sys.stderr)
        return 75
    if status != 200 or response.get("status") != "granted":
        reason = response.get("reason")
        print(_format_refusal(provider, response, parsed["effort"]), file=sys.stderr)
        return 75 if reason in _TRANSIENT_REFUSALS or status >= 500 else 2

    return _run_managed(provider, parsed, response, config, real_exe, agy_prompt)


if __name__ == "__main__":
    sys.exit(main())
