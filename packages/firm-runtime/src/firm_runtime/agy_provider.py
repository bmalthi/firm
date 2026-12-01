"""Experimental AGY subscription adapter for native NDJSON execution."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from firm_sandbox import Layout, RunSpec
from firm_sandbox.strict_json import integer, json_object, json_objects, mapping, text

from .credential_store import CredentialStore
from .guest import agy_launch, credential_mirror, guest_support, support_files
from .prompt_assembly import render_invocation, standing, summary_instructions
from .provider_contract import (
    MAX_TOKEN_COUNT,
    ProviderError,
    ProviderResult,
    ProviderSetupError,
    ProviderUsage,
    RoleLaunchRequest,
    SubscriptionObservation,
    category_for_code,
    retry_after_seconds,
    safe_code,
    summary_error,
    token_count,
    token_sum,
    tool_name,
)
from .provider_definitions import PROVIDER_DEFINITIONS, resolve_model
from .provider_support import (
    activation_url,
    canonical_uuid,
    role_mcp_settings,
    text_setting,
)
from .summaries import SummaryOutput, summary_role_id

NATIVE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
# A native step index is bounded like any other native counter.
MAX_STEP_INDEX = MAX_TOKEN_COUNT
# The CLI's own refusal when a model's allowance is spent, as observed in the terminal
# result's error field (never the model's response). Anything else stays unclassified.
MODEL_QUOTA_REFUSAL = re.compile(
    r"Individual quota reached\. Please upgrade your subscription to increase your limits\. "
    r"Resets in (?:(\d{1,4})h)?(?:(\d{1,2})m)?(?:(\d{1,2})s)?\."
)


def _model_quota_reset(terminal):
    """Seconds until the reset the CLI stated, None for an unusable time, False otherwise."""
    error = text(terminal, "error")
    match = MODEL_QUOTA_REFUSAL.fullmatch(error) if error is not None else None
    if match is None:
        return False
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    wait = hours * 3600 + minutes * 60 + seconds
    # A missing or zero wait would readmit the role at once, into the same refusal.
    return retry_after_seconds({"retry_after_seconds": wait}) if wait > 0 else None


def native_model_id(model, effort):
    """Firm stores model and effort separately; only this boundary joins them."""
    if not isinstance(effort, str) or effort not in PROVIDER_DEFINITIONS["agy"].supported_efforts:
        raise ProviderSetupError(
            category="config",
            code="invalid_effort",
            message="AGY supports low, medium, high and the Firm xhigh mapping",
        )
    resolved = resolve_model("agy", model) if isinstance(model, str) else None
    if resolved not in {
        "gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon", "gemini-4-argon"
    }:
        raise ProviderSetupError(
            category="config",
            code="invalid_model",
            message="AGY requires a supported base Gemini model without effort",
        )
    return "gemini-4-carbon-high" if effort == "xhigh" else f"{resolved}-{effort}"


def _unfinished(logs) -> bool:
    """Whether the stream ends inside a line: polling can read one before it is written."""
    tail = logs.rpartition(b"\n" if isinstance(logs, bytes) else "\n")[2]
    return bool(tail.strip()) and json_object(tail) is None


def _stream(logs):
    """The native events, session, terminal payload, launch failure and validity of a stream.

    Each native event is returned as ``(kind, payload)``. Only lines checked here as
    native events reach the readers below; the role can print a Firm or error line
    that also carries an "event" key.
    """
    events = [event for _, event in json_objects(logs)]
    valid = True
    session = terminal = launch = expected = None
    native = []
    for event in events:
        event_type = text(event, "type")
        if event_type == "firm.agy_expected_session":
            candidate = text(event, "conversation_id")
            if candidate is None or not NATIVE_ID.fullmatch(candidate):
                valid = False
            elif expected is not None and expected != candidate:
                valid = False
            expected = candidate
            continue
        if event_type == "firm.launch_failed":
            if text(event, "kind") in ("activation_gate", "launcher_setup"):
                launch = event
            continue
        if event_type == "error":
            launch = event
            continue
        kind = text(event, "event")
        if kind not in ("init", "step_update", "result"):
            continue
        payload = mapping(event, kind)
        if payload is None:
            valid = False
            continue
        native.append((kind, payload))
        if terminal is not None:
            valid = False
        identifier = text(event if kind == "init" else payload, "conversation_id")
        startup_error = (
            kind == "result"
            and session is None
            and identifier == ""
            and text(payload, "status") == "ERROR"
        )
        if not startup_error:
            if identifier is None or not NATIVE_ID.fullmatch(identifier):
                valid = False
            elif kind == "init":
                if session is not None:
                    valid = False
                else:
                    session = identifier
            elif session != identifier:
                valid = False
        if kind == "result":
            terminal = payload
    # A line still being written cannot complete a turn.
    if terminal is not None and _unfinished(logs):
        valid = False
    if expected is not None and session is not None and expected != session:
        launch = {"kind": "launcher_setup", "code": "resume_id_mismatch"}
        session = None
    return native, session, terminal, launch, valid


def _error(kind, exit_code, code=None, *, retry_after=None):
    if code in {"print_timeout", "token_headroom", "event_too_large", "output_unavailable"}:
        category = "transient"
    elif kind in {"activation_gate", "launcher_setup"}:
        # Firm's own launch codes never name a provider fault; a role can print one.
        category = "unknown"
    else:
        category = category_for_code(code)
    return ProviderError(
        kind=kind,
        category=category,
        message="AGY did not complete a valid successful turn",
        exit_code=exit_code,
        code=code,
        retry_after_seconds=retry_after,
    )


def parse_result(logs, exit_code, *, tool_free=False):
    if type(exit_code) is not int:
        raise TypeError("exit_code must be an integer")
    events, session, terminal, launch, valid = _stream(logs)
    if launch:
        if text(launch, "type") == "error":
            code = safe_code(text(mapping(launch, "error"), "code"))
            return ProviderResult(session, False, None, _error("turn_failed", exit_code, code))
        return ProviderResult(
            session,
            False,
            None,
            _error(text(launch, "kind"), exit_code, safe_code(text(launch, "code"))),
        )
    if not valid:
        return ProviderResult(session, False, None, _error("invalid_output", exit_code))
    # Positive execution evidence invalidates a tool-free contract. Absence of
    # reported steps is not proof of isolation or complete native reporting.
    if tool_free and any(
        kind == "step_update" and text(payload, "step_type") == "tool"
        for kind, payload in events
    ):
        return ProviderResult(
            session, False, None, _error("invalid_output", exit_code, "tool_free_violation")
        )
    # Native MCP ERROR cannot distinguish ordinary isError from transport failure.
    # Like Codex/Claude, individual tool failures do not fail a successful turn.
    if text(terminal, "finished_reason") == "print_timeout":
        return ProviderResult(
            session, False, None, _error("turn_failed", exit_code, "print_timeout"),
            interrupted=True
        )
    status = text(terminal, "status")
    if terminal is not None and status != "SUCCESS":
        reset = _model_quota_reset(terminal) if status == "ERROR" else False
        if reset is not False:
            # Without a usable reset time the pause waits for the owner.
            return ProviderResult(
                session, False, None,
                _error("result_error", exit_code, "model_quota_reached", retry_after=reset),
            )
        # Even resumed expiry-poisoned turns consume the ordinary failure budget;
        # only print_timeout is a clean yield. Never infer auth from native prose.
        return ProviderResult(session, False, None, _error("result_error", exit_code))
    if exit_code != 0:
        return ProviderResult(session, False, None, _error("process_exit", exit_code))
    response = text(terminal, "response")
    if session is None or response is None:
        return ProviderResult(session, False, None, _error("invalid_output", exit_code))
    return ProviderResult(session, True, response, None, parse_usage(logs))


def _agy_usage(usage: dict | None) -> tuple[int | None, int | None, int | None, int | None]:
    uncached = token_count(usage, "input_tokens")
    cached = token_count(usage, "cache_read_tokens")
    return (
        token_sum(uncached, cached),
        cached,
        token_count(usage, "output_tokens"),
        token_count(usage, "thinking_tokens"),
    )


def parse_usage(logs):
    events, _, terminal, _, valid = _stream(logs)
    if not valid:
        return None
    model = next((text(payload, "model") for kind, payload in events if kind == "init"), None)
    if model is None or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", model):
        model = None
    steps: dict[int, tuple[int | None, int | None, int | None, int | None]] = {}
    for kind, payload in events:
        index = integer(payload, "step_index", MAX_STEP_INDEX)
        usage = mapping(payload, "usage")
        if (
            kind == "step_update"
            and text(payload, "step_type") == "agent_response"
            and index is not None
            and usage is not None
        ):
            steps[index] = _agy_usage(usage)
    usage = mapping(terminal, "usage")
    if usage is None and not steps and model is None:
        return None
    current = high_water = None
    ordered = [steps[index] for index in sorted(steps)]
    for inputs, _, output, _ in ordered:
        if inputs is not None and output is not None:
            current = token_sum(inputs, output)
            if current is not None:
                high_water = current if high_water is None else max(high_water, current)
    session_inputs, session_cached, session_output, session_reasoning = _agy_usage(usage)
    # Native totals include earlier activations. Thinking is a subset of output,
    # not an extra output charge. No new persisted baseline is needed.
    return ProviderUsage(
        current_context_tokens=current,
        high_water_context_tokens=high_water,
        input_tokens=token_sum(*[step[0] for step in ordered]),
        cached_input_tokens=token_sum(*[step[1] for step in ordered]),
        output_tokens=token_sum(*[step[2] for step in ordered]),
        reasoning_output_tokens=token_sum(*[step[3] for step in ordered]),
        session_input_tokens=session_inputs,
        session_output_tokens=session_output,
        session_cached_input_tokens=session_cached,
        session_reasoning_output_tokens=session_reasoning,
        resolved_model=model,
        source="agy-stream",
    )


def parse_tool_calls(logs):
    events, _, _, _, valid = _stream(logs)
    if not valid:
        return {}
    steps = {}
    for kind, payload in events:
        index = integer(payload, "step_index", MAX_STEP_INDEX)
        if kind != "step_update" or text(payload, "step_type") != "tool" or index is None:
            continue
        name = tool_name(text(payload, "tool_name"))
        if name.startswith("mcp_firm_"):
            name = "mcp__firm__" + tool_name(name.removeprefix("mcp_firm_"))
        elif name == "call_mcp_tool":
            name = "other"  # Only eager Firm tools have verified identity.
        steps[index] = name if index not in steps or steps[index] == name else "other"
    return dict(Counter(steps.values()))


def parse_summary(logs, exit_code):
    result, usage = parse_result(logs, exit_code, tool_free=True), parse_usage(logs)
    counters = dict(usage.__dict__) if usage else {}
    # Summary/chooser sessions are fresh one-shot sessions.
    for name in ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens"):
        counters[name] = counters.get("session_" + name)
    return SummaryOutput(
        result.final_text,
        output_tokens=counters.get("output_tokens"),
        usage=counters or None,
        error=summary_error(result, exit_code),
    )


def parse_subscription(logs: bytes | str) -> SubscriptionObservation | None:
    return None


class AgyProvider:
    name = "agy"

    def __init__(self, *, model, effort, auth_file, executable=None):
        native_model_id(model, effort)
        self.model, self.effort = resolve_model("agy", model), effort
        if not isinstance(auth_file, Path):
            raise TypeError("auth_file must be a Path")
        self.auth_file = auth_file
        if executable is not None:
            try:
                executable = text_setting(executable, "executable")
            except ValueError as exc:
                raise ProviderSetupError(
                    category="config", code="invalid_executable", message=str(exc)
                ) from None
            if not executable.startswith("/"):
                raise ProviderSetupError(
                    category="config",
                    code="invalid_executable",
                    message="executable must be an absolute sandbox path",
                )
        self.executable = executable

    def validate_credentials(self):
        CredentialStore(self.name, self.auth_file).snapshot(margin=None)

    def _spec(
        self,
        *,
        role_id,
        run_id,
        session_id,
        mode,
        layout,
        model,
        effort,
        instructions,
        prompt,
        start_url,
        token,
        mcp_url=None,
        native_id=None,
        mcp_tools=(),
        mcp_timeout=600,
    ):
        if not isinstance(token, str) or not token:
            raise ProviderSetupError(
                category="config",
                code="invalid_invocation",
                message="AGY admission token is required",
            )
        if not isinstance(start_url, str) or not start_url:
            raise ProviderSetupError(
                category="config",
                code="invalid_invocation",
                message="AGY admission URL is required",
            )
        try:
            canonical_uuid(session_id, "runtime session ID")
        except ValueError as exc:
            raise ProviderSetupError(
                category="config", code="invalid_invocation", message=str(exc)
            ) from None
        if native_id is not None and (
            not isinstance(native_id, str) or not NATIVE_ID.fullmatch(native_id)
        ):
            raise ProviderSetupError(
                category="config", code="invalid_session", message="invalid AGY conversation ID"
            )
        command = [
            self.executable or f"{layout.tools}/agy",
            "--print=",
            "--input-format=stream-json",
            "--output-format=stream-json",
            "--disable-slash-commands",
            "--agent",
            f"firm-{mode}",
            "--model",
            native_model_id(model, effort),
        ]
        role = mode == "role"
        token_name = "activation-token" if role else "summary-token"
        return RunSpec(
            role_id=role_id,
            stateless=mode == "tool_free",
            run_id=run_id,
            argv=(layout.python, layout.credential("agy-launcher")),
            env={
                "FIRM_AGY_ARGV": json.dumps(command),
                "FIRM_AGY_MODE": mode,
                "FIRM_AGY_NATIVE_ID": native_id or "",
                "FIRM_AGY_MCP_URL": mcp_url or "",
                "FIRM_AGY_MCP_TOOLS": json.dumps(list(mcp_tools)),
                "FIRM_AGY_MCP_TIMEOUT": str(mcp_timeout),
                "FIRM_RUNTIME_SESSION_ID": session_id,
                "FIRM_STATE_DIR": layout.state,
                "FIRM_PRIVATE_HOME": layout.private,
                ("FIRM_ACTIVATION_START_URL" if role else "FIRM_SUMMARY_START_URL"): start_url,
                "FIRM_CREDENTIALS_URL": start_url.replace(
                    "/activation/start" if role else "/summary/start", "/credentials"
                ),
                **({} if role else {"FIRM_SUMMARY_RUN": "1"}),
            },
            secrets={
                token_name: token.encode(),
                "agy-auth": self._access_snapshot(),
                "agy-launcher": Path(agy_launch.__file__).read_bytes(),
                "credential-mirror": Path(credential_mirror.__file__).read_bytes(),
                **support_files(),
                "role-instructions" if role else "summary-instructions": instructions.encode(),
            },
            secret_env={"FIRM_ACTIVATION_TOKEN" if role else "FIRM_SUMMARY_TOKEN": token_name},
            stdin=(json.dumps({"event": "user", "message": {"content": prompt}}) + "\n").encode(),
        )

    def _access_snapshot(self):
        # Like other providers, stage locally; the first mirror fetch obtains headroom.
        snapshot = CredentialStore(self.name, self.auth_file).snapshot(
            margin=guest_support.AGY_STARTUP_MARGIN + 1
        )
        return json.dumps(snapshot["data"]).encode()

    def build_spec(self, request: RoleLaunchRequest, *, layout: Layout) -> RunSpec:
        invocation = request.invocation
        role_id, run_id = request.role_id, request.run_id
        mcp_url, provider_session_id = request.mcp_url, request.provider_session_id
        try:
            mcp_tools, mcp_timeout = role_mcp_settings(request)
            instructions = standing(invocation.context)
            prompt = render_invocation(invocation, provider_session_id)
            start_url = activation_url(mcp_url)
        except ValueError as exc:
            raise ProviderSetupError(
                category="config", code="invalid_invocation", message=str(exc)
            ) from None
        # Empty enabledTools has not been verified to hide every discovered tool.
        if not mcp_tools:
            raise ProviderSetupError(
                category="config", code="unsupported_mcp_catalog",
                message="empty Firm tool catalogs are unsupported for AGY",
            )
        return self._spec(
            role_id=role_id,
            run_id=run_id,
            session_id=invocation.session_id,
            mode="role",
            layout=layout,
            model=self.model,
            effort=self.effort,
            instructions=instructions,
            prompt=prompt,
            start_url=start_url,
            token=invocation.token,
            mcp_url=mcp_url,
            native_id=provider_session_id,
            mcp_tools=mcp_tools,
            mcp_timeout=mcp_timeout,
        )

    def _one_shot(self, request, layout, mode):
        if request.provider not in (None, self.name):
            raise ProviderSetupError(
                category="config", code="provider_mismatch", message="AGY summary provider mismatch"
            )
        return self._spec(
            role_id=summary_role_id(request.run_id, request.stateless_slot),
            run_id=request.run_id,
            session_id=str(uuid5(NAMESPACE_URL, request.run_id)),
            mode=mode,
            layout=layout,
            model=request.model or self.model,
            effort=request.effort or self.effort,
            instructions=request.instructions or summary_instructions(),
            prompt=request.prompt,
            start_url=request.start_url,
            token=request.start_token,
        )

    def build_summary_spec(self, request, layout):
        return self._one_shot(request, layout, "tool_free")

    def parse_result(self, logs, exit_code):
        result = parse_result(logs, exit_code)
        return (
            replace(
                result, error=replace(result.error, model=native_model_id(self.model, self.effort))
            )
            if result.error
            else result
        )

    parse_usage = staticmethod(parse_usage)
    parse_tool_calls = staticmethod(parse_tool_calls)
    parse_summary = staticmethod(parse_summary)
    parse_subscription = staticmethod(parse_subscription)
