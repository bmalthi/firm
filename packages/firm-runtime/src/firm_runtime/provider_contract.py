"""Small shared contracts for sandbox provider adapters."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Literal, NotRequired, Protocol, TypedDict

from firm_sandbox.strict_json import integer, number, text

from .guest.guest_support import MAX_TOKEN_COUNT

if TYPE_CHECKING:
    from firm_sandbox import Layout, RunSpec

    from .summaries import SummaryLaunch, SummaryOutput


class SubscriptionWindow(TypedDict):
    """Provider-reported allowance; identity and optional keys remain native."""

    window: str
    used_percent: float | int
    resets_at: float | int
    limit_id: NotRequired[str | None]
    label: NotRequired[str]


class SubscriptionWarning(TypedDict):
    window: str
    resets_at: float | int
    status: str


@dataclass(frozen=True)
class SubscriptionObservation:
    """An empty relevant observation supersedes earlier allowance telemetry."""

    event_id: str
    windows: tuple[SubscriptionWindow, ...]
    status: str | None = None
    warning: SubscriptionWarning | None = None


PollOutcome = Literal["reading", "stream_only", "unsupported_auth", "unavailable"]
PollReason = Literal[
    "rate_limited", "authentication_unavailable", "provider_unavailable", "reading_unavailable"
]


@dataclass(frozen=True)
class SubscriptionPollResult:
    """Bounded display-only result, independent of execution and admission."""

    outcome: PollOutcome
    windows: tuple[SubscriptionWindow, ...] = ()
    reason: PollReason | None = None

    def __post_init__(self):
        if self.outcome not in ("reading", "stream_only", "unsupported_auth", "unavailable"):
            raise ValueError("Unknown subscription poll outcome")
        if (self.outcome == "reading") != bool(self.windows):
            raise ValueError("Only a reading contains subscription windows")
        reasons = {
            "rate_limited",
            "authentication_unavailable",
            "provider_unavailable",
            "reading_unavailable",
        }
        if self.outcome == "unavailable":
            if self.reason not in reasons:
                raise ValueError("Unavailable subscription poll requires a bounded reason")
        elif self.reason is not None:
            raise ValueError("Only unavailable subscription polls contain a reason")


FailureCategory = Literal[
    "refusal",
    "auth",
    "config",
    "quota",
    "transient",
    "unknown",
]
ErrorKind = Literal[
    "activation_gate",
    "launcher_setup",
    "turn_failed",
    "result_error",
    "process_exit",
    "invalid_output",
]
SetupCategory = Literal["auth", "config", "transient"]

MAX_RETRY_AFTER_SECONDS = 7 * 24 * 60 * 60
SAFE_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
# A provider's own model identifier: visible ASCII only, bounded like a short setting.
MODEL_NAME = re.compile(r"[!-~]{1,128}\Z")


@dataclass(frozen=True)
class Invocation:
    activation_id: str
    employee_id: str
    token: str = field(repr=False)
    session_id: str
    context: dict


@dataclass(frozen=True)
class RoleLaunchRequest:
    """Role launch context, translated according to each native provider's needs.

    Adapters enforce the offered catalog through supported native controls or
    reject unsupported exposure.
    Invocation.context remains mutable, as it is throughout admission and launch.
    """

    invocation: Invocation
    role_id: str
    run_id: str
    mcp_url: str
    provider_session_id: str | None
    offered_tools: tuple[str, ...]


class ExecutionProvider(Protocol):
    """Model-bound execution surface; credentials fail through ProviderSetupError."""

    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    def validate_credentials(self) -> None: ...

    def build_spec(self, request: RoleLaunchRequest, *, layout: Layout) -> RunSpec: ...

    def build_summary_spec(self, request: SummaryLaunch, layout: Layout) -> RunSpec: ...

    def parse_result(self, logs: bytes | str, exit_code: int) -> ProviderResult: ...

    def parse_usage(self, logs: bytes | str) -> ProviderUsage | None: ...

    def parse_tool_calls(self, logs: bytes | str) -> dict[str, int]: ...

    def parse_summary(self, logs: bytes | str, exit_code: int) -> SummaryOutput: ...

    def parse_subscription(self, logs: bytes | str) -> SubscriptionObservation | None: ...


_CATEGORIES: dict[str, FailureCategory] = {
    "rate_limit_exceeded": "quota",
    "rate_limit_error": "quota",
    "rate_limit": "quota",
    "usage_limit_reached": "quota",
    "insufficient_quota": "quota",
    "quota_exceeded": "quota",
    "credit_balance_too_low": "quota",
    "out_of_credits": "quota",
    # One model's own allowance is spent while the account's other models still run,
    # so this pauses the profile that names the model, never the account.
    "model_quota_reached": "quota",
    "overloaded_error": "transient",
    "capacity_exceeded": "transient",
    "server_overloaded": "transient",
    "server_error": "transient",
    "service_unavailable": "transient",
    "transport_error": "transient",
    "connection_error": "transient",
    "connection_timeout": "transient",
    "timeout": "transient",
    "request_timeout": "transient",
    "authentication_error": "auth",
    "authentication_failed": "auth",
    "oauth_org_not_allowed": "auth",
    "account_on_hold": "auth",
    "invalid_api_key": "auth",
    "unauthenticated": "auth",
    "unauthorized": "auth",
    "permission_error": "auth",
    "permission_denied": "auth",
    "forbidden": "auth",
    "access_denied": "auth",
    "refusal": "refusal",
    "policy_refusal": "refusal",
    "content_filter": "refusal",
    "model_not_found": "config",
    "invalid_model": "config",
    # Anthropic's own wire error for a typo'd, renamed, retired, or org-inaccessible
    # model: HTTP 404, error.type "not_found_error" (message starts "model: <id>").
    "not_found_error": "config",
    "configuration_error": "config",
    "sandbox_error": "config",
}


@dataclass(frozen=True)
class ProviderError:
    """Bounded evidence safe to retain in host diagnostics."""

    kind: ErrorKind
    category: FailureCategory
    message: str
    exit_code: int
    code: str | None = None
    retry_after_seconds: float | int | None = None
    reset_at: float | None = None
    # The model the run was launched with. Set by the provider adapter instance
    # (which knows its own configured model), never guessed from provider text.
    model: str | None = None


@dataclass(frozen=True)
class ProviderResult:
    provider_session_id: str | None
    success: bool
    final_text: str | None
    error: ProviderError | None
    usage: ProviderUsage | None = None
    interrupted: bool = False


@dataclass(frozen=True)
class ProviderUsage:
    """Provider-reported facts; nullable fields remain unknown rather than estimated."""

    current_context_tokens: int | None = None
    high_water_context_tokens: int | None = None
    provider_context_window: int | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_output_tokens: int | None = None
    session_input_tokens: int | None = None
    session_cached_input_tokens: int | None = None
    session_output_tokens: int | None = None
    session_reasoning_output_tokens: int | None = None
    native_compactions: int | None = None
    source: str = "unknown"
    resolved_model: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "current_context_tokens",
            "high_water_context_tokens",
            "provider_context_window",
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "reasoning_output_tokens",
            "session_input_tokens",
            "session_cached_input_tokens",
            "session_output_tokens",
            "session_reasoning_output_tokens",
            "native_compactions",
        ):
            value = getattr(self, name)
            if value is not None and (
                type(value) is not int or not 0 <= value <= MAX_TOKEN_COUNT
            ):
                raise ValueError(f"{name} must be a bounded non-negative integer or unknown")
            if name == "provider_context_window" and value == 0:
                raise ValueError("provider_context_window must be positive or unknown")
        if not isinstance(self.source, str) or not SAFE_CODE.fullmatch(self.source):
            raise ValueError("usage source must be a bounded safe token")
        if self.resolved_model is not None and model_name(self.resolved_model) is None:
            raise ValueError("resolved_model must be a bounded model name or unknown")


class ProviderSetupError(ValueError):
    """A safe, scoped configuration failure detected before sandbox launch."""

    category: SetupCategory
    code: str

    def __init__(self, *, category: SetupCategory, code: str, message: str) -> None:
        if category not in {"auth", "config", "transient"}:
            raise ValueError("provider setup category must be auth, config or transient")
        if not isinstance(code, str) or not SAFE_CODE.fullmatch(code):
            raise ValueError("provider setup code must be a bounded safe token")
        super().__init__(message)
        self.category = category
        self.code = code


def summary_error(result: ProviderResult, exit_code: int) -> str | None:
    """The short reason an isolated summary or chooser turn failed, or None.

    A completed turn with no text is left to the summary service's own
    ``empty_summary`` check; ``provider_error`` remains only when the provider
    reported failure without a structured error kind. A process that exited
    non-zero without a valid turn (for example a CLI refusing to start before
    it prints any event) is ``process_exit`` rather than ``invalid_output``.
    """
    if result.success:
        return None
    if result.error is None:
        return "provider_error"
    if result.error.kind == "invalid_output" and exit_code != 0:
        return "process_exit"
    return result.error.kind


def safe_code(value: object) -> str | None:
    if isinstance(value, str) and SAFE_CODE.fullmatch(value):
        return value
    return None


def tool_name(value: object) -> str:
    """A tool's own name, bounded like an error code. Anything else is counted as ``other``."""
    return safe_code(value) or "other"


