"""Guest-side setup and activation gate for the Claude sandbox adapter."""

from __future__ import annotations

import json
import os
import runpy
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

try:  # The host imports this module; the sandbox runs it beside its staged helper.
    from . import guest_support
except ImportError:
    guest_support = SimpleNamespace(
        **runpy.run_path(str(Path(__file__).with_name("guest-support")))
    )


def _absolute(name: str) -> Path:
    value = os.environ.get(name, "")
    if not value.startswith("/"):
        raise ValueError(f"{name} must be an absolute path")
    return Path(value)


# The sandbox entrypoint supplies FIRM_CREDENTIALS_DIR; the runtime supplies the
# state and private-home paths from the sandbox layout. Nothing here is fixed.
def _claude_home() -> Path:
    return _absolute("FIRM_STATE_DIR") / "claude"


def _auth_source() -> Path:
    return _absolute("FIRM_CREDENTIALS_DIR") / "claude-auth"


def _session_root() -> Path:
    return _absolute("FIRM_PRIVATE_HOME") / ".firm" / "claude-sessions"


def _uuid(value: str) -> str:
    try:
        parsed = UUID(value)
    except (TypeError, ValueError):
        raise ValueError("runtime session must be a UUID") from None
    if str(parsed) != value:
        raise ValueError("runtime session must be a canonical UUID")
    return value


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


def _begin_activation(url: str, token: str) -> bool:
    """Enter the one-use role or summary gate; a summary gate grants no role/MCP authority."""
    return guest_support.begin_gate(url, token)


def main() -> int:
    try:
        command = json.loads(os.environ["FIRM_CLAUDE_ARGV"])
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(arg, str) and "\0" not in arg for arg in command)
        ):
            raise ValueError("invalid Claude command")
        _prepare_home(os.environ["FIRM_RUNTIME_SESSION_ID"])
        _prepare_auth(os.environ["FIRM_CLAUDE_AUTH_KIND"])
        if os.environ.get("FIRM_SUMMARY_RUN") == "1":
            token = os.environ.get("FIRM_SUMMARY_TOKEN", "")
            if not _begin_activation(os.environ.get("FIRM_SUMMARY_START_URL", ""), token):
                return 70
            for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
                os.environ.pop(name, None)
            claude_home = _claude_home()
            os.environ["CLAUDE_CONFIG_DIR"] = str(claude_home)
            # The guest denies the nested namespaces Claude's optional subprocess
            # environment sandbox requires, for workers as well as roles.
            os.environ["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "0"
            if os.environ.get("FIRM_CREDENTIALS_URL"):
                mirror = runpy.run_path(str(_auth_source().parent / "credential-mirror"))
                return mirror["run_claude"](command, claude_home / ".credentials.json")
            os.execvpe(command[0], command, os.environ)
            return 0
        token = os.environ["FIRM_ACTIVATION_TOKEN"]
        if not token:
            raise ValueError("missing activation token")
        if not _begin_activation(os.environ["FIRM_ACTIVATION_START_URL"], token):
            return 70
        if llm_url := os.environ.pop("FIRM_LLM_URL", None):
            runpy.run_path(str(_auth_source().parent / "llm-cli"))["install_shims"](
                _absolute("FIRM_STATE_DIR"),
                _absolute("FIRM_CREDENTIALS_DIR"),
                _absolute("FIRM_PRIVATE_HOME"),
                llm_url,
            )

        # The selected account token is the only provider credential source.
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
            os.environ.pop(name, None)
        claude_home = _claude_home()
        os.environ["CLAUDE_CONFIG_DIR"] = str(claude_home)
        # The role runs as an ordinary account inside the firm's Linux VM, whose
        # policy denies the nested namespaces Claude's optional PID sandbox needs.
        os.environ["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "0"
        if os.environ.get("FIRM_CREDENTIALS_URL"):
            mirror = runpy.run_path(str(_auth_source().parent / "credential-mirror"))
            return mirror["run_claude"](command, claude_home / ".credentials.json")
        os.execvpe(command[0], command, os.environ)
    except (KeyError, OSError, ValueError, json.JSONDecodeError):
        guest_support.emit_launch_failed("launcher_setup")
        return 71
    return 71


if __name__ == "__main__":
    sys.exit(main())
