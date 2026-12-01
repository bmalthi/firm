"""Standard-library helpers shared by the guest launchers and the guest LLM CLI runner.

Inside the sandbox this file is staged as ``guest-support`` beside the launchers in
``FIRM_CREDENTIALS_DIR`` and loaded by path; on the host it is an ordinary module.
It must never import ``firm_runtime``: guest code has no host package. Untrusted JSON is
read only through ``strict_json``, the sandbox package's one decoder: imported on the
host, and in the guest loaded from ``strict-json``, staged beside this file.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import runpy
import stat
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

if __package__:
    from firm_sandbox import strict_json
else:  # Run by path in the guest, where no package is installed.
    strict_json = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("strict-json"))))

GATE_TIMEOUT = 10
# AGY reads its token once at startup; generation must end before that token expires.
AGY_STARTUP_MARGIN = 300
AGY_NATIVE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")

# Declared tools are not a security boundary: strict scoped permissions also apply.
AGY_NATIVE_TOOLS = [
    "view_file",
    "list_dir",
    "grep_search",
    "find_by_name",
    "run_command",
    "command_status",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "search_web",
    "generate_image",
]
AGY_NATIVE_INVENTORY = [
    "ask_custom_permission",
    "ask_permission",
    "ask_question",
    "browser_click_element",
    "browser_drag_pixel_to_pixel",
    "browser_get_dom",
    "browser_get_network_request",
    "browser_input",
    "browser_list_network_requests",
    "browser_mouse_down",
    "browser_mouse_up",
    "browser_move_mouse",
    "browser_press_key",
    "browser_refresh_page",
    "browser_resize_window",
    "browser_scroll",
    "browser_scroll_dom",
    "browser_select_option",
    "browser_subagent",
    "call_mcp_tool",
    "capture_browser_console_logs",
    "capture_browser_screenshot",
    "click_browser_pixel",
    "command_status",
    "define_subagent",
    "delete_knowledge",
    "execute_browser_javascript",
    "find_by_name",
    "finish",
    "generate_image",
    "grep_search",
    "invoke_subagent",
    "list_browser_pages",
    "list_dir",
    "list_permissions",
    "list_plugin_accounts",
    "list_resources",
    "manage_inbox",
    "manage_subagents",
    "manage_task",
    "multi_replace_file_content",
    "notebook_edit",
    "notebook_execution",
    "open_browser_url",
    "read_browser_page",
    "read_resource",
    "read_url_content",
    "replace_file_content",
    "run_command",
    "run_workflow",
    "schedule",
    "search_marketplace",
    "search_web",
    "sed_file",
    "send_command_input",
    "send_message",
    "view_file",
    "wait",
    "wait_5_seconds",
    "write_to_file",
]

# The guest variables an AGY child keeps in every mode. AGY's HOME is its own session
# folder, so the role's shell, proxy, certificates and Playwright cache are named here.
_AGY_ENVIRONMENT = (
    "PATH",
    "USER",
    "LOGNAME",
    "LANG",
    "SHELL",
    "TMPDIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "PLAYWRIGHT_BROWSERS_PATH",
    "PLAYWRIGHT_SKIP_BROWSER_GC",
    "XDG_RUNTIME_DIR",
)
AGY_MODES = ("role", "llm", "tool_free")

# The largest token counter read from any provider stream: far above any real session,
# and far enough below SQLite's signed 64-bit INTEGER that summing a session's
# activations cannot overflow it either.
MAX_TOKEN_COUNT = 2**50
# The longest reply read from the host runtime; a longer one is no reply.
MAX_HOST_REPLY_BYTES = 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect, so a bearer token is never forwarded to another URL."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def call_host(
    url: str, token: str, *, payload: object = None, method: str = "GET", timeout: float
) -> tuple[int | None, dict | None]:
    """Send one request to the host runtime; return its status and its JSON object reply.

    The host is the guest's gateway, reached directly: no proxy the environment names
    (``http_proxy``, ``all_proxy``) is consulted, whatever ``no_proxy`` covers, and no
    redirect is followed, so the bearer ``token`` reaches only ``url``. ``payload`` is
    sent as JSON. The status is None when the host could not be reached; the reply is
    None unless it is a JSON object within ``MAX_HOST_REPLY_BYTES``.
    """
    headers = {"Authorization": f"Bearer {token}"}
    data = None if method == "GET" else b""
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = strict_json.json_text(payload).encode()
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as refusal:
            response = refusal
        with response:
            status, raw = response.status, response.read(MAX_HOST_REPLY_BYTES + 1)
    except (OSError, http.client.HTTPException):
        return None, None
    if len(raw) > MAX_HOST_REPLY_BYTES:
        return status, None
    try:
        reply = strict_json.json_value(raw)
    except ValueError:
        return status, None
    return status, reply if isinstance(reply, dict) else None


def safe_directory(path: Path) -> Path:
    """Ensure one real 0700 directory of this user, never following a role-created link."""
    try:
        details = path.lstat()
    except FileNotFoundError:
        path.mkdir(mode=0o700)
        return path
    if not stat.S_ISDIR(details.st_mode):
        raise ValueError(f"{path} must be a real directory")
    if details.st_uid != os.getuid():
        raise ValueError(f"{path} must belong to the current user")
    path.chmod(0o700)
    return path


def write_atomic(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Atomically replace an ordinary file without following an existing link."""
    try:
        existing = path.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None and not stat.S_ISREG(existing.st_mode):
        raise ValueError(f"{path} must be a regular file")
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".firm-")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def absolute_env_path(name: str) -> Path:
    """The absolute path in environment variable ``name``."""
    value = os.environ.get(name, "")
    if not value.startswith("/"):
        raise ValueError(f"{name} must be an absolute path")
    return Path(value)


