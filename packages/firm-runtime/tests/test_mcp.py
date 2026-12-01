import asyncio
import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from runtime_test_support import MCP_ALLOWED, mcp_session

from firm_runtime.mcp_http import build_http_app
from firm_runtime.mcp_server import build_server
from firm_runtime.runtime import Runtime
from firm_runtime.store import OWNER, Store
from firm_sandbox import Config
from firm_sandbox.file_server import FileServer
from firm_sandbox.firm_paths import FirmDirectory


def test_mcp_authentication_and_real_tool_call(tmp_path):
    runtime = Runtime(Store(FirmDirectory(tmp_path)))
    founder = runtime.lifecycle.initialize(
        "test",
        "Build",
        {
            "max_active": 1,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {"default": {}},
        },
    )["founder"]["employee_id"]
    # A file server with no roles yet browses only the shared deliverables, and checking an
    # owner attachment never reaches the guest.
    runtime.messaging.files = FileServer(
        Config(tmp_path / "sandbox"), lambda request: pytest.fail(f"guest call: {request}")
    )
    mail = runtime.owner.send_mail(
        OWNER, [founder], "Real MCP envelope", request_id="mail",
        attachments=[{"path": "shared/reports", "name": "findings.md"}],
    )
    runtime.start()
    invocation = runtime.admit()
    runtime.mark_started(invocation.activation_id)

    async def check():
        server = build_server(runtime, invocation.token)
        definitions = await server.list_tools()
        assert {
            "send",
            "reply",
            "introduce",
            "peek",
            "read",
            "dismiss",
            "clear",
            "handoff",
            "hire",
            "retry",
            "get_role",
            "find_roles",
            "org_tree",
        } <= {t.name for t in definitions}
        for tool in definitions:
            assert not {"actor_id", "token", "sender", "owner"} & set(
                tool.inputSchema.get("properties", {})
            )
        by_name = {tool.name: tool for tool in definitions}
        mail_names = {"send", "reply", "introduce", "peek", "read", "dismiss", "clear"}
        assert not {"claim", "messages", "context"} & by_name.keys()
        expected = {
            "send": {"action", "fyi", "body", "subject", "attachments"},
            "reply": {"message_id", "action", "body", "attachments"},
            "introduce": {"message_id", "add", "action", "summarize", "body"},
            "peek": set(),
            "read": {"message_id", "summarize"},
            "dismiss": {"message_id"},
            "clear": {"message_id"},
        }
        for name in mail_names:
            assert set(by_name[name].inputSchema["properties"]) == expected[name]
            assert by_name[name].annotations.readOnlyHint == (name == "peek")
            assert "request_id" not in by_name[name].inputSchema["properties"]
        assert by_name["clear"].inputSchema["required"] == ["message_id"]
        for name in ("read", "introduce"):
            assert "summarize" not in by_name[name].inputSchema["required"]
            assert by_name[name].inputSchema["properties"]["summarize"]["default"] is False
        assert by_name["clear"].annotations.idempotentHint is True
        hiring_schema = by_name["hire"].inputSchema
        assert set(hiring_schema["properties"]) == {
            "slug",
            "mandate",
            "request_id",
            "temporary_periods",
        }
        assert hiring_schema["additionalProperties"] is False
        for name in ("send", "reply", "introduce"):
            assert "wake" not in by_name[name].inputSchema["properties"]
            assert "request_id" not in by_name[name].inputSchema["properties"]
        for name in ("send", "reply"):
            attachment_schema = by_name[name].inputSchema["properties"]["attachments"]
            variants = attachment_schema.get("anyOf", [attachment_schema])
            assert any(variant.get("maxItems") == 10 for variant in variants)
        subject_schema = by_name["send"].inputSchema["properties"]["subject"]
        variants = subject_schema.get("anyOf", [subject_schema])
        assert any(variant.get("maxLength") == 80 for variant in variants)
        assert by_name["find_roles"].annotations.readOnlyHint is True
        assert by_name["org_tree"].annotations.readOnlyHint is True
        app = build_http_app(runtime, **MCP_ALLOWED)
        async with app.router.lifespan_context(app), mcp_session(app, invocation.token) as session:
            rejected = await session.call_tool(
                "hire",
                {
                    "slug": "tester",
                    "mandate": "Test",
                    "request_id": "hire-tester",
                    "execution_profile": "untrusted-choice",
                },
            )
            assert rejected.isError
            with runtime.store.read() as db:
                assert db.execute("SELECT COUNT(*) FROM roles").fetchone()[0] == 1
            hired = await session.call_tool(
                "hire",
                {
                    "slug": "tester",
                    "mandate": "Test",
                    "request_id": "hire-tester",
                },
            )
            assert not hired.isError
            assert "Hired founder/tester." in hired.content[0].text
            assert "(e1)" not in hired.content[0].text
            assert "No kickoff message is needed" in hired.content[0].text
            assert "execution_profile" not in hired.content[0].text
            result = await session.call_tool(
                "read", {"message_id": mail["message_id"]}
            )
            assert not result.isError
            assert result.structuredContent is None
            assert len(result.content) == 1
            assert "Reading unread messages through" in result.content[0].text
            assert "Real MCP envelope" in json.dumps(result.model_dump())
            assert "Attachments (relative to your drive; prepend its path to open):" in (
                result.content[0].text
            )
            assert "shared/reports/findings.md" in result.content[0].text
            cleared = await session.call_tool("clear", {"message_id": mail["message_id"]})
            assert not cleared.isError
            assert cleared.content[0].text == f"Nothing unread through {mail['message_id']}."
            directory = await session.call_tool("org_tree", {"depth": 0})
            assert not directory.isError
            assert founder in directory.content[0].text
        # HTTP refuses a finished activation's bearer before any tool runs
        # (test_mcp_http.py); the tool itself also refuses it.
        runtime.finish(invocation.activation_id)
        with pytest.raises(ToolError, match="expired"):
            await server.call_tool("peek", {})

    asyncio.run(asyncio.wait_for(check(), timeout=20))


