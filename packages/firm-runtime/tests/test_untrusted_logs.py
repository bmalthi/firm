"""Mutation fuzz of every reader of untrusted JSON: role-written logs, child output, the
bodies roles post, a model's chooser answer, remote services' replies, the host's
replies to a guest, a guest controller's and a Mac station's replies to the host, what
the guest controllers read as root (a role's Docker settings and daemon, the file
server's sessions, a station's workers, login probe and helper), and the owner
console's bodies and port.

Valid events of each provider are mutated at every leaf, in keys and in order, then
encoded with raw hostile literals (NaN, Infinity, 1e999, huge integers, deep nesting,
lone surrogates) and broken at the byte level (truncated lines, invalid UTF-8, line
separators). Every host adapter's public parsers and every guest projection must
neither raise nor return anything outside their contracts; every other entry point
answers within its own contract or raises only its own named error.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import io
import json
import math
import os
import random
import re
import subprocess
import tempfile
import threading
import time
import urllib.request
from types import SimpleNamespace
from typing import get_args

import pytest

from firm_runtime import agy_provider, claude_provider, codex_provider
from firm_runtime.guest import agy_launch, guest_support, llm_cli
from firm_runtime.provider_contract import (
    ErrorKind,
    FailureCategory,
    ProviderResult,
    ProviderUsage,
    SubscriptionObservation,
    SubscriptionPollResult,
)
from firm_runtime.summaries import SummaryOutput
from firm_sandbox.strict_json import (
    MAX_JSON_DEPTH,
    MAX_JSON_INTEGER_DIGITS,
    json_objects,
    json_text,
    json_value,
)


def _nested(depth: int) -> str:
    return "[" * depth + "]" * depth


# Deeper than the interpreter's own decoder goes: plain json.loads raises RecursionError,
# not ValueError, on it (CPython 3.13 stops near 10,000), yet small enough to fit every
# reader's size limit.
PAST_THE_INTERPRETER = 20_000

S ="11111111-1111-4111-8111-111111111111"
T = "22222222-2222-4222-8222-222222222222"

SEEDS = {
    "claude": [
        {"type": "system", "subtype": "init", "session_id": S, "model_context_window": 200000},
        {"type": "assistant", "session_id": S, "message": {
            "id": "m1", "model": "claude-x", "stop_reason": None,
            "usage": {"input_tokens": 1, "cache_creation_input_tokens": 1,
                      "cache_read_input_tokens": 1, "output_tokens": 1,
                      "output_tokens_details": {"thinking_tokens": 1}},
            "content": [{"type": "tool_use", "id": "t1", "name": "Bash"}]}},
        {"type": "system", "subtype": "compact_boundary",
         "compact_metadata": {"pre_tokens": 5, "post_tokens": 2}},
        {"type": "rate_limit_event", "uuid": "u1", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "five_hour", "resetsAt": 1900000000,
            "overageStatus": "allowed_warning", "overageResetsAt": 1900000000,
            "unifiedWindows": {"five_hour": {"utilization": 0.5, "resetsAt": 1900000000}}}},
        {"type": "error", "error": {"code": "rate_limit_error", "type": "x"},
         "retry_after": 5, "reset_at": "2027-01-01T00:00:00Z"},
        {"type": "result", "subtype": "success", "is_error": False, "session_id": S,
         "result": "Done", "model": "claude-x", "structured_output": {"a": [1]},
         "usage": {"input_tokens": 1, "output_tokens": 1,
                   "iterations": [{"input_tokens": 1, "output_tokens": 1}]},
         "modelUsage": {"claude-x": {"contextWindow": 200000}}},
        {"type": "result", "subtype": "error", "is_error": True, "session_id": S,
         "result": "You've hit your session limit · resets 2027-01-01T00:00:00Z",
         "error": {"code": "usage_limit_reached"}},
        {"type": "firm.launch_failed", "kind": "launcher_setup", "code": "x"},
    ],
    "codex": [
        {"type": "thread.started", "thread_id": S},
        {"type": "turn_context", "payload": {"model": "gpt-x"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Done"}},
        {"type": "item.completed", "item": {"type": "mcp_tool_call", "id": "i1",
                                            "server": "firm", "tool": "send_mail"}},
        {"type": "item.completed", "item": {"type": "command_execution", "id": "i2"}},
        {"type": "firm.telemetry", "provider": "codex", "model": "gpt-x",
         "native_compaction": True, "tool_call": "image_generation", "call_id": "c1",
         "usage": {"last_token_usage": {"total_tokens": 5},
                   "total_token_usage": {"input_tokens": 3, "output_tokens": 2},
                   "model_context_window": 1000},
         "rate_limits": {"limit_id": "codex", "primary": {"used_percent": 5.0,
                                                          "resets_at": 1900000000}}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "last_token_usage": {"total_tokens": 5},
            "total_token_usage": {"input_tokens": 3}, "model_context_window": 1000},
            "rate_limits": {"limit_id": "x", "secondary": {"used_percent": 1,
                                                           "resets_at": 1900000000}}}},
        {"type": "event_msg", "payload": {"type": "context_compacted"}},
        {"type": "event_msg", "payload": {"type": "image_generation_end", "call_id": "c3"}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "image_gen",
                                              "call_id": "c2"}},
        {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}},
        {"type": "turn.failed", "error": {"code": "rate_limit_exceeded", "message": "x"},
         "retry_after_ms": 5000, "resets_at": 1900000000},
        {"type": "error", "error": "server_error", "code": "x"},
        {"type": "firm.launch_failed", "kind": "activation_gate", "code": "http_403"},
    ],
    "agy": [
        {"type": "firm.agy_expected_session", "conversation_id": "native-id"},
        {"event": "init", "conversation_id": "native-id", "init": {"model": "gemini-x"}},
        {"event": "step_update", "step_update": {
            "conversation_id": "native-id", "step_index": 0, "step_type": "agent_response",
            "usage": {"input_tokens": 1, "cache_read_tokens": 1, "output_tokens": 1,
                      "thinking_tokens": 1}}},
        {"event": "step_update", "step_update": {
            "conversation_id": "native-id", "step_index": 1, "step_type": "tool",
            "tool_name": "mcp_firm_send_mail"}},
        {"event": "result", "result": {
            "conversation_id": "native-id", "status": "SUCCESS", "response": "Done",
            "finished_reason": "stop", "usage": {"input_tokens": 1, "output_tokens": 1}}},
        {"event": "result", "result": {
            "conversation_id": "native-id", "status": "ERROR",
            "error": "Individual quota reached. Please upgrade your subscription to "
                     "increase your limits. Resets in 1h2m3s."}},
        {"type": "firm.launch_failed", "kind": "launcher_setup", "code": "x"},
        {"type": "error", "error": {"code": "authentication_failed"}},
    ],
}

# Literals json.dumps cannot write; a marker string in an event becomes one of them.
RAW = {
    "@raw-nan@": "NaN",
    "@raw-inf@": "Infinity",
    "@raw-ninf@": "-Infinity",
    "@raw-big-float@": "1e999",
    "@raw-small-float@": "-1e999",
    "@raw-long-int@": "9" * (MAX_JSON_INTEGER_DIGITS + 5),
    "@raw-deep@": _nested(MAX_JSON_DEPTH + 5),
    "@raw-surrogate@": '"\\ud800"',
}
WORDS = sorted({
    word
    for events in SEEDS.values()
    for word in re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", json.dumps(events))
})
KEYS = sorted({
    key for events in SEEDS.values() for key in re.findall(r'"([A-Za-z_.]+)":', json.dumps(events))
})
POOL = [
    None, True, False, 0, 1, -1, 2**70, 10**30, 1.5, 1e308, -0.0, "", "x", S, T, "native-id",
    [], {}, [[]], [{}], {"a": 1}, ["x"], [1], {"code": []}, {"type": {}}, "\u0000", "9" * 40,
    "\u2028", "2027-01-01T00:00:00Z", "0001-01-01T00:00:00+00:00", "9999-12-31T23:59:59Z",
    *RAW,
]


def _paths(value, prefix=()):
    yield prefix
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _paths(item, (*prefix, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _paths(item, (*prefix, index))


def _at(root, path):
    for step in path:
        root = root[step]
    return root


def _mutate(rng, events):
    events = copy.deepcopy(events)
    for _ in range(rng.randint(1, 4)):
        if not events:
            break
        choice = rng.random()
        event = events[rng.randrange(len(events))]
        if choice < 0.5:
            # Replace any leaf or subtree: another type, a hostile literal, another event.
            candidates = [path for path in _paths(event) if path]
            if candidates:
                path = rng.choice(candidates)
                holder = _at(event, path[:-1])
                pick = rng.random()
                if pick < 0.6:
                    holder[path[-1]] = copy.deepcopy(rng.choice(POOL))
                elif pick < 0.85:
                    holder[path[-1]] = rng.choice(WORDS)
                else:
                    other = rng.choice(events)
                    holder[path[-1]] = copy.deepcopy(_at(other, rng.choice(list(_paths(other)))))
        elif choice < 0.75:
            # Add a known key anywhere an object is.
            targets = [
                path for path in _paths(event) if isinstance(_at(event, path), dict)
            ]
            if targets:  # A document may be a list holding no object.
                target = _at(event, rng.choice(targets))
                target[rng.choice(KEYS)] = copy.deepcopy(rng.choice(POOL + WORDS + events))
        elif choice < 0.8:
            # One line shaped like two kinds of event at once.
            other = copy.deepcopy(rng.choice(events))
            if isinstance(event, dict) and isinstance(other, dict):
                event.update(other)
                if rng.random() < 0.5 and event:
                    del event[rng.choice(list(event))]
        elif choice < 0.87:
            events.insert(rng.randrange(len(events) + 1), copy.deepcopy(rng.choice(events)))
        elif choice < 0.95:
            events.remove(event)
        else:
            rng.shuffle(events)
    return events


def _encode(rng, events) -> bytes:
    lines = []
    for event in events:
        line = json.dumps(event)
        for marker, literal in RAW.items():
            line = line.replace(json.dumps(marker), literal)
        lines.append(line.encode())
    for _ in range(rng.randint(0, 2)):
        if not lines:
            break
        index = rng.randrange(len(lines))
        line = lines[index]
        pick = rng.random()
        cut = rng.randrange(len(line) + 1)
        if pick < 0.35:
            lines[index] = line[:cut]  # A truncated line.
        elif pick < 0.6:
            lines[index] = line[:cut] + rng.choice([b"\xff", b"\xc3", b"\xed\xa0\x80"]) + line[cut:]
        elif pick < 0.75:
            lines[index] = line[:cut] + "\u2028\u0085".encode() + line[cut:]
        elif pick < 0.9:
            lines.insert(index, b'{"n":' + _nested(PAST_THE_INTERPRETER).encode() + b"}")
        else:
            lines.insert(index, line[:cut])  # A partial copy.
    data = b"\n".join(lines)
    return data if rng.random() < 0.2 else data + b"\n"


MODULES = {"claude": claude_provider, "codex": codex_provider, "agy": agy_provider}
ADAPTERS = {
    "claude": claude_provider.ClaudeProvider,
    "codex": codex_provider.CodexProvider,
    "agy": agy_provider.AgyProvider,
}


def _well_formed(value) -> bool:
    if not isinstance(value, str):
        return False
    value.encode("utf-8")
    return True


def _finite(value) -> bool:
    return value is None or (type(value) in (int, float) and math.isfinite(value))


def _read_on_host(name: str, logs: bytes | str) -> None:
    """Every parser the host runs over a role's or a guest call's log, checked for sanity."""
    module, adapter = MODULES[name], ADAPTERS[name]
    for exit_code in (0, 1):
        result = module.parse_result(logs, exit_code)
        assert type(result) is ProviderResult
        assert result.provider_session_id is None or _well_formed(result.provider_session_id)
        if result.success:
            assert exit_code == 0 and result.error is None
            assert result.final_text is None or _well_formed(result.final_text)
        else:
            error = result.error
            assert result.final_text is None
            assert error.kind in get_args(ErrorKind)
            assert error.category in get_args(FailureCategory)
            assert error.code is None or re.fullmatch(r"[A-Za-z0-9._-]{1,64}", error.code)
            assert _finite(error.retry_after_seconds) and _finite(error.reset_at)
        summary = adapter.parse_summary(logs, exit_code)
        assert type(summary) is SummaryOutput
        assert summary.text is None or _well_formed(summary.text)
    usage = module.parse_usage(logs)
    assert usage is None or type(usage) is ProviderUsage  # Its own constructor bounds it.
    tools = module.parse_tool_calls(logs)
    assert all(_well_formed(key) and type(count) is int and count > 0
               for key, count in tools.items())
    reading = module.parse_subscription(logs)
    if reading is not None:
        assert type(reading) is SubscriptionObservation and _well_formed(reading.event_id)
        for window in reading.windows:
            assert _well_formed(window["window"])
            assert _finite(window["used_percent"]) and _finite(window["resets_at"])


def _project_on_guest(name: str, logs: bytes) -> str:
    """The guest LLM CLI's projection of a child's output, then the host's reading of it."""
    telemetry = llm_cli._TelemetryBuffer()
    state = {"answer": None}
    for line in logs.splitlines(keepends=True):
        llm_cli._project_line(name, line, telemetry, state)
    assert state["answer"] is None or _well_formed(state["answer"])
    rendered = telemetry.render()
    for line in rendered.splitlines():
        json_value(line)  # Every relayed line is strict JSON: no NaN, Infinity or depth.
    _read_on_host(name, rendered)
    return rendered


