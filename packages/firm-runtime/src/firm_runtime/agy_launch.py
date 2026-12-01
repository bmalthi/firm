"""Standalone guest AGY preparation, admission gate and supervised native process."""

from __future__ import annotations

import json
import math
import os
import re
import runpy
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.error
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

try:  # The host imports this module; the sandbox runs it beside its staged helper.
    from . import guest_support
except ImportError:
    guest_support = SimpleNamespace(
        **runpy.run_path(str(Path(__file__).with_name("guest-support")))
    )

NATIVE_TOOLS = guest_support.AGY_NATIVE_TOOLS
NATIVE_INVENTORY = guest_support.AGY_NATIVE_INVENTORY
MODE_TOOLS = {"role": NATIVE_TOOLS, "tool_free": []}
STARTUP_MARGIN = guest_support.AGY_STARTUP_MARGIN
MAX_EVENT_BYTES = 1024 * 1024
NATIVE_ID = guest_support.AGY_NATIVE_ID


def _settings(mode):
    return guest_support.agy_settings(mode)


def _absolute(name):
    value = os.environ.get(name, "")
    if not value.startswith("/"):
        raise ValueError("expected an absolute layout path")
    return Path(value)


def _directory(path):
    guest_support.safe_directory(path)


def _write(path, content):
    """Replace only ordinary Firm settings, never follow a role-created link."""
    guest_support.write_atomic(path, content.encode())


def _mode_tools(mode):
    if mode not in MODE_TOOLS:
        raise ValueError("invalid AGY mode")
    return MODE_TOOLS[mode]


def _mcp_settings(mode):
    if mode != "role":
        return None
    names = json.loads(os.environ["FIRM_AGY_MCP_TOOLS"])
    if (
        not isinstance(names, list)
        or not names
        or any(
            not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
            for name in names
        )
    ):
        raise ValueError("invalid Firm tool catalog")
    timeout = float(os.environ["FIRM_AGY_MCP_TIMEOUT"])
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("invalid Firm tool timeout")
    return {
        "mcpServers": {
            "firm": {
                "serverUrl": os.environ["FIRM_AGY_MCP_URL"],
                "headers": {"Authorization": "Bearer " + os.environ["FIRM_ACTIVATION_TOKEN"]},
                # AGY 1.5.3 silently ignores the whole server when this is a JSON float.
                "timeoutSeconds": math.ceil(timeout),
                "enabledTools": names,
                "tools": {name: {"eager": True} for name in names},
            }
        }
    }


def _resume_arguments(native_id, home):
    if not native_id:
        return []
    if not NATIVE_ID.fullmatch(native_id):
        raise ValueError("invalid AGY conversation ID")
    directory = home / ".gemini/antigravity-cli/conversations"
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise ValueError("AGY conversation directory must not be a link")
    if not stat.S_ISREG((directory / f"{native_id}.db").lstat().st_mode):
        raise ValueError("AGY resume requires an existing regular conversation file")
    return ["--conversation", native_id]


def _home():
    session = os.environ["FIRM_RUNTIME_SESSION_ID"]
    if str(UUID(session)) != session:
        raise ValueError("runtime session must be a canonical UUID")
    root = _absolute("FIRM_PRIVATE_HOME") / ".firm"
    for directory in (root, root / "agy-sessions", root / "agy-sessions" / session):
        _directory(directory)
    return root / "agy-sessions" / session


def _link_ephemeral(path, source):
    # Credentials live in the sandbox's ephemeral credential directory, not in
    # retained native conversation state. Replace stale links from interrupted runs.
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        raise ValueError("invalid AGY credential path")
    path.symlink_to(source)


def _prepare_home(mode):
    os.umask(0o077)
    tools = _mode_tools(mode)
    home = _home()
    for path in (
        home / ".gemini",
        home / ".gemini/antigravity-cli",
        home / ".gemini/config",
        home / ".gemini/config/agents",
    ):
        _directory(path)
    _cleanup(home)  # Remove stale credential links before any settings work.
    credentials = _absolute("FIRM_CREDENTIALS_DIR")
    auth = home / ".gemini/antigravity-cli/antigravity-oauth-token"
    _link_ephemeral(auth, credentials / "agy-auth")
    _write(home / ".gemini/antigravity-cli/settings.json", json.dumps(_settings(mode)))
    _write(
        home / ".gemini/config/config.json", json.dumps({"userSettings": {"useAiCredits": False}})
    )
    mcp = _mcp_settings(mode)
    mcp_path = home / ".gemini/config/mcp_config.json"
    if mcp is not None:
        _write(credentials / "agy-mcp", json.dumps(mcp))
        _link_ephemeral(mcp_path, credentials / "agy-mcp")
    else:
        mcp_path.unlink(missing_ok=True)
    instructions_name = "role-instructions" if mode == "role" else "summary-instructions"
    instructions = (credentials / instructions_name).read_text()
    _write(
        home / f".gemini/config/agents/firm-{mode}.md",
        f"---\nname: firm-{mode}\ndescription: Firm-owned {mode} agent.\n"
        f"tools: {json.dumps(tools)}\ninheritCustomizations: false\n"
        "mainAgent: true\nsubagent: false\n---\n" + instructions,
    )
    return home, auth


def _print_timeout(auth):
    # Native reads credentials once: yield before expiry poisons the conversation.
    # The dispatcher separately owns the activity-extended inactivity deadline.
    return ["--print-timeout", f"{guest_support.agy_print_timeout(auth)}s"]


