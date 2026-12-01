"""The guest's shared helpers: reading Codex rollout files."""

from __future__ import annotations

import json

from firm_runtime.guest import guest_support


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