def _scan_rollout(tmp_path, logs: bytes) -> None:
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_bytes(logs)
    emitted = []
    guest_support.codex_scan_rollouts(tmp_path, {}, emitted.append)
    for line in emitted:
        assert json_value(line)["type"] == "firm.telemetry"
    _read_on_host("codex", "".join(line + "\n" for line in emitted))


def _relay_resume(logs: bytes) -> None:
    failed = threading.Event()
    forwarded = io.StringIO()
    with contextlib.redirect_stdout(forwarded):
        agy_launch._relay(io.BytesIO(logs), "native-id", failed)
    if not failed.is_set():
        assert forwarded.getvalue() == logs.decode(errors="replace")


ROUNDS = 600


@pytest.mark.parametrize("name", sorted(SEEDS))
def test_mutated_logs_never_break_a_host_parser(name):
    rng = random.Random(f"host-{name}")
    for _ in range(ROUNDS):
        logs = _encode(rng, _mutate(rng, SEEDS[name]))
        _read_on_host(name, logs)
        _read_on_host(name, logs.decode(errors="replace"))


@pytest.mark.parametrize("name", sorted(SEEDS))
def test_mutated_child_output_never_breaks_a_guest_projection(name, tmp_path):
    rng = random.Random(f"guest-{name}")
    for _ in range(ROUNDS):
        logs = _encode(rng, _mutate(rng, SEEDS[name]))
        _project_on_guest(name, logs)
        if name == "codex":
            _scan_rollout(tmp_path, logs)
        if name == "agy":
            _relay_resume(logs)


