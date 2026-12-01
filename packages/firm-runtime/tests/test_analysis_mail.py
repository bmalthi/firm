"""Analysis conversations and owner inbox sections (``analysis_mail``)."""

import json

import pytest
from runtime_test_support import analysis_read as read
from runtime_test_support import analysis_system
from runtime_test_support import start_and_admit as start

from firm_runtime.store import OWNER


@pytest.fixture
def system(tmp_path):
    return analysis_system(tmp_path)


def test_deliveries_claim_latency_old_backlog_and_bounded_detail(system):
    runtime, now, reader = system
    first = start(runtime)
    children = [
        runtime.lifecycle.hire("founder", f"analyst{i}", "Work", "main", request_id=f"hire{i}")[
            "employee_id"
        ]
        for i in range(2)
    ]
    old = runtime.owner.send_mail(OWNER, [children[0]], "old", request_id="old")
    now[0] = 1100
    message = runtime.owner.send_mail(
        OWNER, ["founder", *children], "<script>literal</script>", request_id="multi",
    )
    now[0] = 1120
    runtime.tools(first.token).read(message["message_id"])
    data = reader.read("conversations", from_at=1050, until=1200)
    assert data["message_count"] == 1 and data["delivery_count"] == 3
    assert data["read_delay"]["median_seconds"] == 20
    assert data["read_delay"]["samples"] == 1
    assert data["pending_deliveries_from_before_window"] == 1
    assert any(r.get("message_id") == old["message_id"] for r in data["rows"])
    waiting = {r["employee_id"]: r["pending_mail"] for r in read(reader, "readiness")["rows"]}
    assert waiting["founder"] is None
    assert waiting[children[0]] == {"deliveries": 2, "oldest_age_seconds": 120}
    assert waiting[children[1]] == {"deliveries": 1, "oldest_age_seconds": 20}
    conversation = next(r for r in data["rows"] if r["type"] == "conversation")
    detail = read(
        reader, "conversations", conversation_id=conversation["conversation_id"], limit=1
    )
    assert detail["rows"][0]["body"] == "<script>literal</script>"


def test_claims_split_by_whether_the_work_period_had_already_started(system):
    runtime, now, reader = system
    now[0] = 900
    runtime.owner.send_mail(OWNER, ["founder"], "before", request_id="before")
    now[0] = 1000
    invocation = start(runtime)
    now[0] = 1100
    during = runtime.owner.send_mail(OWNER, ["founder"], "during", request_id="during")
    now[0] = 1150
    runtime.tools(invocation.token).read(during["message_id"])
    split = read(reader, "conversations")["reads_by_arrival"]
    assert split["while_running"]["samples"] == 1
    assert split["while_running"]["median_seconds"] == 50
    assert split["before_work_period"]["samples"] == 1
    assert split["before_work_period"]["median_seconds"] == 250
    assert split["unattributed"]["samples"] == 0


def test_waiting_mail_notice_is_recorded_and_timed_against_the_claim(system):
    runtime, now, reader = system
    invocation = start(runtime)
    tools = runtime.tools(invocation.token)
    now[0] = 1100
    message = runtime.owner.send_mail(OWNER, ["founder"], "during", request_id="during")
    now[0] = 1120
    announced = tools.list_reminders()
    assert announced["mail_waiting"]["senders"][0][1] == 1
    now[0] = 1160
    tools.read(message["message_id"])
    split = read(reader, "conversations")["reads_by_arrival"]
    assert split["after_notice"]["samples"] == 1
    assert split["after_notice"]["median_seconds"] == 40
    assert split["read_without_notice"] == 0
    assert split["while_running"]["median_seconds"] == 60
    assert any(r.get("kind") == "mail.presented" for r in read(reader, "timeline")["rows"])


