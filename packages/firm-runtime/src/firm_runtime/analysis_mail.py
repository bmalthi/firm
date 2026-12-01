"""Analysis of mail: a window's conversations and the owner's waiting inbox."""

from __future__ import annotations

import json
from collections import Counter, defaultdict

from .analysis_common import batches, duration, latency
from .requests import pending_requests
from .store import OWNER


def conversations(
    db, now, start, end, employee_id, cutoffs, *, conversation_id=None
):
    messages = _load_messages(db, start, end, employee_id, cutoffs, conversation_id)
    deliveries, started_at, notices = _delivery_facts(db, messages, cutoffs)
    selected, backlog, edges, reads, arrivals = _classify(
        messages, deliveries, started_at, notices, now, start, end, employee_id
    )
    rows = _conversation_rows(selected, now)
    if conversation_id:
        rows = [
            {**m, "id": f"message:{m['sequence']:020d}", "type": "message"} for m in selected
        ]
    else:
        rows += [
            {
                "id": f"traffic:{a}:{b}",
                "type": "traffic",
                "author_id": a,
                "employee_id": b,
                "deliveries": count,
                "owner_or_operations": a.startswith("@") or b.startswith("@"),
            }
            for (a, b), count in edges.items()
        ]
        rows += backlog
    return {
        "rows": rows,
        "message_count": len(selected),
        "delivery_count": sum(len(m["deliveries"]) for m in selected),
        "read_delay": latency(reads),
        "reads_by_arrival": {
            "while_running": latency(arrivals["while_running"]),
            "before_work_period": latency(arrivals["before_work_period"]),
            "unattributed": latency(arrivals["unattributed"]),
            "after_notice": latency(arrivals["after_notice"]),
            "read_without_notice": arrivals["never_announced"],
            "semantics": "Recorded reads, by whether the reading work period had already "
            "started when the message arrived. while_running and before_work_period "
            "measure from arrival; after_notice measures from the waiting-mail notice "
            "that first named the message. Reading records receipt, not completion or "
            "understanding. read_without_notice counts reads without a recorded notice.",
        },
        "pending_deliveries_from_before_window": len(backlog),
        "dispositions": dict(
            Counter(d["disposition"] for m in selected for d in m["deliveries"])
        ),
        "undeliverable_reasons": dict(
            Counter(
                d["failure_reason"] or "unrecorded"
                for m in selected
                for d in m["deliveries"]
                if d["disposition"] == "undeliverable"
            )
        ),
    }


def _load_messages(db, start, end, employee_id, cutoffs, conversation_id):
    """The window's messages, or one conversation's, keyed by message id in sequence order."""
    # The conversation list shows only an 80-character preview; read whole bodies only
    # for the one conversation whose messages are returned.
    body = "m.body" if conversation_id else "substr(m.body,1,200) AS body"
    cols = (
        "m.message_id,m.sequence,m.conversation_id,m.author_id,m.subject,"
        f"{body},m.created_at,m.reply_to"
    )
    if conversation_id:
        cols += ",m.summary"
    where = ["m.rowid<=?"]
    args = [cutoffs["messages"]]
    if conversation_id:
        where.append("m.conversation_id=?")
        args.append(conversation_id)
    else:
        where.append(
            "((m.created_at>=? AND m.created_at<?) OR "
            "(m.created_at<? AND EXISTS("
            "SELECT 1 FROM message_deliveries d WHERE d.message_id=m.message_id "
            "AND d.disposition='pending')))"
        )
        args.extend([start, end, start])
    if employee_id:
        where.append(
            "(m.author_id=? OR EXISTS("
            "SELECT 1 FROM message_deliveries d WHERE d.message_id=m.message_id "
            "AND d.employee_id=?))"
        )
        args.extend([employee_id, employee_id])
    messages = {
        r["message_id"]: dict(r)
        for r in db.execute(
            f"SELECT {cols} FROM messages m WHERE "
            + " AND ".join(where)
            + " ORDER BY m.sequence",
            args,
        )
    }
    return messages


def _delivery_facts(db, messages, cutoffs):
    """The messages' deliveries, when each reading work period began, and mail notices."""
    deliveries = defaultdict(list)
    for batch in batches(messages):
        placeholders = ",".join("?" for _ in batch)
        for r in db.execute(
            "SELECT message_id,employee_id,disposition,disposition_at,failure_reason,"
            f"read_activation_id FROM message_deliveries WHERE message_id IN ({placeholders})",
            batch,
        ):
            deliveries[r["message_id"]].append(dict(r))
    activation_ids = {
        d["read_activation_id"]
        for ds in deliveries.values()
        for d in ds
        if d["read_activation_id"] is not None
    }
    started_at = {}
    for batch in batches(activation_ids):
        placeholders = ",".join("?" for _ in batch)
        for r in db.execute(
            "SELECT activation_id,started_at FROM activations "
            f"WHERE rowid<=? AND activation_id IN ({placeholders})",
            (cutoffs["activations"], *batch),
        ):
            started_at[r["activation_id"]] = r["started_at"]
    reader_ids = {
        d["employee_id"]
        for ds in deliveries.values()
        for d in ds
        if d["disposition"] == "read"
    }
    notices = defaultdict(list)
    if cutoffs["analysis_events"] and reader_ids:
        for batch in batches(reader_ids):
            placeholders = ",".join("?" for _ in batch)
            for r in db.execute(
                "SELECT employee_id,observed_at,payload_json FROM analysis_events "
                "WHERE kind='mail.presented' AND rowid<=? "
                f"AND employee_id IN ({placeholders})",
                (cutoffs["analysis_events"], *batch),
            ):
                payload = json.loads(r["payload_json"])
                if payload.get("value") is not None:
                    notices[r["employee_id"]].append(
                        (payload.get("previous") or 0, payload["value"], r["observed_at"])
                    )
    return deliveries, started_at, notices