# Untrusted documents beyond the logs: bodies roles post, a model's answer, remote
# services' replies and the host's replies to a guest. Each seed is mutated and encoded
# like a log, then thrown at the one entry point that reads it.
DOCUMENTS = {
    "llm_start": {"provider": "claude", "effort": "high", "resumed": True},
    "llm_heartbeat": {"progress": True},
    "llm_finish": {"exit_code": 0, "logs": "x", "reason": "timeout", "resumed": False},
    "chooser": {"model_class": "high", "effort": "low", "scope_guidance": ["a"],
                "functional_guidance": [], "reason": "x"},
    "quota_claude": {"five_hour": {"utilization": 5, "resets_at": "2030-01-01T00:00:00Z"},
                     "seven_day": {"utilization": 5.5, "resets_at": "2030-01-02T00:00:00+00:00"}},
    "quota_codex": {"rate_limit": {
        "primary_window": {"used_percent": 5, "reset_at": 1900000000,
                           "limit_window_seconds": 18000},
        "secondary_window": {"used_percent": 1.5, "reset_at": 1900000001,
                             "limit_window_seconds": 604800}}},
    "oauth": {"access_token": "a", "refresh_token": "r", "expires_in": 3600,
              "scope": "user:inference", "id_token": "i"},
    "github_mint": {"token": "ghs_x", "expires_at": "2030-01-01T00:00:00Z"},
    "credential": {"kind": "agy-access", "data": {"auth_method": "oauth", "token": {
        "access_token": "a", "token_type": "Bearer", "refresh_token": ""}}},
    "github_token": {"token": "ghs_x", "expires_at": 1.9e9, "access": "read"},
    # The sandbox's readers: a guest controller's reply, a Mac station relay's
    # announcement and its helper's replies (the station's session is the role's).
    "guest_result": {"ok": True, "result": {"runs": [{"run_id": "r", "running": True}]}},
    "guest_refusal": {"ok": False, "error": "The guest is busy", "code": "busy"},
    # What answered guest operations return, as the controllers write them: the Linux
    # guest's runs and a run's status, and what a Mac station's release reads.
    "linux_runs": [
        {"role_id": "r-alpha", "run_id": "run-a", "running": False, "exit_code": -9,
         "log_bytes": 12, "status": "exited", "started": 1.5, "ended": 2.5,
         "unresolved": False, "usage": {"memory_peak_bytes": 1048576, "cpu_usec": 1000,
                                        "oom_kills": 0}},
        {"role_id": "r-beta", "run_id": "run-b", "running": True, "log_bytes": 0,
         "status": "running", "unresolved": False},
    ],
    "linux_status": {"role_id": "r-alpha", "run_id": "run-r-alpha", "running": False,
                     "exit_code": 0, "log_bytes": 3, "ended": 2.5, "interrupted": False,
                     "usage": None},
    "mac_sweep": {
        "processes": {"verified": True, "tolerated": [], "extra": [], "ok": True},
        "services": {"extra": [], "tolerated": [], "unparsed": [], "verified": True, "ok": True},
        "launch_agents": {"ok": True, "verified": True, "extra": []},
        "crontab": {"ok": False, "verified": False, "error": "crontab: busy"},
        "simulators": {"shutdown": {"completed": False, "timed_out": False,
                                    "returncode": 1, "said": "simctl: no devices"}},
        "cleanup_incomplete": False, "remaining_seconds": 300.0, "ok": True,
    },
    "mac_verify": {
        "processes": {"verified": True, "tolerated": [], "extra": [], "ok": True},
        "services": {"extra": [], "tolerated": [], "unparsed": [], "verified": True, "ok": True},
        "launch_agents": {"ok": True, "verified": True, "extra": []},
        "crontab": {"ok": True, "verified": True, "empty": True},
        "ok": True, "key_present": False, "sessions": [], "drive_mounted": False,
        "status_errors": {"sessions": "ps: busy"},
    },
    "mac_reclaim": {"refused": False, "completed": True, "timed_out": False, "kept": {},
                    "categories": {"home": {"count": 7, "bytes": 4096,
                                            "skipped": {"mount": {"count": 1, "bytes": 0}}}}},
    "mac_unmount": {"mounted": False},
    "mac_sessions": {"remaining": [], "cleanup_incomplete": False},
    "mac_command_log": {"data": "MjAyNiBjbWQK", "truncated": False},
    "mac_sample": {"boot": "b", "cpus": 4, "disk_used_bytes": 40, "disk_total_bytes": 100},
    "mac_session": {"station": 1, "user": "firmstation1", "uid": 502, "ready": True,
                    "created": False, "helper": {"ready": True}},
    "mac_awake": {"screen_lock": "screenLock is off", "relock_at_login": False,
                  "power": {"displaysleep": 0, "sleep": 0, "disksleep": 0},
                  "screen_saver_idle": 0},
    "relay": {"relay": "connected"},
    "helper_result": {"id": "0" * 32, "ok": True, "result": {"apps": [{"name": "Notes"}]}},
    "helper_refusal": {"id": "0" * 32, "ok": False,
                       "error": {"code": "not_ready", "message": "dirty process ledger"}},
    # The owner's console: a mutation body, and the reply of whatever holds its port.
    "console_mutation": {"operation_id": "op-1", "message_ids": ["m1"]},
    "console_session": {"principal": "owner", "firm_id": "f", "console_scope": "s"},
    # What the guest controllers read as root: a role's Docker settings and its daemon's
    # replies, the file server's session listing (each role's client names itself
    # there), a station worker's last progress line, the login probe's verdict and the
    # station helper's status through the relay.
    "docker_config": {"auths": {"registry.test": {"auth": "a"}}, "credsStore": "pass",
                      "proxies": {"default": {"httpProxy": "http://old"}, "build": {}}},
    "docker_containers": [{"Id": "a" * 64, "Names": ["/x"]}, {"Id": "b" * 64}],
    "docker_prune": {"ContainersDeleted": ["a" * 64], "ImagesDeleted": [{"Deleted": "x"}],
                     "CachesDeleted": ["c"], "SpaceReclaimed": 4096},
    "smb_sessions": {"version": "4.19.5", "sessions": {
        "1": {"session_id": "1", "username": "firmfile-gone",
              "server_id": {"pid": "701", "task_id": "0"}},
        "2": {"session_id": "2", "username": "firmfile-kept",
              "server_id": {"pid": "702", "task_id": "0"}}}},
    "worker_done": {"result": {
        "refused": False, "completed": True, "timed_out": False,
        "categories": {"home": {"count": 7, "bytes": 4096, "skipped": {}}}}, "done": True},
    "login_probe": {"authenticated": True},
    "helper_status": {"id": 1, "ok": True, "result": {
        "ready": True, "environment": "vm-session",
        "session": {"uid": 502, "gui_uid": 502, "login_done": True, "screen_locked": False}}},
}
DOCUMENT_ROUNDS = 300