def model_name(value: object) -> str | None:
    """A provider-reported model identifier, or None when it is not a bounded one."""
    if isinstance(value, str) and MODEL_NAME.fullmatch(value):
        return value
    return None


def token_count(value: dict | None, key: str) -> int | None:
    """Accept only explicit, non-negative, bounded integral provider counters."""
    return integer(value, key, MAX_TOKEN_COUNT)


def token_sum(*values: int | None) -> int | None:
    """Sum known counters; unknown when none is known or the total leaves the bound."""
    present = [value for value in values if value is not None]
    if not present:
        return None
    total = sum(present)
    return total if total <= MAX_TOKEN_COUNT else None


def category_for_code(code: str | None) -> FailureCategory:
    return _CATEGORIES.get((code or "").lower(), "unknown")


# Authentication failures that signing in again to the same account cannot repair.
_PROVIDER_SIDE_REPAIRS = {
    "oauth_org_not_allowed": "organization",
    "account_on_hold": "account",
}


# Firm's own credential setup codes that can open an account hold. A setup code
# missing from this list still holds the account; its cause reads "not reported".
_CREDENTIAL_HOLD_CODES = frozenset({
    "credential_invalid",
    "credential_invalid_expiry",
    "credential_lock_invalid",
    "credential_missing_token",
    "credential_native_cli_missing",
    "credential_native_renewal_required",
    "credential_ownership",
    "credential_permissions",
    "credential_profile_invalid",
    "credential_profile_settings_changed",
    "credential_profile_unreadable",
    "credential_provider_invalid",
    "credential_refresh_missing",
    "credential_refresh_rejected",
    "credential_sandbox_missing",
    "credential_too_large",
    "credential_unreadable",
})