def test_owner_inbox_lists_pending_mail_with_bodies_and_author_labels(system):
    runtime, now, reader = system
    start(runtime)
    analyst = runtime.lifecycle.hire("founder", "analyst", "Work", "main", request_id="hire")[
        "employee_id"
    ]
    with runtime.store.transaction() as db:
        db.execute(
            "UPDATE roles SET public_profile=? WHERE employee_id=?",
            ("# Profile\n\n**Public name:** Wren Calloway\n", analyst),
        )
    waiting = runtime.messaging.send(
        analyst, ["owner"], [], "Need a decision on the drive", subject="Decision",
        request_id="ask",
    )
    claimed = runtime.messaging.send(analyst, ["owner"], [], "Already read", request_id="read")
    dismissed = runtime.messaging.send(analyst, ["owner"], [], "Not interesting", request_id="skip")
    runtime.messaging.read(OWNER, claimed["message_id"])
    runtime.messaging.dismiss_exact(OWNER, [dismissed["message_id"]], request_id="dismiss")
    now[0] = 1300
    data = read(reader, "inbox")
    assert [row["message_id"] for row in data["rows"]] == [waiting["message_id"]]
    row = data["rows"][0]
    assert row["type"] == "pending_mail"
    assert row["subject"] == "Decision"
    assert row["body"] == "Need a decision on the drive"
    assert row["author_id"] == analyst
    assert row["pending_age_seconds"] == 300
    assert data["pending_count"] == 1
    assert data["pending_age"]["median_seconds"] == 300
    assert data["role_labels"][analyst] == {
        "address": "founder/analyst",
        "identity": "Wren Calloway",
        "employment": "active",
    }
    # Waiting mail is current, so a window that starts after it was sent still reports it.
    later = reader.read("inbox", from_at=1250, until=1400)
    assert [r["message_id"] for r in later["rows"]] == [waiting["message_id"]]


def test_owner_inbox_pages_like_other_sections(system):
    runtime, _, reader = system
    start(runtime)
    sent = [
        runtime.messaging.send(
            "founder", ["owner"], [], f"Item {index}", request_id=f"mail{index}",
        )[
            "message_id"
        ]
        for index in range(3)
    ]
    first = read(reader, "inbox", limit=2)
    assert [row["message_id"] for row in first["rows"]] == sent[:2]
    assert first["total_rows"] == 3 and first["has_more"]
    second = read(reader, "inbox", limit=2, cursor=first["next_cursor"])
    assert [row["message_id"] for row in second["rows"]] == sent[2:]
    assert not second["has_more"] and second["next_cursor"] is None


def test_a_conversation_is_titled_by_its_first_message(system):
    runtime, _, reader = system
    founder = "founder"
    analyst = runtime.lifecycle.hire(
        founder, "analyst", "Own analysis.", "main", request_id="hire-analyst"
    )["employee_id"]
    first = runtime.messaging.send(
        founder, [analyst], [], " " * 220 + "Opening question body", request_id="open"
    )
    runtime.messaging.reply(
        analyst, first["message_id"], [founder], "A later reply body", request_id="reply"
    )
    conversation = next(
        r for r in read(reader, "conversations")["rows"] if r["type"] == "conversation"
    )
    assert conversation["messages"] == 2
    assert conversation["subject"] is None
    assert conversation["preview"] == "Opening question body"


def test_a_conversations_messages_are_read_through_its_index(system):
    _, _, reader = system
    with reader.snapshot() as (db, _):
        plans = [
            tuple(r)
            for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT message_id FROM messages "
                "WHERE conversation_id='x1' ORDER BY sequence LIMIT 100"
            )
        ]
    assert any("messages_by_conversation" in r[3] for r in plans), plans


def test_conversations_report_undeliverable_mail_without_bodies(system):
    runtime, now, reader = system
    start(runtime)
    analyst = runtime.lifecycle.hire("founder", "analyst", "Work", "main", request_id="hire")[
        "employee_id"
    ]
    other = runtime.lifecycle.hire("founder", "other", "Work", "main", request_id="hire2")[
        "employee_id"
    ]
    opening = runtime.owner.send_mail(
        OWNER, ["founder", analyst], "Plan", subject="Plan", request_id="opening",
    )
    runtime.messaging.introduce(analyst, opening["message_id"], [other], [], False,
                                "Adding a reader.", request_id="widen")
    runtime.messaging.reply(
        "founder", opening["message_id"], [], "confidential draft", request_id="draft",
    )
    stranded = runtime.owner.send_mail(OWNER, [other], "For you", request_id="stranded")
    runtime.lifecycle.fire("founder", other, reason="done", request_id="fire")
    now[0] = 1200
    data = read(reader, "conversations")
    # Both the widened reply and the mail addressed to the retired role are stranded.
    assert data["undeliverable_reasons"] == {"recipient retired": 2}
    assert data["dispositions"]["undeliverable"] == 2
    assert "confidential draft" not in json.dumps(data)
    assert stranded["message_id"] in json.dumps(data)
    # The introduction started a second conversation; the founder's draft stayed in the first.
    rows = {r["conversation_id"]: r for r in data["rows"] if r["type"] == "conversation"}
    assert rows[opening["conversation_id"]]["messages"] == 2
    assert sorted(rows[opening["conversation_id"]]["participants"]) == [analyst, "founder", OWNER]
    widened = next(
        r for r in rows.values() if other in r["participants"] and OWNER in r["participants"]
    )
    assert widened["messages"] == 1
    assert widened["dispositions"] == {"undeliverable": 1, "pending": 2}