def _documents(name, events=None):
    rng = random.Random(f"document-{name}")
    for _ in range(DOCUMENT_ROUNDS):
        yield _encode(rng, _mutate(rng, events or [DOCUMENTS[name]]))


def _doubled(value) -> str:
    """``value`` as JSON with every object's members written twice."""
    if isinstance(value, dict):
        members = ",".join(f"{json.dumps(key)}:{_doubled(item)}" for key, item in value.items())
        return "{" + members + ("," + members if members else "") + "}"
    if isinstance(value, list):
        return "[" + ",".join(_doubled(item) for item in value) + "]"
    return json.dumps(value)


def _hostile(name) -> list[bytes]:
    """A document broken only where a strict decoder looks, and nested past the interpreter.

    Nesting past the interpreter beside its members, a NaN beside them, and every
    member written twice: a plain decoder keeps the last of each duplicate, so it reads
    the very document, accepted.
    """
    document = DOCUMENTS[name]
    text = json.dumps(document)
    separator = "," if document else ""
    extras = (
        ('"deep":' + _nested(PAST_THE_INTERPRETER), '"nan":NaN')
        if isinstance(document, dict) else (_nested(PAST_THE_INTERPRETER), "NaN")
    )
    return [
        *((text[0] + extra + separator + text[1:]).encode() for extra in extras),
        _doubled(document).encode(),
    ]


def _strict(raw) -> bool:
    try:
        json_value(raw)
    except ValueError:
        return False
    return True


class _Reply(io.BytesIO):
    status = 200


def _answering(monkeypatch, raw):
    """Every HTTP request, host or remote, is answered 200 with ``raw``; no socket opens."""

    class Opener:
        def open(self, *_args, **_kwargs):
            return _Reply(raw)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: Opener())


