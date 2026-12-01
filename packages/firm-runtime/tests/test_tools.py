import pytest
from runtime_test_support import make_runtime

from firm_runtime.errors import FirmError
from firm_runtime.runtime import Runtime
from firm_runtime.store import Store


def test_retirement_revokes_all_live_role_tools_and_preserves_old_identity(tmp_path):
    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3"))
    founder = runtime.lifecycle.initialize(
        "test",
        "Build",
        {
            "max_active": 2,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {"default": {}},
        },
    )["founder"]["employee_id"]
    analyst = runtime.lifecycle.hire(founder, "analyst", "Do work", "default", request_id="hire")
    runtime.start()
    invocations = [runtime.admit(), runtime.admit()]
    for invocation in invocations:
        runtime.mark_started(invocation.activation_id)
    invocation = next(i for i in invocations if i.employee_id == analyst["employee_id"])
    facade = runtime.tools(invocation.token)
    assert facade.get_role(role=founder)["role"]["employee_id"] == founder
    context_message = runtime.messaging.send(
        analyst["employee_id"], [founder], [], "Context lookup", request_id="context-mail",
    )
    with pytest.raises(FirmError, match="summary unavailable"):
        facade.read(context_message["message_id"], summarize=True)
    runtime.lifecycle.fire(founder, analyst["employee_id"], reason="Reorganize", request_id="fire")
    with pytest.raises(FirmError, match="expired"):
        facade.peek()
    with pytest.raises(FirmError, match="expired"):
        facade.send([founder], [], "forged after retirement")
    replacement = runtime.lifecycle.hire(founder, "analyst", "Rework", "default", request_id="new")
    assert replacement["employee_id"] != analyst["employee_id"]
    with pytest.raises(FirmError, match="expired"):
        facade.handoff("Old analyst notes", "continue", "old-handoff")


def test_recovery_tokens_cannot_cross_employees_or_replay_a_completed_recovery(tmp_path):
    runtime = make_runtime(
        tmp_path,
        {"max_active": 3, "staffing": False, "founder_profile": "d", "profiles": {"d": {}}},
        mandate="Build",
    )
    first = runtime.lifecycle.hire("founder", "first", "First", request_id="first")
    second = runtime.lifecycle.hire("founder", "second", "Second", request_id="second")
    with runtime.store.transaction() as db:
        db.execute("UPDATE roles SET hold_reason='attempts_exhausted' WHERE employee_id!='founder'")
        first_token = runtime.store.role(db, first["employee_id"])["recovery_episode"]
        second_token = runtime.store.role(db, second["employee_id"])["recovery_episode"]
    assert first_token != second_token
    with pytest.raises(FirmError, match="stale recovery"):
        runtime.retry("founder", second["employee_id"], first_token, "cross-employee")
    with pytest.raises(FirmError, match="current direct manager"):
        runtime.retry(first["employee_id"], second["employee_id"], second_token, "unauthorized")
    retried = runtime.retry("founder", first["employee_id"], first_token, "retry-first")
    assert retried["recovery_episode"] != first_token
    assert runtime.retry("founder", first["employee_id"], first_token, "retry-first") == retried
    with runtime.store.transaction() as db:
        db.execute(
            "UPDATE roles SET hold_reason='attempts_exhausted' WHERE employee_id=?",
            (first["employee_id"],),
        )
        assert runtime.store.role(db, second["employee_id"])["recovery_episode"] == second_token
    with pytest.raises(FirmError, match="stale recovery"):
        runtime.retry("founder", first["employee_id"], first_token, "old-recovery-new-request")