def incident_code(code: object) -> str | None:
    """The cause kept on a shared incident and shown to the owner.

    Only a recognized provider code or one of Firm's own credential setup codes
    qualifies. Any other token, whatever its shape, is dropped rather than repeated:
    provider and guest output must not reach owner notices through this field.
    """
    if not isinstance(code, str):
        return None
    code = code.lower()
    if category_for_code(code) != "unknown" or code in _CREDENTIAL_HOLD_CODES:
        return code
    return None


def auth_repair(code: str | None) -> Literal["sign_in", "organization", "account"]:
    """What repairs an authentication hold. Sign-in is the answer unless the code rules it out."""
    return _PROVIDER_SIDE_REPAIRS.get(code or "", "sign_in")


def retry_after_seconds(*evidence: dict) -> float | int | None:
    """Read only explicit structured relative retry fields."""
    for item in evidence:
        for key in ("retry_after", "retry-after", "retry_after_seconds"):
            parsed = _bounded_delay(_numeric(item, key))
            if parsed is not None:
                return parsed
        milliseconds = _numeric(item, "retry_after_ms")
        if milliseconds is not None:
            parsed = _bounded_delay(milliseconds / 1000)
            if parsed is not None:
                return parsed
    return None


def reset_at(*evidence: dict) -> float | None:
    """Read only explicit structured absolute reset timestamps.

    Role-run logs and guest LLM CLI logs both reach account holds through this
    value, so a reset is bounded like a relative delay: none ends later than
    ``MAX_RETRY_AFTER_SECONDS`` from now, whatever the stream claims.
    """
    for item in evidence:
        for key in ("reset_at", "resets_at", "resetAt", "resetsAt"):
            timestamp = _numeric(item, key)
            if timestamp is None and (stamp := text(item, key)) and len(stamp) <= 64:
                try:
                    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    timestamp = parsed.timestamp() if parsed.tzinfo is not None else None
                except (ValueError, OSError, OverflowError):
                    continue
            if timestamp is not None and timestamp > 0:
                return min(timestamp, time.time() + MAX_RETRY_AFTER_SECONDS)
    return None


def _numeric(value: dict, key: str) -> float | None:
    """A JSON number, or a short numeric string, as a finite float."""
    result = number(value, key)
    literal = text(value, key)
    if result is None and literal is not None and 0 < len(literal.strip()) <= 30:
        try:
            result = float(literal)
        except ValueError:
            return None
    return result if result is not None and math.isfinite(result) else None


def _bounded_delay(seconds: float | None) -> float | int | None:
    if seconds is None or not 0 <= seconds <= MAX_RETRY_AFTER_SECONDS:
        return None
    return int(seconds) if seconds.is_integer() else seconds