@pytest.mark.parametrize("name,members", [
    ("llm_start", "LLM_START"), ("llm_heartbeat", "LLM_HEARTBEAT"), ("llm_finish", "LLM_FINISH"),
])
def test_mutated_llm_bodies_reach_the_service_only_well_typed(name, members):
    from starlette.requests import Request

    from firm_runtime import mcp_http

    expected = {"provider": str, "effort": (str, type(None)), "resumed": bool,
                "progress": bool, "exit_code": int, "logs": str, "reason": (str, type(None))}

    async def read(raw):
        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        body = await mcp_http._read_json_body(
            Request({"type": "http", "method": "POST", "headers": []}, receive), 1024 * 1024
        )
        return mcp_http._fields(body, getattr(mcp_http, members))

    admitted = 0
    for raw in _documents(name):
        fields = asyncio.run(read(raw))
        if fields is None:
            continue
        admitted += 1
        for key, value in fields.items():
            if expected[key] is bool:
                assert type(value) is bool, (key, value)
            else:
                assert isinstance(value, expected[key]) and type(value) is not bool, (key, value)
            if isinstance(value, str):
                assert _well_formed(value)
    assert admitted  # The fuzz reaches bodies the service accepts, too.


def test_mutated_chooser_replies_raise_only_value_error():
    from firm_runtime import levels

    chosen = 0
    for raw in _documents("chooser"):
        reply = "Here is my answer:\n```json\n" + raw.decode(errors="replace") + "\n```"
        try:
            value = levels._extract_json_object(reply)
        except ValueError:
            continue
        chosen += 1
        assert type(value) is dict
        json_value(json.dumps(value))  # Within the untrusted-JSON bounds.
        try:
            levels.parse_level(value)
        except ValueError:
            pass
    assert chosen


def test_a_deeply_nested_chooser_reply_is_refused_not_a_recursion_error():
    from firm_runtime import levels

    # Deeper than the interpreter can decode, so a plain decoder raised RecursionError.
    for reply in ('{"a":' * 3000, '{"a":[' * 3000):
        with pytest.raises(ValueError):
            levels._extract_json_object("Answer: " + reply)
    # A deep quoted example first, then the answer: the answer is still found.
    answer = levels._extract_json_object(
        '{"x":' * 5000 + "1" + "}" * 5000 + ' then {"model_class": "high", "effort": "low"}'
    )
    assert answer == {"model_class": "high", "effort": "low"}


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_mutated_quota_replies_are_a_bounded_reading_or_unavailable(
    provider, monkeypatch, tmp_path
):
    from firm_runtime import claude_subscription, codex_subscription

    module = claude_subscription if provider == "claude" else codex_subscription
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"claudeAiOauth": {"accessToken": "a"}} if provider == "claude"
                               else {"tokens": {"access_token": "a"}}))
    auth.chmod(0o600)
    readings = 0
    for raw in _documents(f"quota_{provider}"):
        _answering(monkeypatch, raw)
        result = module.poll_subscription(auth)
        assert type(result) is SubscriptionPollResult
        assert result.outcome in ("reading", "unavailable")
        readings += result.outcome == "reading"
        for window in result.windows:
            assert 0 <= window["used_percent"] <= 100 and math.isfinite(window["resets_at"])
            assert _well_formed(window["window"]) and _well_formed(window["label"])
    assert readings


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_mutated_refresh_replies_renew_or_raise_a_setup_error(provider, monkeypatch):
    from firm_runtime.oauth_auth import refresh_credentials
    from firm_runtime.provider_contract import ProviderSetupError

    document = (
        {"claudeAiOauth": {"accessToken": "old", "refreshToken": "r", "expiresAt": 1}}
        if provider == "claude" else {"tokens": {"access_token": "old", "refresh_token": "r"}}
    )
    renewed = 0
    for raw in _documents("oauth"):
        _answering(monkeypatch, raw)
        try:
            result = refresh_credentials(provider, copy.deepcopy(document), 1000)
        except ProviderSetupError:
            continue
        renewed += 1
        json_value(json_text(result))  # What is saved is strict JSON again.
    assert renewed


def test_mutated_installation_token_replies_mint_or_are_github_unavailable(monkeypatch):
    from firm_runtime import github_app

    monkeypatch.setattr(github_app, "_app_jwt", lambda *_: "app-jwt")
    minted = 0
    for raw in _documents("github_mint"):
        _answering(monkeypatch, raw)
        try:
            token, expires_at = github_app._mint("org", 1, None, {}, 0)
        except github_app.GitHubUnavailable:
            continue
        minted += 1
        assert _well_formed(token) and token and math.isfinite(expires_at)
    assert minted


def test_mutated_host_replies_never_break_a_guest_client(monkeypatch, tmp_path):
    from firm_runtime.guest import credential_mirror, github_credential

    (tmp_path / "activation-token").write_text("t")
    monkeypatch.setenv("FIRM_GITHUB_URL", "http://gateway.test/github/token")
    monkeypatch.setenv("FIRM_CREDENTIALS_DIR", str(tmp_path))
    installed = issued = 0
    for name in ("credential", "github_token"):
        for raw in _documents(name):
            _answering(monkeypatch, raw)
            status, reply = guest_support.call_host("http://gateway.test/x", "t", timeout=1)
            assert status == 200 and (reply is None or type(reply) is dict)
            env = {}
            mirror = credential_mirror.CredentialMirror(
                tmp_path / "auth", url="http://gateway.test/credentials", token="t", env=env
            )
            try:
                mirror.refresh()
                installed += 1
            except credential_mirror.MirrorUnavailable:
                pass
            status, body = github_credential.fetch("firmery/app")
            if status == 200:
                issued += 1
                assert _well_formed(body["token"]) and math.isfinite(body["expires_at"])
            else:
                assert (status, body) == (503, {})
    assert installed and issued


def test_mutated_guest_controller_replies_are_a_result_or_a_named_error(tmp_path):
    from firm_sandbox import RequestRefused, SandboxUnavailable
    from firm_sandbox.guest_control import control_request
    from firm_sandbox.host_network import Boundary

    network = SimpleNamespace(boundary=lambda: Boundary.ENFORCED)
    vm = SimpleNamespace(network=network, commands=SimpleNamespace(env={"PATH": "/bin"}))
    reply = tmp_path / "reply"
    answered = refused = 0
    for name in ("guest_result", "guest_refusal"):
        for raw in _documents(name):
            reply.write_bytes(raw)
            # The controller's process writes the reply, as the guest's does.
            try:
                control_request(
                    vm, ["/bin/cat", str(reply)], "status", codes=frozenset({"busy"}), timeout=10
                )
                answered += 1
            except RequestRefused as refusal:
                refused += 1
                assert _well_formed(str(refusal))
                assert refusal.code in (None, "busy")  # Only a code the controller defines.
            except SandboxUnavailable:
                pass
    assert answered and refused