def test_role_facing_tools_require_role_addresses_and_reject_employee_ids(tmp_path):
    import asyncio

    from runtime_test_support import MCP_ALLOWED, mcp_session

    from firm_runtime.mcp_http import build_http_app
    from firm_runtime.role_output import render_tool_result

    runtime = make_runtime(
        tmp_path,
        {"max_active": 4, "staffing": False, "founder_profile": "d", "profiles": {"d": {}}},
        mandate="Build",
        start=True,
    )
    founder = runtime.admit()
    runtime.mark_started(founder.activation_id)
    tools = runtime.tools(founder.token)

    designer = tools.hire("designer", "Design product.", "hire-designer", temporary_periods=1)
    builder = tools.hire("builder", "Build product.", "hire-builder", temporary_periods=1)
    reviewer = tools.hire("reviewer", "Review product.", "hire-reviewer")
    outside = tools.hire("outside", "Outside thread.", "hire-outside")

    sent = tools.send(
        action=[designer["address"]],
        fyi=[builder["address"], "owner"],
        body="Initial ask",
        subject="Spec",
    )
    assert {r["employee_id"] for r in sent["queued"]} == {
        designer["employee_id"],
        builder["employee_id"],
        "owner",
    }
    replied = tools.reply(sent["message_id"], action=[designer["address"]], body="Follow up")
    assert {r["employee_id"]: r["action_required"] for r in replied["queued"]} == {
        designer["employee_id"]: True,
        builder["employee_id"]: False,
        "owner": False,
    }
    introduced = tools.introduce(
        sent["message_id"],
        add=[reviewer["address"]],
        action=[reviewer["address"]],
        body="Please review",
    )
    assert {r["employee_id"] for r in introduced["queued"]} == {
        designer["employee_id"],
        builder["employee_id"],
        reviewer["employee_id"],
        "owner",
    }

    assert (
        tools.get_role(role=designer["address"])["role"]["employee_id"]
        == designer["employee_id"]
    )
    assert (
        tools.org_tree(root=designer["address"])["root"]["employee_id"]
        == designer["employee_id"]
    )

    renewed = tools.renew_temporary(role=designer["address"], periods=2, request_id="renew-d")
    assert renewed["remaining_periods"] == 3
    assert "founder/designer" in render_tool_result("renew_temporary", renewed)

    promoted = tools.promote(role=designer["address"], request_id="promote-d")
    assert promoted["kind"] == "durable"
    assert "founder/designer" in render_tool_result("promote", promoted)

    revised = tools.revise_mandate(
        role=designer["address"],
        expected_revision=0,
        mandate="Own visual design.",
        request_id="revise-d",
    )
    assert revised["mandate"]["revision"] == 1

    with runtime.store.transaction() as db:
        db.execute(
            "UPDATE roles SET hold_reason='attempts_exhausted' WHERE employee_id=?",
            (designer["employee_id"],),
        )
        episode = runtime.store.role(db, designer["employee_id"])["recovery_episode"]
    retried = tools.retry(role=designer["address"], episode=episode, request_id="retry-d")
    assert retried["status"] == "queued"
    assert "founder/designer" in render_tool_result("retry", retried)

    # Employee IDs must not resolve on any role-facing tool.
    bounced = tools.send(action=[builder["employee_id"]], fyi=[], body="By ID")
    assert bounced["queued"] == []
    assert bounced["failed"][0]["reference"] == builder["employee_id"]
    with pytest.raises(FirmError, match="recipient"):
        tools.reply(sent["message_id"], action=[builder["employee_id"]], body="By ID")
    with pytest.raises(FirmError, match="unknown or retired"):
        tools.introduce(
            sent["message_id"], add=[outside["employee_id"]], action=[], body="By ID"
        )
    with pytest.raises(FirmError, match="recipient"):
        tools.introduce(
            sent["message_id"],
            add=[outside["address"]],
            action=[builder["employee_id"]],
            body="Action by ID",
        )
    with pytest.raises(FirmError, match="unknown current role address"):
        tools.get_role(role=builder["employee_id"])
    with pytest.raises(FirmError, match="unknown or retired"):
        tools.org_tree(root=builder["employee_id"])
    with pytest.raises(FirmError, match="unknown current role address"):
        tools.renew_temporary(role=builder["employee_id"], periods=1, request_id="bad-renew")
    with pytest.raises(FirmError, match="unknown current role address"):
        tools.promote(role=builder["employee_id"], request_id="bad-promote")
    with pytest.raises(FirmError, match="unknown current role address"):
        tools.revise_mandate(
            role=builder["employee_id"], expected_revision=0, mandate="No", request_id="bad-revise"
        )
    with runtime.store.transaction() as db:
        db.execute(
            "UPDATE roles SET hold_reason='attempts_exhausted' WHERE employee_id=?",
            (builder["employee_id"],),
        )
        builder_episode = runtime.store.role(db, builder["employee_id"])["recovery_episode"]
    with pytest.raises(FirmError, match="unknown current role address"):
        tools.retry(role=builder["employee_id"], episode=builder_episode, request_id="bad-retry")
    with pytest.raises(FirmError, match="unknown current role address"):
        tools.fire(role=builder["employee_id"], reason="By ID", request_id="bad-fire")

    # Old parameter names are rejected by MCP input validation (no compatibility aliases).
    async def check_mcp():
        app = build_http_app(runtime, **MCP_ALLOWED)
        async with app.router.lifespan_context(app), mcp_session(app, founder.token) as session:
            for tool_name, bad_args in (
                ("send", {"to_action": [builder["address"]], "to_fyi": [], "body": "Legacy"}),
                (
                    "renew_temporary",
                    {"employee": builder["address"], "periods": 1, "request_id": "m1"},
                ),
                ("promote", {"employee": builder["address"], "request_id": "m2"}),
                (
                    "revise_mandate",
                    {
                        "employee": builder["address"],
                        "expected_revision": 0,
                        "mandate": "Legacy",
                        "request_id": "m3",
                    },
                ),
                (
                    "retry",
                    {
                        "employee": builder["address"],
                        "episode": builder_episode,
                        "request_id": "m4",
                    },
                ),
                ("fire", {"employee": builder["address"], "reason": "Legacy", "request_id": "m5"}),
            ):
                rejected = await session.call_tool(tool_name, bad_args)
                assert rejected.isError

    asyncio.run(asyncio.wait_for(check_mcp(), timeout=20))

    fired = tools.fire(role=designer["address"], reason="Done", request_id="fire-d")
    assert fired["status"] == "retired"
    replayed = tools.fire(role=designer["address"], reason="Done", request_id="fire-d")
    assert {k: v for k, v in replayed.items() if k != "mail_waiting"} == {
        k: v for k, v in fired.items() if k != "mail_waiting"
    }


def test_reused_address_in_thread_resolves_action_to_live_role(tmp_path):
    runtime = make_runtime(
        tmp_path,
        {"max_active": 3, "staffing": False, "founder_profile": "d", "profiles": {"d": {}}},
        mandate="Build",
        start=True,
    )
    founder = runtime.admit()
    runtime.mark_started(founder.activation_id)
    tools = runtime.tools(founder.token)

    first = tools.hire("designer", "Design v1.", "hire-1")
    starter = tools.send(action=[first["address"]], fyi=[], body="Kickoff", subject="Design")
    tools.fire(role=first["address"], reason="Replaced", request_id="fire-1")
    second = tools.hire("designer", "Design v2.", "hire-2")

    expanded = tools.introduce(
        starter["message_id"],
        add=[second["address"]],
        action=[second["address"]],
        body="Taking over",
    )
    follow_up = tools.reply(expanded["message_id"], action=[second["address"]], body="Status?")
    statuses = {
        r["employee_id"]: (r["status"], r.get("action_required"))
        for r in follow_up["queued"] + follow_up["failed"]
    }
    assert statuses == {
        second["employee_id"]: ("queued", True),
        first["employee_id"]: ("failed", None),
    }
