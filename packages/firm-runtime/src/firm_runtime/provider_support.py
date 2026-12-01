"""Shared argument validation for provider adapters, and the Claude and Codex common steps."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from .prompt_assembly import render_invocation, standing
from .provider_contract import (
    ErrorKind,
    ProviderError,
    ProviderResult,
    ProviderSetupError,
    ProviderUsage,
    category_for_code,
    reset_at,
    retry_after_seconds,
    summary_error,
)
from .provider_definitions import PROVIDER_DEFINITIONS, resolve_model
from .summaries import SummaryOutput
from .tool_catalog import TOOL_DESCRIPTIONS

MCP_TIMEOUT_SECONDS = 120


def role_mcp_settings(request) -> tuple[tuple[str, ...], int]:
    """Validate Firm exposure and return the MCP call timeout in seconds."""
    names = request.offered_tools
    if (
        not isinstance(names, tuple)
        or any(
            not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
            for name in names
        )
        or len(set(names)) != len(names)
        or not set(names) <= TOOL_DESCRIPTIONS.keys()
    ):
        raise ValueError("offered Firm tools must be a unique subset of the Firm catalog")
    return names, MCP_TIMEOUT_SECONDS


def canonical_uuid(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a UUID")
    try:
        parsed = UUID(value)
    except ValueError:
        raise ValueError(f"{label} must be a UUID") from None
    if str(parsed) != value:
        raise ValueError(f"{label} must be a canonical UUID")
    return value


def text_setting(value: str, label: str) -> str:
    if not isinstance(value, str) or not value or "\0" in value or len(value) > 128:
        raise ValueError(f"{label} must be a non-empty string of at most 128 characters")
    return value


def activation_url(mcp_url: str) -> str:
    try:
        parsed = urlsplit(mcp_url)
    except ValueError:
        raise ValueError("mcp_url must be an HTTP URL ending in /mcp") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("mcp_url must be an HTTP URL ending in /mcp")
    path = parsed.path.rstrip("/")
    if not path.endswith("/mcp"):
        raise ValueError("mcp_url must end in /mcp")
    path = path[: -len("/mcp")] + "/activation/start"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def adapter_settings(
    provider: str, model: str, effort: str, auth_file: Path
) -> tuple[str, str, Path]:
    """Validate an adapter's configured model, effort and credential path."""
    try:
        model = resolve_model(provider, text_setting(model, "model"))
    except ValueError as exc:
        raise ProviderSetupError(
            category="config", code="invalid_model", message=str(exc)
        ) from None
    if effort not in PROVIDER_DEFINITIONS[provider].supported_efforts:
        raise ProviderSetupError(
            category="config",
            code="invalid_effort",
            message=(
                "effort must be one of "
                + ", ".join(sorted(PROVIDER_DEFINITIONS[provider].supported_efforts))
            ),
        )
    if not isinstance(auth_file, Path):
        raise TypeError("auth_file must be a Path")
    return model, effort, auth_file


def role_launch_inputs(
    request, invocation, mcp_url: str, provider_session_id: str | None, session_label: str
) -> tuple[tuple[str, ...], int, str, str | None, str, str, str]:
    """Validate a role launch and render its instructions and prompt.

    Returns the offered tools, MCP timeout, runtime and provider session IDs, start URL,
    standing instructions and prompt.
    """
    try:
        offered_tools, mcp_timeout = role_mcp_settings(request)
        runtime_session_id = canonical_uuid(invocation.session_id, "runtime session ID")
        if provider_session_id is not None:
            provider_session_id = canonical_uuid(provider_session_id, session_label)
        if not isinstance(invocation.token, str) or not invocation.token:
            raise ValueError("invocation token must be a non-empty string")
        start_url = activation_url(mcp_url)
        instructions = standing(invocation.context)
        prompt = render_invocation(invocation, provider_session_id)
    except ValueError as exc:
        raise ProviderSetupError(
            category="config", code="invalid_invocation", message=str(exc)
        ) from None
    return (
        offered_tools,
        mcp_timeout,
        runtime_session_id,
        provider_session_id,
        start_url,
        instructions,
        prompt,
    )


def with_launch_model(result: ProviderResult, model: str) -> ProviderResult:
    """Name the configured model on a failed result."""
    if result.error is None:
        return result
    # Only this instance knows which configured model launched the run; a
    # rejected-model failure is otherwise indistinguishable from any other.
    return replace(result, error=replace(result.error, model=model))


def summary_settings(request, provider: str, model: str, effort: str) -> tuple[str, str]:
    """Check a summary request against the adapter and return its model and effort."""
    if request.provider not in (None, provider):
        raise ProviderSetupError(
            category="config", code="provider_mismatch", message="summary provider mismatch"
        )
    model = resolve_model(provider, request.model) if request.model else model
    effort = request.effort or effort
    if effort not in PROVIDER_DEFINITIONS[provider].supported_efforts:
        raise ProviderSetupError(
            category="config", code="invalid_effort", message="invalid summary effort"
        )
    if not isinstance(request.start_url, str) or not request.start_url:
        raise ProviderSetupError(
            category="config",
            code="summary_gate_missing",
            message="summary gate URL is required",
        )
    if not isinstance(request.start_token, str) or not request.start_token:
        raise ProviderSetupError(
            category="config",
            code="summary_gate_missing",
            message="summary gate token is required",
        )
    return model, effort


def summary_output(
    parsed: ProviderResult, usage: ProviderUsage | None, exit_code: int
) -> SummaryOutput:
    """A summary's text, usage and error from its parsed result and usage."""
    return SummaryOutput(
        parsed.final_text,
        output_tokens=usage.output_tokens if usage else None,
        usage=(usage.__dict__ if usage else None),
        error=summary_error(parsed, exit_code),
    )


def provider_error(
    messages: dict[str, str],
    kind: ErrorKind,
    exit_code: int,
    code: str | None = None,
    *evidence: dict,
) -> ProviderError:
    """A provider error of ``kind`` with its message from ``messages``."""
    # Firm's own launch failures (a closed activation gate, a replaced session link, a
    # full disk) never name a shared provider fault, and a role can print one, so they
    # hold nothing.
    category = (
        "unknown" if kind in {"activation_gate", "launcher_setup"} else category_for_code(code)
    )
    return ProviderError(
        kind=kind,
        category=category,
        message=messages[kind],
        exit_code=exit_code,
        code=code,
        retry_after_seconds=retry_after_seconds(*evidence),
        reset_at=reset_at(*evidence),
    )
