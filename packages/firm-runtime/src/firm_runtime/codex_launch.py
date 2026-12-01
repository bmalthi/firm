"""Guest-side setup and activation gate for the Codex sandbox adapter."""

from __future__ import annotations

import json
import os
import runpy
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

try:  # The host imports this module; the sandbox runs it beside its staged helper.
    from . import guest_support
except ImportError:
    guest_support = SimpleNamespace(
        **runpy.run_path(str(Path(__file__).with_name("guest-support")))
    )

# Native NDJSON and projected rollout telemetry share one stdout. Whole lines are
# written under this lock: pipe writes above PIPE_BUF are otherwise interleaved.
_stdout_lock = threading.Lock()


def _absolute(name: str) -> Path:
    value = os.environ.get(name, "")
    if not value.startswith("/"):
        raise ValueError(f"{name} must be an absolute path")
    return Path(value)


# The sandbox entrypoint supplies FIRM_CREDENTIALS_DIR; the runtime supplies the
# state and private-home paths from the sandbox layout. Nothing here is fixed.
def _codex_home() -> Path:
    return _absolute("FIRM_STATE_DIR") / "codex"


def _auth_source() -> Path:
    return _absolute("FIRM_CREDENTIALS_DIR") / "codex-auth"


def _session_root() -> Path:
    return _absolute("FIRM_PRIVATE_HOME") / ".firm" / "codex-sessions"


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
    session_roots = _session_root()
    guest_support.safe_directory(session_roots.parent)
    guest_support.safe_directory(session_roots)
    session_root = session_roots / _uuid(runtime_session_id)
    guest_support.safe_directory(session_root)
    sessions = guest_support.safe_directory(session_root / "sessions")
    generated_images = guest_support.safe_directory(session_root / "generated_images")

    codex_home = _codex_home()
    codex_home.mkdir(mode=0o700)
    auth = codex_home / "auth.json"
    shutil.copyfile(_auth_source(), auth)
    auth.chmod(0o600)
    (codex_home / "sessions").symlink_to(sessions, target_is_directory=True)
    (codex_home / "generated_images").symlink_to(generated_images, target_is_directory=True)


def _usage_event(record: object) -> dict | None:
    """Project Codex usage and model identity; never emit transcript content."""
    return guest_support.codex_usage_event(record)


def _emit(line: str) -> None:
    with _stdout_lock:
        sys.stdout.write(line if line.endswith("\n") else line + "\n")
        sys.stdout.flush()


def _scan_rollouts(root: Path, offsets: dict[Path, int]) -> None:
    guest_support.codex_scan_rollouts(root, offsets, _emit)


def _relay(stream) -> None:
    """Copy native NDJSON lines to stdout, never splitting one across telemetry."""
    try:
        for line in stream:
            _emit(line.decode(errors="replace"))
    except (OSError, ValueError):
        pass


def _run(command: list[str], sessions: Path) -> int:
    if os.environ.get("FIRM_CREDENTIALS_URL"):
        mirror = runpy.run_path(str(_auth_source().parent / "credential-mirror"))
        try:
            with mirror["CredentialMirror"](sessions.parent / "auth.json"):
                return _run_process(command, sessions)
        except mirror["MirrorUnavailable"]:
            return 72
    return _run_process(command, sessions)


def _run_process(command: list[str], sessions: Path) -> int:
    offsets = {path: path.stat().st_size for path in guest_support.codex_rollouts(sessions)}
    environment = dict(os.environ)
    # Codex 0.153.4 login and OpenAI provider overrides. The
    # copied auth.json and explicit launch settings own authentication/routing.
    for key in (
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CODEX_ACCESS_TOKEN",
        "OPENAI_ORGANIZATION",
        "OPENAI_PROJECT",
        "CODEX_REFRESH_TOKEN_URL_OVERRIDE",
        "CODEX_REVOKE_TOKEN_URL_OVERRIDE",
        "CODEX_APP_SERVER_LOGIN_CLIENT_ID",
    ):
        environment.pop(key, None)
    process = subprocess.Popen(command, env=environment, stdout=subprocess.PIPE)
    relay = threading.Thread(target=_relay, args=(process.stdout,), daemon=True)
    relay.start()

    def forward(signum, _frame):
        if process.poll() is None:
            process.send_signal(signum)

    previous = {
        signum: signal.signal(signum, forward) for signum in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        while process.poll() is None:
            _scan_rollouts(sessions, offsets)
            time.sleep(0.25)
        # A helper that inherited stdout may keep it open; never wait on it for long.
        relay.join(timeout=5)
        _scan_rollouts(sessions, offsets)
        return process.returncode
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        if not relay.is_alive() and process.stdout is not None:
            process.stdout.close()


def _begin_activation(url: str, token: str) -> bool:
    """Enter the one-use role or summary gate; a summary gate grants no role/MCP authority."""
    return guest_support.begin_gate(url, token)


def main() -> int:
    try:
        command = json.loads(os.environ["FIRM_CODEX_ARGV"])
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(arg, str) and "\0" not in arg for arg in command)
        ):
            raise ValueError("invalid Codex command")
        _prepare_home(os.environ["FIRM_RUNTIME_SESSION_ID"])
        if os.environ.get("FIRM_SUMMARY_RUN") == "1":
            token = os.environ.get("FIRM_SUMMARY_TOKEN", "")
            if not _begin_activation(os.environ.get("FIRM_SUMMARY_START_URL", ""), token):
                return 70
            codex_home = _codex_home()
            os.environ["CODEX_HOME"] = str(codex_home)
            return _run(command, codex_home / "sessions")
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
        codex_home = _codex_home()
        os.environ["CODEX_HOME"] = str(codex_home)
        return _run(command, codex_home / "sessions")
    except (KeyError, OSError, ValueError, json.JSONDecodeError):
        guest_support.emit_launch_failed("launcher_setup")
        return 71
    return 71


if __name__ == "__main__":
    sys.exit(main())