def _event(kind, code=None):
    guest_support.emit_launch_failed(kind, code)


def _begin_activation(url, token):
    return guest_support.begin_gate(url, token)


def _environment(home, mode="role"):
    # Preserve guest networking, identity and (for roles) git, Docker and the session
    # bus; never role admission secrets, API keys or provider endpoint overrides.
    return guest_support.agy_environment(home, os.environ, mode)


def _relay(stream, expected, failed):
    """Forward bounded native lines, terminating a silently fresh resume immediately."""
    try:
        while line := stream.readline(MAX_EVENT_BYTES + 1):
            if len(line) > MAX_EVENT_BYTES:
                _event("launcher_setup", "event_too_large")
                failed.set()
                return
            if expected:
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    event = None
                if (
                    isinstance(event, dict)
                    and event.get("event") == "init"
                    and event.get("conversation_id") != expected
                ):
                    _event("launcher_setup", "resume_id_mismatch")
                    failed.set()
                    return
            sys.stdout.write(line.decode(errors="replace"))
            sys.stdout.flush()
    except OSError:
        _event("launcher_setup", "output_unavailable")
        failed.set()


def _run(command, home, mode="role"):
    expected = os.environ.get("FIRM_AGY_NATIVE_ID", "")
    if expected:
        print(
            json.dumps({"type": "firm.agy_expected_session", "conversation_id": expected}),
            flush=True,
        )
    process = subprocess.Popen(
        command, env=_environment(home, mode), start_new_session=True, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL
    )
    failed = threading.Event()
    relay = threading.Thread(target=_relay, args=(process.stdout, expected, failed), daemon=True)
    stop_deadline = None

    def forward(signum, _frame):
        nonlocal stop_deadline
        stop_deadline = time.monotonic() + 5
        try:
            os.killpg(process.pid, signum)
        except (ProcessLookupError, PermissionError):
            # macOS reports a group whose process exited but is not yet reaped as EPERM.
            pass

    previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGINT)}
    relay.start()
    try:
        while True:
            if failed.is_set():
                forward(signal.SIGKILL, None)
            try:
                code = process.wait(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                if stop_deadline is not None and time.monotonic() >= stop_deadline:
                    forward(signal.SIGKILL, None)
    finally:
        forward(signal.SIGKILL, None)
        process.wait()
        relay.join(timeout=5)
        if not relay.is_alive():
            process.stdout.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return 71 if failed.is_set() or relay.is_alive() else code


def _cleanup(home):
    # Refuse symlinked parent directories even on a failed preparation path.
    for relative in (
        ".gemini/antigravity-cli/antigravity-oauth-token",
        ".gemini/config/mcp_config.json",
    ):
        path = home / relative
        try:
            if all(
                stat.S_ISDIR(parent.lstat().st_mode) for parent in (home / ".gemini", path.parent)
            ):
                path.unlink(missing_ok=True)
        except OSError:
            pass


def main():
    home = None
    try:
        command = json.loads(os.environ["FIRM_AGY_ARGV"])
        if (
            not isinstance(command, list)
            or len(command) < 2
            or command[1] != "--print="
            or not all(isinstance(arg, str) and "\0" not in arg for arg in command)
        ):
            raise ValueError("invalid AGY argv")
        mode = os.environ["FIRM_AGY_MODE"]
        home = _home()
        home, auth = _prepare_home(mode)
        try:
            command += _resume_arguments(os.environ.get("FIRM_AGY_NATIVE_ID", ""), home)
        except (OSError, ValueError):
            _event("launcher_setup", "resume_state_missing")
            return 71
        role = mode == "role"
        token = os.environ["FIRM_ACTIVATION_TOKEN" if role else "FIRM_SUMMARY_TOKEN"]
        url = os.environ["FIRM_ACTIVATION_START_URL" if role else "FIRM_SUMMARY_START_URL"]
        if not _begin_activation(url, token):
            return 70
        if role and (llm_url := os.environ.pop("FIRM_LLM_URL", None)):
            runpy.run_path(str(_absolute("FIRM_CREDENTIALS_DIR") / "llm-cli"))["install_shims"](
                _absolute("FIRM_STATE_DIR"),
                _absolute("FIRM_CREDENTIALS_DIR"),
                _absolute("FIRM_PRIVATE_HOME"),
                llm_url,
            )
        with ExitStack() as stack:
            if os.environ.get("FIRM_CREDENTIALS_URL"):
                module = runpy.run_path(
                    str(_absolute("FIRM_CREDENTIALS_DIR") / "credential-mirror")
                )
                try:
                    stack.enter_context(
                        module["CredentialMirror"](_absolute("FIRM_CREDENTIALS_DIR") / "agy-auth")
                    )
                except module["MirrorUnavailable"]:
                    return 72
            # Shared mirror polling is harmless; native reads this token only once.
            # Bound generation by the token actually staged at native startup.
            try:
                command += _print_timeout(auth)
            except (KeyError, ValueError, OSError):
                _event("launcher_setup", "token_headroom")
                return 72
            return _run(command, home, mode)
    except (KeyError, OSError, ValueError, TypeError, urllib.error.URLError):
        _event("launcher_setup", "settings_invalid")
        return 71
    finally:
        if home is not None:
            _cleanup(home)


if __name__ == "__main__":
    sys.exit(main())
