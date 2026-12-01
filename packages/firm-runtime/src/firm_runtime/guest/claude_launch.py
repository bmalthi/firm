"""Guest-side setup and activation gate for the Claude sandbox adapter."""

from __future__ import annotations

import json
import math
import os
import runpy
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

if __package__:  # The host imports this module; the sandbox runs it beside its staged helper.
    from . import guest_support
else:
    guest_support = SimpleNamespace(
        **runpy.run_path(str(Path(__file__).with_name("guest-support")))
    )

_absolute = guest_support.absolute_env_path
_uuid = guest_support.runtime_session_uuid


# The sandbox entrypoint supplies FIRM_CREDENTIALS_DIR; the runtime supplies the
# state and sessions paths from the sandbox layout. Nothing here is fixed.
def _claude_home() -> Path:
    return _absolute("FIRM_STATE_DIR") / "harness"


def _auth_source() -> Path:
    return _absolute("FIRM_CREDENTIALS_DIR") / "provider-auth"


def _session_root() -> Path:
    return _absolute("FIRM_SESSIONS_DIR") / "sessions"


def _prepare_home(runtime_session_id: str) -> None:
    os.umask(0o077)
    sessions = _session_root()
    guest_support.safe_directory(sessions.parent)
    guest_support.safe_directory(sessions)
    session_root = sessions / _uuid(runtime_session_id)
    guest_support.safe_directory(session_root)
    projects = session_root / "projects"
    guest_support.safe_directory(projects)

    claude_home = _claude_home()
    claude_home.mkdir(mode=0o700)
    (claude_home / "projects").symlink_to(projects, target_is_directory=True)


def _prepare_auth(kind: str) -> None:
    if kind == "oauth-token":
        if not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
            raise ValueError("missing Claude OAuth token")
        return
    if kind == "credentials-json":
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        credentials = _claude_home() / ".credentials.json"
        shutil.copyfile(_auth_source(), credentials)
        credentials.chmod(0o600)
        return
    raise ValueError("invalid Claude authentication kind")


def _prepare_mcp(token: str) -> Path:
    url = os.environ["FIRM_CLAUDE_MCP_URL"]
    if not url:
        raise ValueError("missing Claude MCP URL")
    timeout = float(os.environ["FIRM_CLAUDE_MCP_TIMEOUT"])
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("invalid Claude MCP timeout")
    config = {
        "mcpServers": {
            "firm": {
                "type": "http",
                "url": url,
                "headers": {"Authorization": "Bearer " + token},
                # Per-server milliseconds also raise Claude's HTTP idle timeout.
                "timeout": math.ceil(timeout * 1000),
            }
        }
    }
    path = _absolute("FIRM_CREDENTIALS_DIR") / "provider-mcp"
    guest_support.write_atomic(path, json.dumps(config).encode())
    return path


def _begin_activation(url: str, token: str) -> bool:
    """Enter the one-use role or summary gate; a summary gate grants no role/MCP authority."""
    return guest_support.begin_gate(url, token)


def _child_env(auth_kind: str, claude_home: Path, *, summary: bool) -> dict[str, str]:
    keep = frozenset() if summary else frozenset({"FIRM_CREDENTIALS_DIR", "FIRM_GITHUB_URL"})
    env = guest_support.scrub_launcher_env(os.environ, keep=keep)
    # The selected account token is the only provider credential source.
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        env.pop(name, None)
    if auth_kind == "credentials-json":
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    env["CLAUDE_CONFIG_DIR"] = str(claude_home)
    # The role runs as an ordinary account inside the firm's Linux VM, whose
    # policy denies the nested namespaces Claude's optional PID sandbox needs.
    env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "0"
    return env


def main() -> int:
    try:
        command = guest_support.launch_command("FIRM_CLAUDE_ARGV", "invalid Claude command")
        _prepare_home(os.environ["FIRM_RUNTIME_SESSION_ID"])
        auth_kind = os.environ["FIRM_CLAUDE_AUTH_KIND"]
        _prepare_auth(auth_kind)
        if os.environ.get("FIRM_SUMMARY_RUN") == "1":
            token = os.environ.get("FIRM_SUMMARY_TOKEN", "")
            if not _begin_activation(os.environ.get("FIRM_SUMMARY_START_URL", ""), token):
                return 70
            claude_home = _claude_home()
            child_env = _child_env(auth_kind, claude_home, summary=True)
            mirror = runpy.run_path(str(_auth_source().parent / "credential-mirror"))
            return mirror["run_claude"](command, claude_home / ".credentials.json", env=child_env)
        token = os.environ["FIRM_ACTIVATION_TOKEN"]
        if not token:
            raise ValueError("missing activation token")
        if not _begin_activation(os.environ["FIRM_ACTIVATION_START_URL"], token):
            return 70
        _prepare_mcp(token)
        if llm_url := os.environ.pop("FIRM_LLM_URL", None):
            guest_support.install_llm_shims(llm_url)

        claude_home = _claude_home()
        child_env = _child_env(auth_kind, claude_home, summary=False)
        mirror = runpy.run_path(str(_auth_source().parent / "credential-mirror"))
        return mirror["run_claude"](command, claude_home / ".credentials.json", env=child_env)
    except (KeyError, OSError, ValueError, json.JSONDecodeError):
        guest_support.emit_launch_failed("launcher_setup")
        return 71


if __name__ == "__main__":
    sys.exit(main())
