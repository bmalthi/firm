"""Standard-library helpers shared by the guest launchers and the guest LLM CLI runner.

Inside the sandbox this file is staged as ``guest-support`` beside the launchers in
``FIRM_CREDENTIALS_DIR`` and loaded by path; on the host it is an ordinary module.
It must never import ``firm_runtime``: guest code has no host package.
"""

from __future__ import annotations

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
from uuid import UUID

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


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect, so a bearer token is never forwarded to another URL."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def open_without_redirects(request, *, timeout):
    return urllib.request.build_opener(NoRedirect).open(request, timeout=timeout)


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
    """The provider command list in JSON environment variable ``variable``."""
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
        absolute_env_path("FIRM_PRIVATE_HOME"),
        llm_url,
    )


def emit_launch_failed(kind: str, code: str | None = None) -> None:
    """Print the one secret-free launch failure event the host parsers recognize."""
    event = {"type": "firm.launch_failed", "kind": kind}
    if code is not None:
        event["code"] = code
    print(json.dumps(event), flush=True)


def safe_http_code(value: object) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
        return f"http_{value}"
    return None


def begin_gate(url: str, token: str) -> bool:
    """Pass the one-use host admission gate before any provider process starts."""
    if not url or not token:
        emit_launch_failed("activation_gate")
        return False
    request = urllib.request.Request(
        url, data=b"", method="POST", headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with open_without_redirects(request, timeout=GATE_TIMEOUT) as response:
            if response.status == 200:
                return True
            emit_launch_failed("activation_gate", safe_http_code(response.status))
    except urllib.error.HTTPError as exc:
        exc.close()
        emit_launch_failed("activation_gate", safe_http_code(exc.code))
    except (OSError, urllib.error.URLError):
        emit_launch_failed("activation_gate", "connection")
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


def agy_environment(home: Path, source: dict[str, str], mode: str) -> dict[str, str]:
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
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "TMPDIR"):
        result[key] = str(safe_directory(home / key.lower()))
    return result


def agy_print_timeout(auth_path: Path, margin: int = AGY_STARTUP_MARGIN) -> int:
    """Whole seconds AGY may generate before the token it read at startup expires."""
    try:
        value = json.loads(Path(auth_path).read_bytes())
        expiry = datetime.fromisoformat(value["token"]["expiry"].replace("Z", "+00:00"))
        if expiry.tzinfo is None:
            raise ValueError("AGY token expiry requires timezone")
        timeout = math.floor(expiry.timestamp() - time.time() - margin - 1)
    except (KeyError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError("AGY token expiry is unreadable") from exc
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


def _codex_image_generation(payload: dict) -> dict:
    """Project a secret-free image generation tool call telemetry record."""
    event: dict[str, object] = {
        "type": "firm.telemetry",
        "provider": "codex",
        "tool_call": "image_generation",
    }
    call_id = safe_call_id(payload.get("call_id")) or safe_call_id(payload.get("id"))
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


def codex_rate_limits(value: object) -> dict | None:
    """Copy only Codex's numeric rollout allowance windows into bounded telemetry."""
    if not isinstance(value, dict):
        return None
    result: dict[str, object] = {}
    limit_id = safe_limit_id(value.get("limit_id"))
    if limit_id is not None:
        result["limit_id"] = limit_id
    for name in ("primary", "secondary"):
        source = value.get(name)
        if not isinstance(source, dict):
            continue
        used, reset = source.get("used_percent"), source.get("resets_at")
        if type(used) not in (int, float) or type(reset) not in (int, float):
            continue
        try:
            used, reset = float(used), float(reset)
        except OverflowError:
            continue
        if (
            not math.isfinite(used)
            or used < 0
            or not math.isfinite(reset)
            or not 0 < reset <= 253402300799
        ):
            continue
        result[name] = {"used_percent": used, "resets_at": reset}
    return result if "primary" in result or "secondary" in result else None


def codex_usage_event(record: object) -> dict | None:
    """Project Codex usage, tool and model identity; never emit transcript content."""
    if not isinstance(record, dict):
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None
    record_type = record.get("type")
    if record_type == "turn_context":
        model = payload.get("model")
        if isinstance(model, str) and model.strip():
            return {"type": "firm.telemetry", "provider": "codex", "model": model}
        return None
    if record_type == "response_item":
        if payload.get("type") == "image_generation_call" or (
            payload.get("type") == "function_call"
            and payload.get("name") in {"image_gen", "image_gen.generation"}
        ):
            return _codex_image_generation(payload)
        return None
    if record_type != "event_msg":
        return None
    if payload.get("type") == "image_generation_end":
        return _codex_image_generation(payload)
    if payload.get("type") == "context_compacted":
        return {"type": "firm.telemetry", "provider": "codex", "native_compaction": True}
    if payload.get("type") != "token_count":
        return None
    info = payload.get("info")
    if not isinstance(info, dict):
        info = {}

    def counters(value: object) -> dict:
        if not isinstance(value, dict):
            return {}
        return {
            key: value[key]
            for key in (
                "input_tokens",
                "cached_input_tokens",
                "output_tokens",
                "reasoning_output_tokens",
                "total_tokens",
            )
            if type(value.get(key)) is int and value[key] >= 0
        }

    usage: dict[str, object] = {
        "last_token_usage": counters(info.get("last_token_usage")),
        "total_token_usage": counters(info.get("total_token_usage")),
    }
    rate_limits = codex_rate_limits(payload.get("rate_limits"))
    window = info.get("model_context_window")
    if type(window) is int and window > 0:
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
        for line in complete.splitlines():
            try:
                event = codex_usage_event(json.loads(line))
            except (ValueError, RecursionError):
                continue
            if event is not None:
                emit(json.dumps(event, separators=(",", ":")))
