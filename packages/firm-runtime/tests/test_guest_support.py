"""The guest's shared helpers: the one client for calls to the host, and rollout files.
The untrusted JSON reader and emitter they use is the sandbox's ``strict_json``."""

from __future__ import annotations

import http.client
import io
import json
import urllib.error

import pytest

from firm_runtime.guest import guest_support


class _Opener:
    """urllib's opener, answering every request from ``answer(request)``."""

    def __init__(self, answer):
        self.answer = answer

    def open(self, request, timeout):
        return self.answer(request)


@pytest.mark.parametrize("answer,expected", [
    (lambda: _status(200, b'{"a": 1}'), (200, {"a": 1})),
    (lambda: _status(200, b"[1]"), (200, None)),
    (lambda: _status(200, b'{"a": NaN}'), (200, None)),
    (lambda: _status(200, b"x" * (guest_support.MAX_HOST_REPLY_BYTES + 1)), (200, None)),
    (lambda: _refused(403, b'{"error": "x"}'), (403, {"error": "x"})),
    (lambda: _refused(500, b"\xff"), (500, None)),
    (lambda: (_ for _ in ()).throw(OSError("unreachable")), (None, None)),
    (lambda: (_ for _ in ()).throw(http.client.IncompleteRead(b"")), (None, None)),
])
def test_a_host_call_returns_a_status_and_an_object_or_none(monkeypatch, answer, expected):
    built = []

    def build_opener(*handlers):
        built.append(handlers)
        return _Opener(lambda _request: answer())

    monkeypatch.setattr(guest_support.urllib.request, "build_opener", build_opener)
    assert guest_support.call_host("http://gateway/x", "t", timeout=1) == expected
    ((proxy, redirect),) = built
    assert proxy.proxies == {}  # Never through a proxy the environment names.
    assert redirect.redirect_request(None, None, 302, "", {}, "http://elsewhere") is None


def _status(status, body):
    reply = io.BytesIO(body)
    reply.status = status
    return reply


def _refused(status, body):
    return urllib.error.HTTPError("http://gateway/x", status, "refused", {}, io.BytesIO(body))


def test_codex_rollout_reader_skips_hostile_lines(tmp_path):
    usage = {
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": {"input_tokens": 5, "output_tokens": 2}},
        },
    }
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text(
        "\n".join(
            [
                '{"n": ' + "9" * 5000 + "}",
                "[" * 200000 + "]" * 200000,
                "not json",
                json.dumps({"type": "response_item",
                            "payload": {"type": "function_call", "name": []}}),
                '{"type": "event_msg", "payload": {"type": "token_count", "info": '
                '{"total_token_usage": {"input_tokens": 1e999}}}}',
                json.dumps(usage),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    events = []
    guest_support.codex_scan_rollouts(tmp_path, {}, events.append)
    assert [json.loads(event)["usage"]["total_token_usage"] for event in events] == [
        {"input_tokens": 5, "output_tokens": 2}
    ]
