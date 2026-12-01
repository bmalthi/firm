import asyncio
import json
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from firm_runtime import mcp_server
from firm_runtime.mcp_server import build_server
from firm_runtime.runtime import Runtime
from firm_runtime.store import OWNER, Store
from firm_sandbox import Config
from firm_sandbox.file_server import FileServer


def _refused_store(database, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["firm-role-tools", str(database)])
    monkeypatch.setenv("FIRM_ACTIVATION_TOKEN", "synthetic-token")
    monkeypatch.setattr(
        mcp_server,
        "Runtime",
        lambda _store: (_ for _ in ()).throw(AssertionError("unsafe store was opened")),
    )
    try:
        mcp_server.main()
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("unsafe directory was accepted")
    assert "owner-controlled" in capsys.readouterr().err
    assert not database.exists()


def test_stdio_server_refuses_a_redirected_durable_directory_before_writing(
    tmp_path, monkeypatch, capsys
):
    database = tmp_path / "firm" / "durable" / "firm.sqlite3"
    database.parent.parent.mkdir(mode=0o700)
    (tmp_path / "external").mkdir(mode=0o700)
    database.parent.symlink_to(tmp_path / "external")
    _refused_store(database, monkeypatch, capsys)
    assert not any((tmp_path / "external").iterdir())


def test_stdio_server_checks_a_standalone_database_directory_like_store(
    tmp_path, monkeypatch, capsys
):
    # Outside durable/, the database's own directory is the firm root.
    standalone = tmp_path / "standalone"
    standalone.mkdir()
    standalone.chmod(0o777)
    _refused_store(standalone / "firm.sqlite3", monkeypatch, capsys)


def test_mcp_stdio_authentication_and_real_tool_call(tmp_path):
    runtime = Runtime(Store(tmp_path / "durable" / "firm.sqlite3"))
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
            "send": {"to_action", "to_fyi", "body", "subject", "attachments"},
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
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-c",
                "from firm_runtime.mcp_server import main; main()",
                str(runtime.store.path),
            ],
            env={**os.environ, "FIRM_ACTIVATION_TOKEN": invocation.token},
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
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
            assert "founder/tester (e1)" in hired.content[0].text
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
            runtime.finish(invocation.activation_id)
            expired = await session.call_tool("peek", {})
            assert expired.isError
            assert "expired" in json.dumps(expired.model_dump())

    asyncio.run(asyncio.wait_for(check(), timeout=20))