def runtime_session_uuid(value: str) -> str:
    """``value``, which must be a canonical UUID."""
    try:
        parsed = UUID(value)
    except (TypeError, ValueError):
        raise ValueError("runtime session must be a UUID") from None
    if str(parsed) != value:
        raise ValueError("runtime session must be a canonical UUID")
    return value


def launch_command(variable: str, message: str) -> list[str]:
    """The provider command list in JSON environment variable ``variable``.

    The host's provider adapter encodes this list and sets it in the run's environment
    before the launcher starts; no role can write it, so it is trusted JSON and read
    with the standard decoder. Its shape is still checked.
    """
    command = json.loads(os.environ[variable])
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(arg, str) and "\0" not in arg for arg in command)
    ):
        raise ValueError(message)
    return command


def install_llm_shims(llm_url: str) -> None:
    """Install the staged guest LLM CLI's shims for this role."""
    runpy.run_path(str(absolute_env_path("FIRM_CREDENTIALS_DIR") / "llm-cli"))["install_shims"](
        absolute_env_path("FIRM_STATE_DIR"),
        absolute_env_path("FIRM_CREDENTIALS_DIR"),
        absolute_env_path("FIRM_SESSIONS_DIR"),
        llm_url,
    )


def scrub_launcher_env(
    source: dict[str, str], *, keep: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Return ``source`` without ``FIRM_*`` launcher plumbing except explicitly kept keys."""
    return {k: v for k, v in source.items() if not k.startswith("FIRM_") or k in keep}


def emit_launch_failed(kind: str, code: str | None = None) -> None:
    """Print the one secret-free launch failure event the host parsers recognize."""
    event = {"type": "firm.launch_failed", "kind": kind}
    if code is not None:
        event["code"] = code
    print(strict_json.json_text(event), flush=True)


def safe_http_code(value: object) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
        return f"http_{value}"
    return None


def begin_gate(url: str, token: str) -> bool:
    """Pass the one-use host admission gate before any provider process starts."""
    if not url or not token:
        emit_launch_failed("activation_gate")
        return False
    status, _ = call_host(url, token, method="POST", timeout=GATE_TIMEOUT)
    if status == 200:
        return True
    emit_launch_failed(
        "activation_gate", "connection" if status is None else safe_http_code(status)
    )
    return False


def agy_settings(mode: str) -> dict:
    """Native AGY permissions: roles keep Firm MCP, LLM calls do not, tool-free has nothing."""
    if mode not in AGY_MODES:
        raise ValueError("invalid AGY mode")
    denied = ["read_url(*)", "execute_url(*)"]
    if mode != "role":
        denied.append("mcp(*)")
    if mode == "tool_free":
        denied += [
            f"{name}(*)"
            for name in sorted(set(AGY_NATIVE_INVENTORY) | {"command", "read_file", "write_file"})
        ]
    # Native strict approvals deny task reads; roles use VM/UID isolation,
    # like Codex/Claude, with the policy verified against AGY 1.5.3.
    return {
        "useG1Credits": False,
        "toolPermission": "strict" if mode == "tool_free" else "always-proceed",
        "agentMode": "accept-edits",
        "permissions": {"deny": denied},
    }


def agy_environment(
    home: Path,
    source: dict[str, str],
    mode: str,
    *,
    private_home: Path | None = None,
) -> dict[str, str]:
    """An allowlisted AGY child environment: no admission secrets, API keys or overrides.

    Every mode keeps the guest's shell, proxy, certificates and Playwright cache. A
    role and an LLM call also keep Docker, the session bus and git identity; only a
    role keeps the GitHub credential helper's inputs. Tool-free runs keep none of those.
    """
    if mode not in AGY_MODES:
        raise ValueError("invalid AGY mode")
    result = {key: source[key] for key in _AGY_ENVIRONMENT if key in source}
    if mode != "tool_free":
        names = {"DBUS_SESSION_BUS_ADDRESS"}
        prefixes: tuple[str, ...] = ("DOCKER_", "GIT_AUTHOR_", "GIT_COMMITTER_")
        if mode == "role":
            names |= {"FIRM_CREDENTIALS_DIR", "FIRM_GITHUB_URL"}
            prefixes = ("DOCKER_", "GIT_")
        result.update(
            (key, value)
            for key, value in source.items()
            if key in names or key.startswith(prefixes)
        )
    result.update(HOME=str(home), AGY_CLI_DISABLE_AUTO_UPDATE="true")
    if mode == "role" and private_home is not None:
        result["XDG_CONFIG_HOME"] = str(safe_directory(private_home / ".config"))
        result["XDG_DATA_HOME"] = str(
            safe_directory(safe_directory(private_home / ".local") / "share")
        )
        result["XDG_CACHE_HOME"] = str(safe_directory(private_home / ".cache"))
        if "TMPDIR" not in result:
            result["TMPDIR"] = str(safe_directory(home / "tmpdir"))
    else:
        for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
            result[key] = str(safe_directory(home / key.lower()))
        if mode != "llm" or "TMPDIR" not in result:
            result["TMPDIR"] = str(safe_directory(home / "tmpdir"))
    return result


def agy_print_timeout(auth_path: Path, margin: int = AGY_STARTUP_MARGIN) -> int:
    """Whole seconds AGY may generate before the token it read at startup expires.

    The auth file is the role's AGY session file, so it is read as untrusted JSON;
    anything unusable in it raises ValueError.
    """
    value = strict_json.json_value(Path(auth_path).read_bytes())
    stamp = strict_json.text(strict_json.mapping(value, "token"), "expiry")
    if stamp is None:
        raise ValueError("AGY token expiry is unreadable")
    expiry = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if expiry.tzinfo is None:
        raise ValueError("AGY token expiry requires timezone")
    try:
        timeout = math.floor(expiry.timestamp() - time.time() - margin - 1)
    except OverflowError:  # An expiry that leaves the datetime range once in UTC.
        raise ValueError("AGY token expiry is unreadable") from None
    if timeout < 1:
        raise ValueError("AGY token has insufficient startup headroom")
    return timeout


def safe_call_id(value: object) -> str | None:
    """Return a bounded ASCII tool call identifier, or None if malformed."""
    if (
        isinstance(value, str)
        and 0 < len(value) <= 128
        and all((char.isascii() and char.isalnum()) or char in "._:-" for char in value)
    ):
        return value
    return None


def codex_image_call_id(payload: dict) -> str | None:
    """The bounded identifier of a Codex image generation call, if it reports one."""
    return safe_call_id(strict_json.text(payload, "call_id")) or safe_call_id(
        strict_json.text(payload, "id")
    )


def codex_image_generation(record_type: str | None, payload: dict | None) -> bool:
    """Whether a rollout record of ``record_type`` with ``payload`` is an image generation."""
    payload_type = strict_json.text(payload, "type")
    if record_type == "response_item":
        return payload_type == "image_generation_call" or (
            payload_type == "function_call"
            and strict_json.text(payload, "name") in ("image_gen", "image_gen.generation")
        )
    return record_type == "event_msg" and payload_type == "image_generation_end"


def _codex_image_generation(payload: dict) -> dict:
    """Project a secret-free image generation tool call telemetry record."""
    event: dict[str, object] = {
        "type": "firm.telemetry",
        "provider": "codex",
        "tool_call": "image_generation",
    }
    call_id = codex_image_call_id(payload)
    if call_id is not None:
        event["call_id"] = call_id
    return event


def safe_limit_id(value: object) -> str | None:
    """Return a bounded ASCII Codex rate-limit identifier, or None if malformed."""
    if isinstance(value, str) and 0 < len(value) <= 64 and all(
        (char.isascii() and char.isalnum()) or char in "._-" for char in value
    ):
        return value
    return None


def codex_rate_limits(value: dict | None) -> dict | None:
    """Copy only Codex's numeric rollout allowance windows into bounded telemetry."""
    if value is None:
        return None
    result: dict[str, object] = {}
    limit_id = safe_limit_id(strict_json.text(value, "limit_id"))
    if limit_id is not None:
        result["limit_id"] = limit_id
    for name in ("primary", "secondary"):
        source = strict_json.mapping(value, name)
        used = strict_json.number(source, "used_percent")
        reset = strict_json.number(source, "resets_at")
        if used is None or used < 0 or reset is None or not 0 < reset <= 253402300799:
            continue
        result[name] = {"used_percent": used, "resets_at": reset}
    return result if "primary" in result or "secondary" in result else None


def codex_usage_event(record: dict) -> dict | None:
    """Project Codex usage, tool and model identity; never emit transcript content."""
    payload = strict_json.mapping(record, "payload")
    if payload is None:
        return None
    record_type = strict_json.text(record, "type")
    payload_type = strict_json.text(payload, "type")
    if record_type == "turn_context":
        model = strict_json.text(payload, "model")
        if model and model.strip():
            return {"type": "firm.telemetry", "provider": "codex", "model": model}
        return None
    if codex_image_generation(record_type, payload):
        return _codex_image_generation(payload)
    if record_type != "event_msg":
        return None
    if payload_type == "context_compacted":
        return {"type": "firm.telemetry", "provider": "codex", "native_compaction": True}
    if payload_type != "token_count":
        return None
    info = strict_json.mapping(payload, "info")

    def counters(value: dict | None) -> dict:
        return {
            key: count
            for key in (
                "input_tokens",
                "cached_input_tokens",
                "output_tokens",
                "reasoning_output_tokens",
                "total_tokens",
            )
            if (count := strict_json.integer(value, key, MAX_TOKEN_COUNT)) is not None
        }

    usage: dict[str, object] = {
        "last_token_usage": counters(strict_json.mapping(info, "last_token_usage")),
        "total_token_usage": counters(strict_json.mapping(info, "total_token_usage")),
    }
    rate_limits = codex_rate_limits(strict_json.mapping(payload, "rate_limits"))
    window = strict_json.integer(info, "model_context_window", MAX_TOKEN_COUNT)
    if window:
        usage["model_context_window"] = window
    if not usage["last_token_usage"] and not usage["total_token_usage"] and not rate_limits:
        return None
    event: dict[str, object] = {"type": "firm.telemetry", "provider": "codex", "usage": usage}
    if rate_limits:
        event["rate_limits"] = rate_limits
    return event


def codex_rollouts(root: Path) -> list[Path]:
    return [path for path in root.glob("**/*.jsonl") if path.is_file() and not path.is_symlink()]


def codex_scan_rollouts(root: Path, offsets: dict[Path, int], emit) -> None:
    """Emit projected telemetry for complete new rollout lines; keep partial lines."""
    for path in codex_rollouts(root):
        offset = offsets.get(path, 0)
        try:
            size = path.stat().st_size
            if size < offset:
                offset = 0
            with path.open("rb") as handle:
                handle.seek(offset)
                data = handle.read()
                end = handle.tell()
        except OSError:
            continue
        complete, separator, remainder = data.rpartition(b"\n")
        if not separator:
            offsets[path] = offset
            continue
        offsets[path] = end - len(remainder)
        for _, record in strict_json.json_objects(complete):
            event = codex_usage_event(record)
            if event is not None:
                emit(strict_json.json_text(event))