def test_role_and_recipient_tools_pin_unified_schema_and_descriptions(tmp_path, marked_prompts):
    from firm_runtime.tool_catalog import TOOL_DESCRIPTIONS

    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3"))
    runtime.lifecycle.initialize(
        "test",
        "Build",
        {
            "max_active": 1,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {"default": {}},
        },
    )
    runtime.start()
    invocation = runtime.admit()
    runtime.mark_started(invocation.activation_id)

    async def inspect():
        server = build_server(runtime, invocation.token)
        return await server.list_tools()

    definitions = asyncio.run(asyncio.wait_for(inspect(), timeout=20))
    by_name = {tool.name: tool for tool in definitions}

    for tool in definitions:
        props = set(tool.inputSchema.get("properties", {}))
        assert not {"employee", "employee_id", "to_action", "to_fyi"} & props

    single_role_tools = (
        "get_role", "renew_temporary", "promote", "revise_mandate", "fire", "retry",
    )
    for name in single_role_tools:
        schema = by_name[name].inputSchema
        assert "role" in schema["properties"]
        assert "role" in schema["required"]
        assert schema["additionalProperties"] is False

    assert {"action", "fyi"} <= set(by_name["send"].inputSchema["required"])
    assert "action" in by_name["reply"].inputSchema["required"]
    assert {"add", "action"} <= set(by_name["introduce"].inputSchema["required"])
    assert "root" in by_name["org_tree"].inputSchema["properties"]
    assert "slug" in by_name["hire"].inputSchema["properties"]

    all_descriptions = "\n".join(TOOL_DESCRIPTIONS.values())
    for legacy in ("to_action", "to_fyi", "employee ID", "employee identity"):
        assert legacy not in all_descriptions

    for name in ("renew_temporary", "promote", "revise_mandate", "fire", "retry"):
        assert "role" in marked_prompts.identifiers(TOOL_DESCRIPTIONS[name])
    assert {"action", "fyi"} <= marked_prompts.identifiers(TOOL_DESCRIPTIONS["send"])
    assert "action" in marked_prompts.identifiers(TOOL_DESCRIPTIONS["reply"])
    assert {"add", "action"} <= marked_prompts.identifiers(TOOL_DESCRIPTIONS["introduce"])
    assert "root" in marked_prompts.identifiers(TOOL_DESCRIPTIONS["org_tree"])
    assert "slug" in marked_prompts.identifiers(TOOL_DESCRIPTIONS["hire"])