def _classify(messages, deliveries, started_at, notices, now, start, end, employee_id):
    """Sort messages into the window's, the backlog and traffic edges, timing each read."""

    def announced_at(employee_id, sequence):
        """When a waiting-mail notice first named this message to this role."""
        covering = [
            at for low, high, at in notices[employee_id] if low < sequence <= high
        ]
        return min(covering) if covering else None

    selected = []
    backlog = []
    edges = Counter()
    reads = []
    # Read mail split by whether its reading work period had already begun when it
    # arrived: mail read while the role was already running was noticed mid-period.
    while_running = []
    before_work_period = []
    unattributed = []
    after_notice = []
    never_announced = 0
    for mid, message in messages.items():
        recipients = deliveries[mid]
        if (
            employee_id
            and message["author_id"] != employee_id
            and not any(d["employee_id"] == employee_id for d in recipients)
        ):
            continue
        message["deliveries"] = recipients
        if start <= message["created_at"] < end:
            selected.append(message)
            for d in recipients:
                if d["disposition"] == "read":
                    delay = duration(message["created_at"], d["disposition_at"])
                    reads.append(delay)
                    began = started_at.get(d["read_activation_id"])
                    if began is None:
                        unattributed.append(delay)
                    elif began <= message["created_at"]:
                        while_running.append(delay)
                    else:
                        before_work_period.append(delay)
                    announced = announced_at(d["employee_id"], message["sequence"])
                    if announced is None:
                        never_announced += 1
                    else:
                        after_notice.append(duration(announced, d["disposition_at"]))
                if employee_id and employee_id not in (message["author_id"], d["employee_id"]):
                    continue
                edges[(message["author_id"], d["employee_id"])] += 1
        elif message["created_at"] < start:
            for d in recipients:
                if d["disposition"] == "pending" and (
                    not employee_id or d["employee_id"] == employee_id
                ):
                    backlog.append(
                        {
                            "id": f"backlog:{mid}:{d['employee_id']}",
                            "type": "backlog",
                            "message_id": mid,
                            "conversation_id": message["conversation_id"],
                            "author_id": message["author_id"],
                            "employee_id": d["employee_id"],
                            "pending_age_seconds": duration(message["created_at"], now),
                        }
                    )
    arrivals = {
        "while_running": while_running,
        "before_work_period": before_work_period,
        "unattributed": unattributed,
        "after_notice": after_notice,
        "never_announced": never_announced,
    }
    return selected, backlog, edges, reads, arrivals


def _conversation_rows(selected, now):
    """One row per conversation with the window's messages, delays and pending ages."""
    groups = defaultdict(list)
    for message in selected:
        groups[message["conversation_id"]].append(message)
    rows = []
    for cid, group in groups.items():
        ds = [d for m in group for d in m["deliveries"]]
        delays = [
            duration(m["created_at"], d["disposition_at"])
            for m in group
            for d in m["deliveries"]
            if d["disposition"] == "read"
        ]
        ages = [
            duration(m["created_at"], now)
            for m in group
            for d in m["deliveries"]
            if d["disposition"] == "pending"
        ]
        # The thread is titled by its first message, as owner mail titles a thread.
        first = min(group, key=lambda m: m["sequence"])
        rows.append(
            {
                "id": "conversation:" + cid,
                "type": "conversation",
                "conversation_id": cid,
                "subject": first["subject"],
                "preview": (" ".join(first["body"].split())[:80]
                            if first["subject"] is None else None),
                "messages": len(group),
                "replies": sum(m["reply_to"] is not None for m in group),
                "participants": sorted(
                    {m["author_id"] for m in group} | {d["employee_id"] for d in ds}
                ),
                "last_activity": max(m["created_at"] for m in group),
                "dispositions": dict(Counter(d["disposition"] for d in ds)),
                "read_delay": latency(delays),
                "pending_age": latency(ages),
            }
        )
    return rows


def inbox(db, now, employee_id, cutoff):
    """The mail still waiting in the owner's inbox, with its bodies, sampled now.

    Dispositions are current, so read and dismissed mail is gone from here and the
    analysis window does not bound it; `conversations` is where a window's traffic is
    counted.
    """
    query = (
        "SELECT m.message_id,m.sequence,m.conversation_id,m.author_id,m.subject,m.created_at,"
        "m.reply_to,m.body FROM message_deliveries d JOIN messages m USING(message_id) "
        "WHERE d.employee_id=? AND d.disposition='pending' AND m.rowid<=?"
    )
    args = [OWNER, cutoff]
    if employee_id:
        query += " AND m.author_id=?"
        args.append(employee_id)
    rows = [
        {
            **dict(r),
            "id": f"pending:{r['sequence']:020d}",
            "type": "pending_mail",
            "pending_age_seconds": duration(r["created_at"], now),
        }
        for r in db.execute(query, args)
    ]
    requests = [
        request
        for request in pending_requests(db, now)
        if not employee_id or request["employee_id"] == employee_id
    ]
    return {
        "rows": rows,
        "pending_count": len(rows),
        "pending_age": latency([r["pending_age_seconds"] for r in rows]),
        "pending_requests": requests,
        "pending_request_count": len(requests),
        "needs_owner_count": len(rows) + len(requests),
        "semantics": "Mail pending for the owner right now, oldest first, with full bodies; "
        "use limit and the cursor to page through it. pending_requests are what roles asked "
        "the owner for and are waiting on: decide them with firm requests.",
    }