def _strict_documents(name):
    """The mutated documents a guest's reply could carry: strict JSON, one value."""
    return [json_value(raw) for raw in _fuzzed(name) if _strict(raw)]


def _counter(value):
    return value is None or (type(value) is int and value >= 0)


def test_mutated_linux_run_results_are_read_as_their_shape_or_unavailable(tmp_path, monkeypatch):
    """A guest's runs and run status, whatever their members, reach the dispatcher only
    with the types it reads (``info["running"]``, ``info["log_bytes"]``, the exit code
    of a run that ended, its usage), or as the guest not answering."""
    from firm_sandbox import Run, SandboxUnavailable
    from firm_sandbox import linux_vm_guest as guest
    from tools.test_support.linux_stand_in import simulated_sandbox

    read = {"runs": 0, "status": 0}
    with simulated_sandbox(tmp_path, monkeypatch) as (box, _machine):
        generation = box.linux._state()["generation"]
        run = Run("r-alpha", "run-r-alpha", generation)
        for name, operation in (("linux_runs", "runs"), ("linux_status", "status")):
            for document in _strict_documents(name):
                monkeypatch.setattr(guest, operation, lambda *_a, document=document: document)
                try:
                    if operation == "runs":
                        rows = [info for _run, info in box.inventory().values()]
                    else:
                        rows = [box.status(run)]
                except SandboxUnavailable:
                    continue
                read[operation] += 1
                for info in rows:
                    assert type(info["running"]) is bool and _counter(info["log_bytes"])
                    assert info["running"] or type(info["exit_code"]) is int
                    assert info.get("usage") is None or all(
                        _counter(value) for value in info["usage"].values())
                    assert all(type(info.get(key)) in (int, float, type(None))
                               for key in ("started", "ended"))
    assert all(read.values()), read


class _StationRelay:
    """A station helper that is ready and clean, answering every request."""

    def request(self, op, **_arguments):
        return {"status": "ok", "ready": True, "clean": True, "environment": "vm-session",
                "apps": []}

    def close(self):
        pass


MAC_RELEASE = {
    "station-sweep": "mac_sweep", "station-verify": "mac_verify",
    "station-reclaim": "mac_reclaim", "station-unmount": "mac_unmount",
    "station-kill-sessions": "mac_sessions", "station-command-log": "mac_command_log",
    "sample": "mac_sample", "station-session-ensure": "mac_session",
    "station-keep-awake": "mac_awake",
}


def _with(document, path, value):
    """``document`` with the member at ``path`` set to ``value``."""
    document = copy.deepcopy(document)
    _at(document, path[:-1])[path[-1]] = value
    return document


# Members a reader takes as absent or typed, sent as null: the mutations above rarely
# write one there, so each is tried as well, and each is refused as it enters.
MAC_NULLS = {
    "station-sweep": [
        _with(DOCUMENTS["mac_sweep"], ("remaining_seconds",), None),
        _with(DOCUMENTS["mac_sweep"], ("crontab", "error"), None),
        _with(DOCUMENTS["mac_sweep"], ("crontab", "cleanup_error"), None),
        _with(DOCUMENTS["mac_sweep"], ("simulators",), None),
    ],
    "station-verify": [
        _with(_with(DOCUMENTS["mac_verify"], ("crontab", "error"), None), ("crontab", "ok"), False),
        _with(DOCUMENTS["mac_verify"], ("processes", "verified"), None),
    ],
    "station-kill-sessions": [_with(DOCUMENTS["mac_sessions"], ("cleanup_incomplete",), None)],
    "station-session-ensure": [_with(DOCUMENTS["mac_session"], ("ready",), None)],
    "station-keep-awake": [_with(DOCUMENTS["mac_awake"], ("power",), None)],
    "sample": [_with(DOCUMENTS["mac_sample"], ("boot",), None)],
}


def test_mutated_mac_station_results_end_a_release_in_its_verdict(tmp_path, monkeypatch):
    """What a station's guest returns to a release or a session check, whatever its
    members, is read as the shape it is checked against as it enters, or is that step's
    failure: the release and the owner's recovery always end in a verdict, and the
    session check in a readiness, never a builtin."""
    from firm_sandbox import SandboxUnavailable, guest_results
    from firm_sandbox.mac_station import MacStation

    replies = {operation: DOCUMENTS[name] for operation, name in MAC_RELEASE.items()}
    replies["station-key-remove"] = {"present": False}

    def answer(operation, **payload):
        return guest_results.checked(
            guest_results.MAC, operation, copy.deepcopy(replies[operation]), payload
        )

    root = tmp_path / "vm"
    root.mkdir(mode=0o700)
    vm = SimpleNamespace(root=root, firm_locks=tmp_path / "locks", stations=(1,),
                         settings=SimpleNamespace(firm_id="test-firm"), enrolled=lambda: True,
                         _rpc=answer)
    station = MacStation(vm, 1, revoke=lambda lease_id: {"tunnel_closed": True})
    monkeypatch.setattr(station, "_relay", lambda *_a, **_k: _StationRelay())
    record = {"lease_id": "0" * 32, "role_id": "r-alpha",
              "baseline": {"processes": [], "services": [], "launch_agents": [], "crontab": ""}}
    def end_in_their_verdicts():
        for verdict in (station._cleanup(record), station._inspect(record)):
            assert type(verdict["clean"]) is bool
            assert all(type(check["ok"]) is bool for check in verdict["checks"].values())
        assert type(station._prepare_session().get("ready", False)) is bool

    for operation, documents in MAC_NULLS.items():
        seed = replies[operation]
        for document in documents:
            replies[operation] = document
            with pytest.raises(SandboxUnavailable, match="result is not one"):
                answer(operation, station=1)
            end_in_their_verdicts()
        replies[operation] = seed
    accepted = dict.fromkeys(MAC_RELEASE, 0)
    for operation, name in MAC_RELEASE.items():
        seed = replies[operation]
        for document in _strict_documents(name):
            replies[operation] = document
            with contextlib.suppress(SandboxUnavailable):
                answer(operation, station=1)
                accepted[operation] += 1
            end_in_their_verdicts()
        replies[operation] = seed
    assert all(accepted.values()), accepted


