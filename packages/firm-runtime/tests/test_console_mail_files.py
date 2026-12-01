"""Console mail, inbox, incidents, requests, results and the file browser
(``console_mail``, ``console_files``).
"""

import json

import pytest
from runtime_test_support import CONSOLE_HOST as HOST
from runtime_test_support import CONSOLE_ORIGIN as ORIGIN
from runtime_test_support import console_login as _login
from runtime_test_support import console_post as _post
from runtime_test_support import console_system as _system

from firm_runtime.console import build_console_app
from firm_runtime.errors import FirmError
from firm_runtime.messaging import MAX_BODY_BYTES
from firm_runtime.requests import MAX_REASON
from firm_runtime.store import OWNER
from firm_sandbox import RequestRefused, SandboxUnavailable
from firm_sandbox.errors import INVALID_PATH
from firm_sandbox.linux_stand_in import local_runner


def test_owner_inbox_filters_before_paging_and_dismissal_replays(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    ids = []
    for i in range(5):
        ids.append(
            runtime.messaging.send(founder, [OWNER], [], f"Report {i}", request_id=f"owner-{i}")[
                "message_id"
            ]
        )
        runtime.messaging.send(founder, [analyst], [], "Internal", request_id=f"internal-{i}")
    with _login(app) as client:
        assert client.get("/api/snapshot").json()["needs_you"]["owner_mail"] == 5
        payload = {"operation_id": "dismiss", "message_ids": [ids[1], ids[3]]}
        result = _post(client, "/api/messages/dismiss", payload)
        assert result.json() == {"status": "dismissed", "message_ids": payload["message_ids"]}
        assert _post(client, "/api/messages/dismiss", payload).json() == result.json()
        assert (
            _post(client, "/api/messages/dismiss", {**payload, "operation_id": "new"}).status_code
            == 400
        )
        assert (
            _post(client, "/api/messages/dismiss", {**payload, "message_ids": [ids[0]]}).status_code
            == 400
        )
        first = client.get("/api/inbox?view=new&limit=2").json()
        assert [m["message_id"] for m in first["messages"]] == [ids[4], ids[2]]
        assert first["messages"][0]["owner_delivery"] == {
            "disposition": "pending",
            "disposition_at": None,
        }
        assert first["messages"][0]["regarding"] is None
        last = client.get("/api/inbox", params={"before": first["next_cursor"], "limit": 2}).json()
        assert [m["message_id"] for m in last["messages"]] == [ids[0]]
        assert last["next_cursor"] is None
        done = client.get("/api/inbox?view=done&limit=1").json()
        assert [m["message_id"] for m in done["messages"]] == [ids[3]]
        assert done["messages"][0]["owner_delivery"]["disposition_at"] is not None
        assert client.get("/api/snapshot").json()["needs_you"]["owner_mail"] == 3
        assert len(client.get("/api/inbox?view=all").json()["messages"]) == 5
        assert len(client.get("/api/messages").json()["messages"]) == 10
        reply = _post(
            client,
            "/api/messages/reply",
            {
                "operation_id": "answer",
                "message_id": ids[0],
                "body": "Thanks",
            },
        )
        assert reply.status_code == 200
        assert client.get("/api/snapshot").json()["needs_you"]["owner_mail"] == 2


@pytest.mark.parametrize(
    "path",
    [
        "/api/inbox?view=invalid",
        "/api/inbox?limit=0",
        "/api/inbox?before=no",
        "/api/inbox?before=0",
        "/api/incidents?recent=-1",
        "/api/incidents?recent=101",
        "/api/incidents?recent=no",
        "/api/results?limit=0",
        "/api/results?limit=201",
        "/api/results?limit=no",
    ],
)
def test_new_console_queries_validate_parameters(tmp_path, path):
    _, _, _, app = _system(tmp_path)
    with _login(app) as client:
        assert client.get(path).status_code == 400


def test_between_role_mail_filters_owner_deliveries_before_paging(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    expected = [
        runtime.messaging.send(
            analyst, [founder], [], f"Between roles {index}", request_id=f"between-{index}",
        )["message_id"]
        for index in range(55)
    ]
    dismissed = [
        runtime.messaging.send(
            analyst, [OWNER], [], f"Dismissed {index}", request_id=f"dismissed-{index}",
        )["message_id"]
        for index in range(210)
    ]
    for offset in range(0, len(dismissed), 100):
        runtime.messaging.dismiss_exact(
            OWNER, dismissed[offset:offset + 100], request_id=f"done-{offset}"
        )
    pending = runtime.messaging.send(analyst, [OWNER], [], "Still new", request_id="pending")
    with _login(app) as client:
        # The unfiltered feed really is buried under more than the UI's 200-message cap.
        assert all(
            message["message_id"] in dismissed + [pending["message_id"]]
            for message in client.get("/api/messages?limit=100").json()["messages"]
        )
        first = client.get("/api/messages?scope=between_roles&limit=50").json()
        assert [m["message_id"] for m in first["messages"]] == list(reversed(expected))[:50]
        assert first["next_cursor"] is not None
        second = client.get(
            "/api/messages", params={
                "scope": "between_roles", "limit": 50, "before": first["next_cursor"],
            },
        ).json()
        assert [m["message_id"] for m in second["messages"]] == list(reversed(expected))[50:]
        assert second["next_cursor"] is None
        assert [m["message_id"] for m in client.get("/api/inbox?view=new").json()["messages"]] == [
            pending["message_id"]
        ]


def test_incident_listing_uses_readiness_and_hydrates_immutable_notices(tmp_path, monkeypatch):
    runtime, founder, analyst, app = _system(tmp_path)
    now = [1000.0]
    runtime.store.clock = lambda: now[0]
    with runtime.store.transaction() as db:
        config = runtime.store.config(db)
        config["accounts"] = {
            name: {"provider": "codex", "max_active": 4, "auth_file": "/missing"}
            for name in ("a", "b")
        }
        config["profiles"]["default"] = {"provider": "codex", "accounts": ["a", "b"]}
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
        incident = runtime.accounts.hold(db, "account", "a", "auth")
        # Founder is pinned; the analyst can use b, despite a stale notification record.
        runtime.accounts._pin_role(db, runtime.store.role(db, founder), incident)
        runtime.accounts._notify_block(
            db, runtime.store.role(db, analyst), {"incident_id": incident, "until_at": None}
        )
    with _login(app) as client:
        snapshot = client.get("/api/snapshot").json()
        by_id = {r["employee_id"]: r for r in snapshot["readiness"]["rows"]}
        assert snapshot["readiness"]["sampled_at"] == 1000
        assert by_id[founder]["blockers"] == [
            {"incident_id": incident, "alternative_account_usable": False}
        ]
        assert by_id[analyst]["blockers"] == [
            {"incident_id": incident, "alternative_account_usable": True}
        ]
        listing = client.get("/api/incidents").json()
        assert listing["recent"] == []
        assert listing["open"][0]["blocked_roles"] == [
            {key: by_id[founder][key] for key in ("employee_id", "address", "identity")}
        ]
        original = client.get("/api/inbox").json()["messages"][0]
        assert original["regarding"] == {
            "kind": "incident",
            "id": incident,
            "status": "open",
            "resolved_at": None,
            "resolved_by": None,
        }
        now[0] = 1010
        payload = {"incident_id": incident, "operation_id": "clear"}
        result = _post(client, "/api/incidents/clear", payload)
        assert result.json() == {"status": "cleared", "incident_id": incident}
        now[0] = 1020

        def forbidden(*args, **kwargs):
            raise AssertionError("receipt replay must not clear again")

        with monkeypatch.context() as patch:
            patch.setattr(runtime.accounts, "clear", forbidden)
            assert _post(client, "/api/incidents/clear", payload).json() == result.json()
        assert (
            _post(client, "/api/incidents/clear", {**payload, "operation_id": "clear-again"}).json()
            == result.json()
        )
        listing = client.get("/api/incidents").json()
        assert listing["open"] == []
        assert listing["recent"][0]["resolved_at"] == 1010
        assert listing["recent"][0]["resolved_by"] == "owner"
        assert listing["recent"][0]["blocked_roles"] == []
        changed = client.get("/api/inbox").json()["messages"][0]
        assert changed.pop("regarding") == {
            "kind": "incident",
            "id": incident,
            "status": "resolved",
            "resolved_at": 1010,
            "resolved_by": "owner",
        }
        original.pop("regarding")
        assert changed == original

        second = runtime.accounts.pause(OWNER, "account", "b", "auth")["incident_id"]
        assert (
            _post(client, "/api/incidents/clear", {**payload, "incident_id": second}).status_code
            == 400
        )
        open_incidents = client.get("/api/incidents").json()["open"]
        assert [item["incident_id"] for item in open_incidents] == [second]
        assert open_incidents[0]["resolved_at"] is None
        assert open_incidents[0]["resolved_by"] is None


def test_incident_rows_carry_recovery_for_auth_and_none_for_config(tmp_path):
    runtime, _, _, app = _system(tmp_path)
    with runtime.store.transaction() as db:
        config = runtime.store.config(db)
        config["accounts"] = {"a": {"provider": "codex", "max_active": 4, "auth_file": "/x/a"}}
        config["profiles"]["default"] = {"provider": "codex", "accounts": ["a"]}
        db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
    auth = runtime.accounts.pause(OWNER, "account", "a", "auth", code="oauth_org_not_allowed")
    config_hold = runtime.accounts.pause(OWNER, "profile", "default", "config")
    with _login(app) as client:
        listed = client.get("/api/incidents").json()["open"]
        snapshot = client.get("/api/snapshot").json()["accounts"]["incidents"]
        for rows in (listed, snapshot):
            by_id = {row["incident_id"]: row for row in rows}
            row = by_id[auth["incident_id"]]
            assert row["code"] == "oauth_org_not_allowed" and row["repair"] == "organization"
            assert "organization" in row["guidance"]
            assert row["login_command"] == "firm login a --provider codex --auth-file /x/a"
            other = by_id[config_hold["incident_id"]]
            assert other["repair"] is None and other["code"] is None
            assert "guidance" not in other and "login_command" not in other
        # History keeps the cause, and an account since removed has no command to offer.
        runtime.accounts.clear(OWNER, auth["incident_id"])
        with runtime.store.transaction() as db:
            config = runtime.store.config(db)
            config["accounts"] = {"b": {"provider": "codex", "max_active": 4, "auth_file": "/x/b"}}
            config["profiles"]["default"]["accounts"] = ["b"]
            db.execute("UPDATE firm SET config_json=?", (json.dumps(config),))
        (resolved,) = [
            row for row in client.get("/api/incidents").json()["recent"]
            if row["incident_id"] == auth["incident_id"]
        ]
        assert resolved["resolved_by"] == "owner"
        assert (resolved["code"], resolved["repair"]) == ("oauth_org_not_allowed", "organization")
        assert "organization" in resolved["guidance"] and "login_command" not in resolved


def test_incident_clear_and_receipt_roll_back_together(tmp_path, monkeypatch):
    runtime, _, _, app = _system(tmp_path)
    incident = runtime.accounts.pause(OWNER, "profile", "default", "config")["incident_id"]
    clear = runtime.accounts.clear

    def fail_after_clear(*args):
        clear(*args)
        raise FirmError("injected clear failure")

    monkeypatch.setattr(runtime.accounts, "clear", fail_after_clear)
    payload = {"incident_id": incident, "operation_id": "clear"}
    with _login(app) as client:
        assert _post(client, "/api/incidents/clear", payload).status_code == 400
        with runtime.store.read() as db:
            assert runtime.store.operation_result(db, OWNER, "clear") is None
        assert client.get("/api/incidents").json()["open"][0]["resolved_by"] is None
        monkeypatch.setattr(runtime.accounts, "clear", clear)
        assert _post(client, "/api/incidents/clear", payload).status_code == 200
        with runtime.store.read() as db:
            assert runtime.store.operation_result(db, OWNER, "clear") == {
                "operation": "clear_incident",
                "result": {"status": "cleared", "incident_id": incident},
            }


def test_expired_incident_reads_are_effective_and_do_not_write(tmp_path):
    runtime, _, _, app = _system(tmp_path)
    runtime.store.clock = lambda: 1000.0
    incident = runtime.accounts.pause(OWNER, "profile", "default", "outage", 1010)["incident_id"]
    runtime.store.clock = lambda: 1020.0
    with runtime.store.read() as db:
        before = list(db.iterdump())
    with _login(app) as client:
        listing = client.get("/api/incidents?recent=1").json()
        assert listing == {
            "open": [],
            "recent": [
                {
                    "incident_id": incident,
                    "scope": "profile",
                    "dependency": "default",
                    "kind": "outage",
                    "created_at": 1000,
                    "until_at": 1010,
                    "resolved_at": 1010,
                    "resolved_by": "expired",
                    "code": None,
                    "repair": None,
                    "blocked_roles": [],
                }
            ],
        }
        assert client.get("/api/incidents?recent=0").json()["recent"] == []
        for path in ("/api/inbox", "/api/messages"):
            assert client.get(path).json()["messages"][0]["regarding"] == {
                "kind": "incident",
                "id": incident,
                "status": "resolved",
                "resolved_at": 1010,
                "resolved_by": "expired",
            }
    with runtime.store.read() as db:
        assert list(db.iterdump()) == before


@pytest.mark.parametrize("decided_by", ["owner", "runtime", None])
def test_console_request_notice_status_is_hydrated_at_read_time(tmp_path, decided_by):
    runtime, founder, _, app = _system(tmp_path)
    with runtime.store.transaction() as db:
        request = runtime.requests.ask_owner(
            db,
            {"employee_id": founder, "activation_id": None},
            "thing",
            "widget",
            "Build",
            "needs_owner",
        )
        notice = runtime.messaging.notice(
            db,
            [OWNER],
            "Request",
            subject="Request",
            regarding={"kind": "request", "id": request["request_id"]},
        )
    with _login(app) as client:
        pending_messages = client.get("/api/inbox").json()["messages"]
        assert [m["message_id"] for m in pending_messages] == [notice["message_id"]]
        pending = pending_messages[0]
        assert pending["regarding"] == {
            "kind": "request",
            "id": request["request_id"],
            "status": "pending",
            "resolved_at": None,
            "resolved_by": None,
        }
        with runtime.store.transaction() as db:
            runtime.requests.answer(
                db,
                [runtime.requests.pending(db, request["request_id"])],
                "granted",
                decided_by=decided_by,
            )
            decision_notices = db.execute(
                "SELECT message_id FROM messages WHERE message_id!=?", (notice["message_id"],)
            ).fetchall()
            assert len(decision_notices) == 1
            decision_notice_id = decision_notices[0]["message_id"]
        messages = client.get("/api/messages").json()["messages"]
        assert [m["message_id"] for m in messages] == [decision_notice_id, notice["message_id"]]
        assert all(m["regarding"]["status"] == "granted" for m in messages)
        assert all(m["regarding"]["resolved_by"] == decided_by for m in messages)
        assert all(m["regarding"]["resolved_at"] is not None for m in messages)
        assert client.get("/api/requests").json()["recent"][0]["decided_by"] == decided_by
    assert (
        "regarding"
        not in runtime.messaging.read(OWNER, notice["message_id"])["messages"][0]
    )


@pytest.mark.parametrize("kind", ["incident", "request"])
def test_console_missing_message_reference_preserves_id_with_unknown_status(tmp_path, kind):
    runtime, _, _, app = _system(tmp_path)
    with runtime.store.transaction() as db:
        notice = runtime.messaging.notice(
            db, [OWNER], "Missing reference", subject="Missing reference",
            regarding={"kind": kind, "id": "missing"},
        )
    with _login(app) as client:
        for path in ("/api/inbox", "/api/messages"):
            messages = client.get(path).json()["messages"]
            assert [m["message_id"] for m in messages] == [notice["message_id"]]
            assert messages[0]["regarding"] == {
                "kind": kind,
                "id": "missing",
                "status": None,
                "resolved_at": None,
                "resolved_by": None,
            }


def test_console_message_send_and_reply_replay_the_same_service_request(tmp_path):
    runtime, _, analyst, app = _system(tmp_path)
    with _login(app) as client:
        payload = {
            "operation_id": "op-send-1",
            "recipients": ["founder/analyst"],
            "subject": "Review the plan",
            "body": "Please review the draft.",
        }
        sent = _post(client, "/api/messages/send", payload)
        assert sent.status_code == 200, sent.text
        result = sent.json()
        replay = _post(client, "/api/messages/send", payload)
        assert replay.json() == result
        # The browser retries with the same key instead of polling for a receipt.
        assert client.get(
            "/api/messages/operation", params={"operation": "send", "operation_id": "op-send-1"}
        ).status_code == 404
        assert (
            runtime.messaging.read(analyst, result["message_id"])["messages"][0]["body"]
            == payload["body"]
        )
        with runtime.store.read() as db:
            assert (
                db.execute("SELECT COUNT(*) FROM messages WHERE author_id='owner'").fetchone()[0]
                == 1
            )

        reply_payload = {
            "operation_id": "op-reply-1",
            "message_id": result["message_id"],
            "body": "Reviewed and ready.",
        }
        reply = _post(client, "/api/messages/reply", reply_payload)
        assert reply.status_code == 200, reply.text
        assert _post(client, "/api/messages/reply", reply_payload).json() == reply.json()
        with runtime.store.read() as db:
            assert (
                db.execute("SELECT COUNT(*) FROM messages WHERE author_id='owner'").fetchone()[0]
                == 2
            )


def _pending_request(runtime, analyst):
    class DecisionKind:
        name = "console_test"

        def __init__(self, runtime):
            self.runtime = runtime

        def grant(self, row):
            with self.runtime.store.transaction() as db:
                self.runtime.requests.pending(db, row["request_id"])
                return {"answered": self.runtime.requests.answer(db, [row], "granted")}

        def deny(self, row, reason):
            with self.runtime.store.transaction() as db:
                self.runtime.requests.pending(db, row["request_id"])
                return {"answered": self.runtime.requests.answer(db, [row], "denied", reason)}

    runtime.requests.kinds["console_test"] = DecisionKind(runtime)
    with runtime.store.transaction() as db:
        runtime.requests.ask_owner(
            db,
            {"employee_id": analyst, "activation_id": None},
            "console_test",
            "example/resource",
            "review access",
            "needs_owner",
        )


def test_console_request_decisions_replay_recorded_state_and_reject_contradictions(tmp_path):
    runtime, _, analyst, app = _system(tmp_path)
    _pending_request(runtime, analyst)
    with _login(app) as client:
        listing = client.get("/api/requests")
        assert listing.status_code == 200
        request = listing.json()["pending"][0]
        assert request["request_id"] == "q1" and request["resource"] == "example/resource"
        payload = {"operation_id": "op-grant", "request_id": "q1", "action": "grant"}
        granted = _post(client, "/api/requests/decide", payload)
        assert granted.status_code == 200 and granted.json()["status"] == "granted"
        replay = _post(client, "/api/requests/decide", payload)
        assert replay.status_code == 200 and replay.json()["replayed"] is True
        denied = _post(
            client,
            "/api/requests/decide",
            {
                "operation_id": "op-deny",
                "request_id": "q1",
                "action": "deny",
                "reason": "No",
            },
        )
        assert denied.status_code == 409 and denied.json()["error"]["code"] == "already_decided"


def test_console_denial_normalizes_before_limit_validation_and_replay(tmp_path):
    runtime, _, analyst, app = _system(tmp_path)
    _pending_request(runtime, analyst)
    note = "🧭" * MAX_REASON
    payload = {
        "operation_id": "deny-normalized",
        "request_id": "q1",
        "action": "deny",
        "reason": "  " + note + "  ",
    }
    with _login(app) as client:
        response = _post(client, "/api/requests/decide", payload)
        assert response.status_code == 200, response.text
        assert runtime.requests.status(OWNER, "q1")["decision_note"] == note
        replay = _post(client, "/api/requests/decide", {**payload, "reason": note})
        assert replay.status_code == 200 and replay.json()["replayed"] is True


@pytest.mark.parametrize("reason", [None, True, [], " \n", "x" * (MAX_REASON + 1)])
def test_console_invalid_denial_is_input_error_without_a_decision(tmp_path, reason):
    runtime, _, analyst, app = _system(tmp_path)
    _pending_request(runtime, analyst)
    with _login(app) as client:
        response = _post(
            client,
            "/api/requests/decide",
            {
                "operation_id": "deny-invalid",
                "request_id": "q1",
                "action": "deny",
                "reason": reason,
            },
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "reason_required"
    assert runtime.requests.status(OWNER, "q1")["status"] == "pending"


@pytest.mark.parametrize("recorded_note", ["My reason", "A different decision"])
def test_console_reconciles_failed_denial_response_with_the_exact_note(
    tmp_path, monkeypatch, recorded_note
):
    runtime, _, analyst, app = _system(tmp_path)
    _pending_request(runtime, analyst)
    real_deny = runtime.requests.deny

    def interrupted_deny(actor, request_id, reason):
        real_deny(actor, request_id, recorded_note)
        raise OSError("decision response was interrupted")

    monkeypatch.setattr(runtime.requests, "deny", interrupted_deny)
    with _login(app) as client:
        response = _post(
            client,
            "/api/requests/decide",
            {
                "operation_id": "deny-interrupted",
                "request_id": "q1",
                "action": "deny",
                "reason": "  My reason  ",
            },
        )
    assert runtime.requests.status(OWNER, "q1")["decision_note"] == recorded_note
    if recorded_note == "My reason":
        assert response.status_code == 200 and response.json()["replayed"] is True
    else:
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "already_decided"


@pytest.mark.parametrize("action", ["send", "reply"])
def test_console_message_limit_counts_utf8_bytes_for_send_and_reply(tmp_path, action):
    runtime, _, analyst, app = _system(tmp_path)
    original = runtime.messaging.send(analyst, [OWNER], [], "A question", request_id="question")
    payload = {"recipients": ["founder/analyst"]} if action == "send" else {
        "message_id": original["message_id"]
    }
    body = "é" * (MAX_BODY_BYTES // 2)
    with _login(app) as client:
        allowed = _post(
            client, f"/api/messages/{action}",
            {**payload, "operation_id": "within-limit", "body": body},
        )
        assert allowed.status_code == 200, allowed.text
        refused = _post(
            client, f"/api/messages/{action}",
            {**payload, "operation_id": "over-limit", "body": body + "x"},
        )
        assert refused.status_code == 400
        assert refused.json()["error"]["code"] == "invalid_message"


def test_console_browses_bounded_files_as_attachments_without_starting_a_vm(tmp_path):
    from firm_sandbox import Config, Organization
    from firm_sandbox.file_server import FileServer

    runtime, _, _, _ = _system(tmp_path)
    root = tmp_path / "guest-tree"
    root.mkdir()
    firm_root = tmp_path / "sandbox-firm"
    (firm_root / "locks").mkdir(mode=0o700, parents=True)
    server = FileServer(
        Config(firm_root, firm_id="test"),
        local_runner(root),
        forwards=lambda port: [],
    )
    server._save(
        {
            "port": 445,
            "database_identity": None,
            "owner_password": "owner",
            "accounts": {},
            "roles": {},
            "addresses": {},
            "pending_archive": None,
        }
    )
    server.provision("r-analyst", Organization("founder/analyst"))
    work = server.workspace_path("r-analyst")
    (root / work / "weekly-planner.html").write_bytes(b"<h1>Week</h1>")

    class Box:
        file_server = server

    app = build_console_app(runtime, allowed_host=HOST, sandbox=Box())
    with _login(app) as client:
        roots = client.get("/api/files/roots").json()
        assert roots["available"] is True
        assert any(
            item["path"] == work and item["address"] == "founder/analyst" for item in roots["roots"]
        )
        listing = client.get("/api/files/list", params={"path": work}).json()
        assert listing["entries"][0]["name"] == "weekly-planner.html"
        response = client.get(
            "/api/files/read", params={"path": work, "name": "weekly-planner.html"}
        )
        assert response.content == b"<h1>Week</h1>"
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["content-disposition"].startswith("attachment;")
        preview = client.get(
            "/api/files/preview", params={"path": work, "name": "weekly-planner.html"}
        )
        assert preview.content == b"<h1>Week</h1>"
        assert preview.headers["content-type"] == "text/html; charset=utf-8"
        policy = preview.headers["content-security-policy"]
        assert "sandbox allow-scripts" in policy
        assert "connect-src 'none'" in policy and "form-action 'none'" in policy
        assert "frame-src 'none'" in policy
        assert "frame-ancestors http://127.0.0.1:8765" in policy
        assert client.get("/api/files/list", params={"path": "org/../shared"}).status_code == 400
        page_response = client.get("/")
        assert "frame-src http://127.0.0.1:8765/api/files/preview" in page_response.headers[
            "content-security-policy"
        ]


def test_a_refused_lock_directory_makes_the_file_routes_unavailable(tmp_path):
    """The directory owner's refusal is a named sandbox error, so a file route answers
    503 as for any refused file server call, never an unhandled 500."""
    from firm_sandbox import Config, Organization
    from firm_sandbox.file_server import FileServer
    from firm_sandbox.locking import lifecycle_locked

    runtime, _, _, _ = _system(tmp_path)
    root = tmp_path / "guest-tree"
    root.mkdir()
    firm_root = tmp_path / "sandbox-firm"
    (firm_root / "locks").mkdir(mode=0o700, parents=True)
    guest = local_runner(root)

    def controller(request):
        # The Linux VM's controller call holds the firm-wide lifecycle lock in locks/.
        with lifecycle_locked(firm_root / "locks"):
            return guest(request)

    server = FileServer(Config(firm_root, firm_id="test"), controller, forwards=lambda port: [])
    server._save({"port": 445, "database_identity": None, "owner_password": "owner",
                  "accounts": {}, "roles": {}, "addresses": {}, "pending_archive": None})
    server.provision("r-analyst", Organization("founder/analyst"))
    work = server.workspace_path("r-analyst")
    (firm_root / "locks").chmod(0o755)

    class Box:
        file_server = server

    app = build_console_app(runtime, allowed_host=HOST, sandbox=Box())
    try:
        with _login(app) as client:
            listing = client.get("/api/files/list", params={"path": work})
    finally:
        (firm_root / "locks").chmod(0o700)
    assert listing.status_code == 503
    assert listing.json()["error"]["code"] == "files_unavailable"


def _file_console(tmp_path):
    from firm_runtime.workspaces import sandbox_role_id
    from firm_sandbox import Config, Organization
    from firm_sandbox.file_server import FileServer

    runtime, founder, analyst, _ = _system(tmp_path)
    root = tmp_path / "guest-tree"
    root.mkdir()
    firm_root = tmp_path / "sandbox-firm"
    (firm_root / "locks").mkdir(mode=0o700, parents=True)
    server = FileServer(
        Config(firm_root, firm_id="test"), local_runner(root), forwards=lambda port: []
    )
    server._save(
        {
            "port": 445,
            "database_identity": None,
            "owner_password": "owner",
            "accounts": {},
            "roles": {},
            "addresses": {},
            "pending_archive": None,
        }
    )
    server.provision(sandbox_role_id(founder), Organization("founder"))
    server.provision(sandbox_role_id(analyst), Organization("founder/analyst"))

    class Box:
        file_server = server

    app = build_console_app(runtime, allowed_host=HOST, sandbox=Box())
    return runtime, founder, analyst, app, root, server


@pytest.mark.parametrize("extension", ["md", "markdown"])
def test_console_markdown_preview_renders_tables_without_active_html(tmp_path, extension):
    _, _, _, app, root, _ = _file_console(tmp_path)
    work = "org/founder/analyst/work"
    (root / work / f"report.{extension}").write_text(
        "# Report\n\n| Topic | Result |\n| --- | --- |\n| Safety | passed |\n\n"
        "<script>alert('bad')</script>\n\n<img src=x onerror=alert(1)>\n"
    )
    with _login(app) as client:
        response = client.get(
            "/api/files/preview", params={"path": work, "name": f"report.{extension}"}
        )
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["content-disposition"] == "inline"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-security-policy"] == (
        "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
        f"frame-ancestors {ORIGIN}"
    )
    page = response.text
    assert "<h1>Report</h1>" in page
    assert "<table>" in page and "<td>passed</td>" in page
    assert "<script>" not in page and "<img src=x" not in page
    assert "&lt;script&gt;" in page and "&lt;img src=x onerror=alert(1)&gt;" in page


def test_console_text_preview_escapes_markup_and_enforces_size_and_type(tmp_path):
    _, _, _, app, root, _ = _file_console(tmp_path)
    work = "org/founder/analyst/work"
    (root / work / "notes.txt").write_text("<script>bad()</script>\nA & B")
    (root / work / "too-big.md").write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    with _login(app) as client:
        response = client.get(
            "/api/files/preview", params={"path": work, "name": "notes.txt"}
        )
        missing = client.get(
            "/api/files/preview", params={"path": work, "name": "missing.md"}
        )
        oversized = client.get(
            "/api/files/preview", params={"path": work, "name": "too-big.md"}
        )
        unsupported = client.get(
            "/api/files/preview", params={"path": work, "name": "image.png"}
        )
    assert response.status_code == 200
    assert "<pre>&lt;script&gt;bad()&lt;/script&gt;\nA &amp; B</pre>" in response.text
    assert "<script>" not in response.text
    assert response.headers["content-security-policy"] == (
        "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
        f"frame-ancestors {ORIGIN}"
    )
    assert missing.status_code == 404
    assert oversized.status_code == 413
    assert unsupported.status_code == 415


def test_console_preview_frames_same_origin_and_head_checks_size_without_reading(
    tmp_path, monkeypatch
):
    _, _, _, app, root, server = _file_console(tmp_path)
    work = "org/founder/analyst/work"
    (root / work / "notes.md").write_text("# Notes")
    (root / work / "too-big.md").write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    (root / work / "folder.md").mkdir()
    with _login(app) as client:
        preview = client.get("/api/files/preview", params={"path": work, "name": "notes.md"})
        refused = client.get("/api/files/preview", params={"path": work, "name": "missing.md"})
        folder = client.get("/api/files/preview", params={"path": work, "name": "folder.md"})
        page = client.get("/")

        def unexpected_read(*args, **kwargs):
            raise AssertionError("a preview preflight must not transfer the file")

        monkeypatch.setattr(server, "browse_read", unexpected_read)
        heads = {
            name: client.head("/api/files/preview", params={"path": work, "name": name})
            for name in ("notes.md", "too-big.md", "missing.md", "folder.md", "image.png")
        }
        traversal = client.head(
            "/api/files/preview", params={"path": work, "name": "../notes.md"}
        )
    assert preview.status_code == 200
    assert preview.headers["x-frame-options"] == "SAMEORIGIN"
    assert refused.headers["x-frame-options"] == "DENY"
    assert folder.status_code == 415
    assert page.headers["x-frame-options"] == "DENY"
    assert heads["notes.md"].status_code == 200 and heads["notes.md"].content == b""
    assert heads["notes.md"].headers["x-frame-options"] == "SAMEORIGIN"
    assert heads["too-big.md"].status_code == 413
    assert heads["missing.md"].status_code == 404
    assert heads["folder.md"].status_code == 415
    assert heads["image.png"].status_code == 415
    assert traversal.status_code == 400


@pytest.mark.parametrize("archived", [False, True])
def test_nested_attachment_round_trip_uses_real_guest_validation(tmp_path, archived):
    from firm_runtime.workspaces import sandbox_role_id
    from firm_sandbox import Layout, Organization

    runtime, founder, analyst, app, root, server = _file_console(tmp_path)
    analyst_role = sandbox_role_id(analyst)
    if archived:
        server.retire_role(analyst_role)
        server.provision(
            "r-successor", Organization("founder/analyst"), replace_role_id=analyst_role
        )
    work = server.workspace_path(analyst_role)
    attachment = {"path": work + "/reports/drafts", "name": "nested.md"}
    drive = Layout.for_role(sandbox_role_id(founder)).drive
    sent = runtime.messaging.send(
        founder, [OWNER], [], "Nested report", subject="Nested", request_id="nested",
        attachments=[f"{drive}/{attachment['path']}/{attachment['name']}"],
    )
    with _login(app) as client:
        result = client.get("/api/results").json()["results"][0]
        assert result["message_id"] == sent["message_id"]
        assert {key: result[key] for key in ("path", "name")} == attachment
        # Materialize after send: references never require an existing file.
        directory = root / result["path"]
        directory.mkdir(parents=True)
        content = b"# Nested report\n\nDelivered through the guest boundary.\n"
        (directory / result["name"]).write_bytes(content)
        listing = client.get("/api/files/list", params={"path": result["path"]})
        assert listing.status_code == 200
        assert listing.json()["entries"][0]["name"] == result["name"]
        preview = client.get("/api/files/preview", params=attachment)
        assert preview.status_code == 200
        assert "<h1>Nested report</h1>" in preview.text
        download = client.get("/api/files/read", params=attachment)
        assert download.status_code == 200
        assert download.content == content
        assert download.headers["content-disposition"].startswith("attachment;")


def test_console_results_lists_owner_deliveries_by_message_then_attachment(tmp_path):
    from firm_runtime.workspaces import sandbox_role_id
    from firm_sandbox.models import Layout

    runtime, founder, analyst, app, _, _ = _file_console(tmp_path)
    drive = Layout.for_role(sandbox_role_id(analyst)).drive
    first = runtime.messaging.send(
        analyst, [OWNER], [], "First report", subject="First", request_id="first",
        attachments=[f"{drive}/shared/first.md"],
    )
    internal = runtime.messaging.send(
        analyst, [founder], [], "Internal report", request_id="internal",
        attachments=[f"{drive}/shared/private.md"],
    )
    latest = runtime.messaging.send(
        analyst, [OWNER], [], "Latest report", subject="Latest", request_id="latest",
        attachments=[f"{drive}/shared/second.md", f"{drive}/shared/third.txt"],
    )
    runtime.messaging.dismiss_exact(OWNER, [latest["message_id"]], request_id="done-latest")
    with _login(app) as client:
        page = client.get("/api/results").json()
        latest_message = next(
            item for item in client.get("/api/inbox?view=all").json()["messages"]
            if item["message_id"] == latest["message_id"]
        )
        one = client.get("/api/results?limit=1").json()
        two = client.get("/api/results?limit=2").json()
        max_page = client.get("/api/results?limit=200").json()
    assert isinstance(page["sampled_at"], (int, float))
    assert page["truncated"] is False
    assert max_page["results"] == page["results"]
    assert [item["name"] for item in page["results"]] == [
        "second.md", "third.txt", "first.md"
    ]
    assert [item["message_id"] for item in page["results"]] == [
        latest["message_id"], latest["message_id"], first["message_id"]
    ]
    assert all(item["message_id"] != internal["message_id"] for item in page["results"])
    assert all(item["path"] == "shared" for item in page["results"])
    assert page["results"][0] == {
        "path": "shared",
        "name": "second.md",
        "message_id": latest["message_id"],
        "conversation_id": latest["conversation_id"],
        "subject": "Latest",
        "author": latest_message["author"],
        "created_at": latest_message["created_at"],
        "reply_audience": latest_message["reply_audience"],
    }
    assert [item["name"] for item in one["results"]] == ["second.md"]
    assert one["truncated"] is True
    assert [item["name"] for item in two["results"]] == ["second.md", "third.txt"]
    assert two["truncated"] is True


def test_console_owner_replies_with_reattachment_and_replays_receipt(tmp_path):
    from firm_runtime.workspaces import sandbox_role_id
    from firm_sandbox.models import Layout

    runtime, _, analyst, app, _, _ = _file_console(tmp_path)
    drive = Layout.for_role(sandbox_role_id(analyst)).drive
    source = runtime.messaging.send(
        analyst, [OWNER], [], "Please review", request_id="source",
        attachments=[f"{drive}/shared/draft.md"],
    )
    attachment = {"path": "shared", "name": "draft.md"}
    payload = {
        "operation_id": "reply-with-file", "message_id": source["message_id"],
        "body": "Please revise this draft.", "attachments": [attachment],
    }
    with _login(app) as client:
        sent_new = _post(
            client, "/api/messages/send",
            {
                "operation_id": "send-with-file", "recipients": ["founder/analyst"],
                "body": "Here is a separate file.", "attachments": [attachment],
            },
        )
        assert sent_new.status_code == 200, sent_new.text
        sent = _post(client, "/api/messages/reply", payload)
        assert sent.status_code == 200, sent.text
        assert _post(client, "/api/messages/reply", payload).json() == sent.json()
        assert _post(
            client, "/api/messages/reply", {**payload, "attachments": []}
        ).status_code == 400
        inbox = client.get("/api/inbox?view=done").json()["messages"]
        assert inbox[0]["message_id"] == source["message_id"]
        assert inbox[0]["owner_delivery"]["disposition"] == "dismissed"
        conversation = client.get("/api/messages").json()["messages"]
        new_message = next(
            item for item in conversation if item["message_id"] == sent_new.json()["message_id"]
        )
        assert new_message["attachments"] == [attachment]
        reply = next(
            item for item in conversation if item["message_id"] == sent.json()["message_id"]
        )
        assert reply["attachments"] == [attachment]
        assert reply["reply_to"] == source["message_id"]
        assert [item["message_id"] for item in client.get("/api/results").json()["results"]] == [
            source["message_id"]
        ]


@pytest.mark.parametrize(
    "attachment",
    [
        {"path": "org/../shared", "name": "draft.md"},
        {"path": "shared", "name": "../draft.md"},
        {"path": "outside", "name": "draft.md"},
        {"path": "shared", "name": "draft.md", "extra": "bad"},
    ],
)
def test_console_owner_refuses_invalid_attachment_references(tmp_path, attachment):
    runtime, _, _, app, _, _ = _file_console(tmp_path)
    with _login(app) as client:
        response = _post(
            client, "/api/messages/send",
            {
                "operation_id": "bad-file", "recipients": ["founder/analyst"],
                "body": "Review this", "attachments": [attachment],
            },
        )
    assert response.status_code == 400
    with runtime.store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_console_owner_attachment_count_is_bounded(tmp_path):
    runtime, _, _, app, _, _ = _file_console(tmp_path)
    with _login(app) as client:
        response = _post(
            client, "/api/messages/send",
            {
                "operation_id": "too-many-files", "recipients": ["founder/analyst"],
                "body": "Review these", "attachments": [
                    {"path": "shared", "name": f"file-{index}.md"} for index in range(11)
                ],
            },
        )
    assert response.status_code == 400
    with runtime.store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_console_file_browser_reports_stopped_vm_without_booting_it(tmp_path):
    runtime, _, _, _ = _system(tmp_path)

    class Files:
        def require_ready(self):
            raise SandboxUnavailable("VM is stopped")

    class Box:
        file_server = Files()

    app = build_console_app(runtime, allowed_host=HOST, sandbox=Box())
    with _login(app) as client:
        response = client.get("/api/files/roots")
        assert response.json() == {"available": False, "roots": [], "reason": "VM is stopped"}


def test_only_a_refused_path_is_the_requests_fault(tmp_path):
    """A busy or unsafe file server is unavailable (503); a refused path is a 400."""
    runtime, _, _, _ = _system(tmp_path)
    failures = []

    class Files:
        def browse_list(self, path):
            raise failures[-1]

    class Box:
        file_server = Files()

    app = build_console_app(runtime, allowed_host=HOST, sandbox=Box())
    with _login(app) as client:
        for failure, status in (
            (RequestRefused("Invalid file browser path", code=INVALID_PATH), 400),
            (RequestRefused("The firm is busy with a lifecycle operation; try again"), 503),
            (SandboxUnavailable("files-mac connection is unavailable"), 503),
        ):
            failures.append(failure)
            assert client.get("/api/files/list", params={"path": "x"}).status_code == status


def test_waiting_file_requests_do_not_starve_snapshot_control_or_session(tmp_path):
    import threading

    runtime, _, _, _ = _system(tmp_path)
    release = threading.Event()
    entered = threading.Semaphore(0)

    class Files:
        def browse_list(self, path):
            # A guest that does not answer, or a lifecycle lock held by a graceful stop.
            entered.release()
            release.wait(30)
            return {"entries": [], "truncated": False}

    class Box:
        file_server = Files()

    class Control:
        def stop(self, force=False):
            return {"status": "stopping", "force": force}

    app = build_console_app(runtime, allowed_host=HOST, sandbox=Box(), control=Control())
    with _login(app) as client:
        waiting = [
            threading.Thread(target=client.get, args=("/api/files/list",), daemon=True)
            for _ in range(4)
        ]
        try:
            for thread in waiting:
                thread.start()
            assert entered.acquire(timeout=10) and entered.acquire(timeout=10)
            answers = {}

            def probe():
                answers["snapshot"] = client.get("/api/snapshot").status_code
                answers["control"] = client.get("/api/control/status").status_code
                answers["session"] = client.get("/api/session").status_code
                answers["stop"] = _post(
                    client, "/api/control/stop", {"operation_id": "op-stop"}
                ).status_code

            prober = threading.Thread(target=probe, daemon=True)
            prober.start()
            prober.join(10)
            assert answers == {"snapshot": 200, "control": 200, "session": 200, "stop": 200}
        finally:
            release.set()
            for thread in waiting:
                thread.join(10)


def test_console_pages_all_firm_messages_without_claiming_mail(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    colleague = runtime.messaging.send(
        founder, [analyst], [], "Colleague note", request_id="colleague",
    )
    first = runtime.messaging.send(analyst, [OWNER], [], "First owner update", request_id="owner-1")
    second = runtime.messaging.send(
        analyst, [OWNER], [], "Second owner update", request_id="owner-2",
    )
    outgoing = runtime.owner.send_mail(
        OWNER, [founder, analyst], "Owner to both roles", request_id="owner-3",
    )
    with runtime.store.read() as db:
        before = list(db.iterdump())
    client = _login(app)
    with client:
        page = client.get("/api/messages?limit=2").json()
        assert [m["message_id"] for m in page["messages"]] == [
            outgoing["message_id"],
            second["message_id"],
        ]
        assert {r["employee_id"] for r in page["messages"][0]["recipients"]} == {founder, analyst}
        older = client.get(f"/api/messages?limit=2&before={page['next_cursor']}").json()
        assert [m["message_id"] for m in older["messages"]] == [
            first["message_id"],
            colleague["message_id"],
        ]
        assert older["next_cursor"] is None
        note = older["messages"][1]
        assert note["body"] == "Colleague note"
        assert note["author"]["address"] == "founder"
        assert note["recipients"][0]["address"] == "founder/analyst"
        assert client.get("/api/messages?before=1").json()["messages"] == []
    with runtime.store.read() as db:
        assert list(db.iterdump()) == before


def test_console_action_selection_uses_actual_reply_audience_and_shared_validation(tmp_path):
    runtime, founder, analyst, app = _system(tmp_path)
    source = runtime.owner.send_mail(
        OWNER, [founder, "missing"], "Intended group", request_id="source",
    )
    group = runtime.owner.send_mail(OWNER, [founder, analyst], "Actual group", request_id="group")
    with runtime.store.transaction() as db:
        db.execute("UPDATE roles SET employment='retired' WHERE employee_id=?", (analyst,))
    with _login(app) as client:
        messages = {m["message_id"]: m for m in client.get("/api/messages").json()["messages"]}
        assert {p["employee_id"] for p in messages[source["message_id"]]["reply_audience"]} == {
            OWNER, founder,
        }
        assert {p["employee_id"] for p in messages[group["message_id"]]["reply_audience"]} == {
            OWNER, founder, analyst,
        }
        payload = {"message_id": group["message_id"], "body": "Founder act",
                   "action_recipients": [founder], "operation_id": "targeted-reply"}
        result = _post(client, "/api/messages/reply", payload)
        assert result.status_code == 200, result.text
        assert result.json()["queued"][0]["action_required"] is True
        assert _post(client, "/api/messages/reply", payload).json() == result.json()
        refused = _post(client, "/api/messages/reply", {
            **payload, "operation_id": "outside", "action_recipients": ["missing"],
        })
        assert refused.status_code == 400
        direct = _post(client, "/api/messages/send", {
            "recipients": [founder], "body": "FYI", "action_recipients": [],
            "operation_id": "direct-fyi",
        })
        assert direct.status_code == 200
        assert direct.json()["queued"][0]["action_required"] is False