class _Relay:
    """A station relay process whose whole output is ``reply``: files, no process."""

    def __init__(self, reply):
        self.stdin, self.stdout = tempfile.TemporaryFile(), tempfile.TemporaryFile()
        self.stdout.write(reply)
        self.stdout.seek(0)

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0


def test_mutated_station_relay_replies_are_a_reading_or_a_named_error(monkeypatch):
    from firm_sandbox import SandboxUnavailable, mac_station
    from firm_sandbox.mac_station import RelayNotConnected

    binding = {"firm_id": "f", "role_id": "designer", "lease_id": "l"}
    monkeypatch.setattr(mac_station, "uuid4", lambda: SimpleNamespace(hex="0" * 32))

    def relay(raw):
        return mac_station.StationConnection(
            ["relay"], binding, 30, popen=lambda *_a, **_k: _Relay(raw)
        )

    connected = 0
    for raw in _documents("relay"):
        connection = relay(raw)
        try:
            connection.wait_connected()
            connected += 1
        except RelayNotConnected:
            pass
        connection.close()
    answers = {"ok": 0, "unavailable": 0}
    for name in ("helper_result", "helper_refusal"):
        for raw in _documents(name):
            connection = relay(raw)
            try:
                result = connection.request("status")
            except SandboxUnavailable:
                # A reply the station cannot read is a disconnected helper.
                continue
            finally:
                connection.close()
            answers[result["status"]] += 1
            if result["status"] == "unavailable":
                assert set(result) == {"status", "reason", "message"}
                assert _well_formed(result["reason"]) and _well_formed(result["message"])
    assert connected and all(answers.values()), (connected, answers)


def _fuzzed(name) -> list[bytes]:
    return [*_documents(name), *_hostile(name)]


def test_mutated_docker_settings_are_kept_or_replaced_and_written_back_strict(
    monkeypatch, tmp_path
):
    from firm_sandbox import linux_vm_guest as guest

    # The controller enters the role's account; this test already is the file's owner.
    monkeypatch.setattr(guest, "privileged", SimpleNamespace(
        as_user=lambda _info: contextlib.nullcontext()))
    info = {"home": str(tmp_path)}
    config = tmp_path / ".docker" / "config.json"
    config.parent.mkdir()
    kept = replaced = 0
    for raw in _fuzzed("docker_config"):
        config.write_bytes(raw)
        guest.write_docker_proxies(info, {"HTTPS_PROXY": "http://proxy.test:3128"})
        written = json_value(config.read_bytes())  # Strict JSON again, whatever was there.
        before = json_value(raw) if _strict(raw) else None
        if isinstance(before, dict):
            kept += 1
            assert {key: value for key, value in written.items() if key != "proxies"} == {
                key: value for key, value in before.items() if key != "proxies"}
        else:
            replaced += 1
            assert set(written) == {"proxies"}
        assert written["proxies"]["default"]["httpsProxy"] == "http://proxy.test:3128"
        guest.strip_docker_proxies(info)
        assert "default" not in json_value(config.read_bytes()).get("proxies", {})
    assert kept and replaced


def _docker(monkeypatch, guest, replies):
    """The role's daemon answering each endpoint from ``replies``; a stop answers nothing."""

    def run(argv, **_options):
        endpoint = argv[-1].removeprefix("http://localhost/").partition("?")[0]
        reply = replies.get(endpoint.rpartition("/")[2] if "prune" in endpoint else endpoint, b"")
        return subprocess.CompletedProcess(argv, 0, reply.decode(errors="replace"), "")

    monkeypatch.setattr(guest, "privileged", SimpleNamespace(run=run))
    monkeypatch.setattr(guest, "role_environment", lambda _info: {})


def _reclaimed(guest):
    categories = guest.reclaim_docker({"uid": 2001, "gid": 2001}, time.monotonic() + 30)
    assert set(categories) == {"docker_containers", "docker_image_deletion_records",
                               "docker_build_cache"}
    for report in categories.values():
        # Counted (even when a container would not stop), or unknown, never invented.
        if report["count"] is None:
            assert report["bytes"] is None and not report["completed"]
        else:
            assert type(report["count"]) is int and type(report["bytes"]) is int
            assert 0 <= report["count"] and 0 <= report["bytes"] < 2**64
    return categories


def test_mutated_docker_daemon_replies_are_counted_only_when_strict(monkeypatch):
    from firm_sandbox import linux_vm_guest as guest

    prune = json.dumps(DOCUMENTS["docker_prune"]).encode()
    stopped = 0
    for raw in _fuzzed("docker_containers"):
        _docker(monkeypatch, guest, {"containers/json": raw, "prune": prune})
        listed = json_value(raw) if _strict(raw) else None
        listed = (
            isinstance(listed, list) and all(
                isinstance(item, dict) and isinstance(item.get("Id"), str)
                and re.fullmatch(r"[0-9a-f]{64}", item["Id"]) for item in listed)
        )
        skipped = _reclaimed(guest)["docker_containers"]["skipped"]
        assert ("stop_failed" in skipped) is not listed
        stopped += listed
    counted = 0
    containers = json.dumps(DOCUMENTS["docker_containers"]).encode()
    for raw in _fuzzed("docker_prune"):
        _docker(monkeypatch, guest, {"containers/json": containers, "prune": raw})
        for report in _reclaimed(guest).values():
            assert report["count"] is None or _strict(raw)
            counted += report["completed"]
    assert stopped and counted


def test_mutated_smbstatus_listings_are_sessions_or_a_runtime_error(monkeypatch):
    from firm_sandbox import linux_vm_guest as guest

    listed = refused = 0
    for raw in _fuzzed("smb_sessions"):
        reply = subprocess.CompletedProcess(["smbstatus"], 0, raw.decode(errors="replace"), "")
        monkeypatch.setattr(guest, "privileged", SimpleNamespace(
            run=lambda *_a, reply=reply, **_k: reply))
        try:
            pids = guest.smb_session_pids("firmfile-gone")
        except RuntimeError:
            refused += 1
            continue
        assert _strict(raw)  # Read only when strict: no duplicate can hide a session.
        assert all(type(pid) is int and pid >= 0 for pid in pids)
        listed += 1
    assert listed and refused


class _Worker(_Relay):
    """A station worker whose whole output is ``reply``."""

    def kill(self):
        pass


WORKER_PROGRESS = [
    {"result": {"refused": False, "completed": False, "timed_out": False,
                "categories": {"home": {"count": 1, "bytes": 10, "skipped": {}}}}},
    DOCUMENTS["worker_done"],
]


def test_mutated_station_worker_progress_is_a_result_or_unreadable(monkeypatch, tmp_path):
    from firm_sandbox import mac_vm_guest as guest

    info = {"station": 1, "user": "firmstation1", "uid": os.getuid(), "gid": os.getgid(),
            "groups": [os.getgid()], "home": str(tmp_path), "drive": str(tmp_path / "drive"),
            "scratch": str(tmp_path / "scratch")}
    finished = failed = 0
    for raw in [*_documents("worker_done", WORKER_PROGRESS),
                *(line + b"\n" for line in _hostile("worker_done"))]:
        monkeypatch.setattr(guest.subprocess, "Popen", lambda *_a, raw=raw, **_k: _Worker(raw))
        try:
            _, timed_out = guest.station_worker(info, "reclaim", 10)
        except guest.Unreadable:
            failed += 1
            continue
        assert timed_out is False
        # Finished only when every line it read was strict JSON.
        assert all(_strict(line) for line in raw.split(b"\n")[:-1])
        finished += 1
    assert finished and failed


def test_mutated_login_probe_output_is_a_verdict_never_a_crash(monkeypatch, tmp_path):
    from firm_sandbox import mac_vm_guest as guest

    monkeypatch.setattr(guest, "STATE", tmp_path)
    monkeypatch.setattr(guest, "screen_sharing_ready", lambda _deadline: None)
    monkeypatch.setattr(guest, "station_password", lambda _info: "secret")
    monkeypatch.setattr(guest, "password_verdict", lambda _info, _deadline: "right")
    info = {"station": 1, "user": "firmstation1"}
    accepted = declined = 0
    for raw in _fuzzed("login_probe"):
        # Third-party output comes first; the probe's verdict is its last line.
        output = b"vncdotool: connected\n" + raw
        monkeypatch.setattr(guest, "control_child", lambda *_a, output=output, **_k: (0, output))
        logged_in = guest.session_login(info, time.monotonic() + 30)
        assert type(logged_in) is bool
        if logged_in:
            accepted += 1
            assert json_value(output.splitlines()[-1])["authenticated"] is True
        else:
            declined += 1
    assert accepted and declined


def test_mutated_helper_status_replies_are_a_state_or_none(monkeypatch):
    from firm_sandbox import mac_vm_guest as guest

    info = {"station": 1, "uid": 502}
    ready = unavailable = 0
    for raw in _fuzzed("helper_status"):
        monkeypatch.setattr(guest, "control_child", lambda *_a, raw=raw, **_k: (0, raw))
        state = guest.helper_status(info, time.monotonic() + 30)
        assert state is None or type(state) is dict
        assert state is None or _strict(raw)
        found = guest.session_ready(info, state)
        assert type(found) is bool
        ready += found
        unavailable += state is None
    assert ready and unavailable


def test_mutated_console_mutation_bodies_are_refused_or_handled_never_raised(tmp_path):
    from runtime_test_support import CONSOLE_ORIGIN, console_login, console_system

    _, _, _, app = console_system(tmp_path)
    headers = {"Origin": CONSOLE_ORIGIN, "Sec-Fetch-Site": "same-origin",
               "Content-Type": "application/json"}
    refused = handled = 0
    with console_login(app) as client:
        for raw in _documents("console_mutation"):
            # The test client raises whatever the console raises, so a 500 is never hidden.
            response = client.post("/api/messages/dismiss", headers=headers, content=raw)
            assert response.status_code < 500, response.text
            if response.json().get("error", {}).get("code") == "invalid_json":
                refused += 1
            else:
                handled += 1
    assert refused and handled


def test_mutated_replies_on_the_console_port_are_a_session_or_none(monkeypatch, tmp_path):
    from firm_runtime import foreground
    from firm_sandbox.firm_paths import FirmDirectory

    monkeypatch.setattr(foreground, "read_console_key", lambda _durable: "key")
    monkeypatch.setattr(foreground, "console_scope", lambda *_: "s")
    record = {"pid": os.getpid(), "firm_id": "f", "console_scope": "s", "console_port": 1}
    firm = FirmDirectory(tmp_path, create=True)
    sessions = 0
    for raw in _documents("console_session"):

        @contextlib.contextmanager
        def answering(*_args, raw=raw, **_kwargs):
            yield _Reply(raw)

        monkeypatch.setattr(foreground, "open_loopback", answering)
        value = foreground._console_read(record, firm, "/api/session")
        assert value is None or type(value) is dict
        sessions += value is not None
    assert sessions


def test_the_fuzz_reaches_the_events_it_mutates():
    # Unmutated seeds are read as the events they are, so the fuzz explores real paths.
    for name, events in SEEDS.items():
        logs = "".join(json.dumps(event) + "\n" for event in events)
        assert len(list(json_objects(logs))) == len(events)
        assert _project_on_guest(name, logs.encode())
    assert codex_provider.parse_tool_calls(
        "".join(json.dumps(event) + "\n" for event in SEEDS["codex"])
    ) == {"image_generation": 3, "mcp__firm__send_mail": 1, "command_execution": 1}
