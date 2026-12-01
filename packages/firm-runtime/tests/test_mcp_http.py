import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from runtime_test_support import (
    MCP_ALLOWED,
    MCP_BASE_URL,
    make_runtime,
    mcp_session,
    summary_snapshot,
)

from firm_runtime.mcp_http import build_http_app
from firm_runtime.runtime import Runtime
from firm_runtime.store import OWNER, Store


def _runtime(tmp_path):
    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3"))
    founder = runtime.lifecycle.initialize(
        "test",
        "Build useful things.",
        {
            "max_active": 2,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {"default": {}},
        },
    )["founder"]["employee_id"]
    runtime.start()
    founder_run = runtime.admit()
    runtime.mark_started(founder_run.activation_id)
    analyst = runtime.tools(founder_run.token).hire("analyst", "Own analysis.", "hire-analyst")[
        "employee_id"
    ]
    analyst_run = runtime.admit()
    runtime.mark_started(analyst_run.activation_id)
    return runtime, founder, founder_run, analyst, analyst_run


def _result(result):
    assert not result.isError
    assert len(result.content) == 1
    return result.content[0].text


def test_streamable_http_keeps_concurrent_roles_separate_and_exposes_no_owner_tools(tmp_path):
    runtime, founder, founder_run, analyst, analyst_run = _runtime(tmp_path)
    runtime.owner.send_mail(
        OWNER, [founder], "founder body", subject="Message only for founder", request_id="f",
    )
    runtime.owner.send_mail(
        OWNER, [analyst], "analyst body", subject="Message only for analyst", request_id="w",
    )
    app = build_http_app(runtime, **MCP_ALLOWED)

    async def peek(token):
        async with mcp_session(app, token) as session:
            tools = await session.list_tools()
            result = _result(await session.call_tool("peek", {}))
            return {tool.name for tool in tools.tools}, result

    async def check():
        async with app.router.lifespan_context(app):
            founder_result, analyst_result = await asyncio.gather(
                peek(founder_run.token), peek(analyst_run.token)
            )
        founder_tools, founder_inbox = founder_result
        analyst_tools, analyst_inbox = analyst_result
        assert founder_tools == analyst_tools
        assert not {"start", "stop", "status", "owner_send"} & founder_tools
        assert "Message only for founder" in founder_inbox
        assert "Message only for analyst" not in founder_inbox
        assert "Message only for analyst" in analyst_inbox
        assert "Message only for founder" not in analyst_inbox

    asyncio.run(asyncio.wait_for(check(), timeout=20))


def test_http_auth_is_checked_again_after_revocation_and_rejects_wrong_token(tmp_path):
    runtime, _, founder_run, _, _ = _runtime(tmp_path)
    app = build_http_app(runtime, **MCP_ALLOWED)

    async def post(token):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=MCP_BASE_URL) as client:
            return await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {token}", "Origin": MCP_BASE_URL},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )

    async def check():
        async with app.router.lifespan_context(app):
            assert (await post("wrong-token")).status_code == 401
            runtime.finish(founder_run.activation_id)
            revoked = await post(founder_run.token)
            assert revoked.status_code == 401
            assert revoked.headers["www-authenticate"].startswith("Bearer")

    asyncio.run(asyncio.wait_for(check(), timeout=20))


def test_catalog_receipt_is_authenticated_durable_and_activation_scoped(tmp_path):
    from firm_runtime.errors import FirmError

    runtime, _, founder, _, analyst = _runtime(tmp_path)
    app = build_http_app(runtime, **MCP_ALLOWED)

    def receipt(activation_id):
        with runtime.store.read() as db:
            return runtime.activation(db, activation_id)["mcp_catalog_listed_at"]

    async def check():
        async with app.router.lifespan_context(app):
            async with mcp_session(app, founder.token) as session:
                assert receipt(founder.activation_id) is None
                await session.list_tools()
                observed = receipt(founder.activation_id)
                assert observed is not None
                assert receipt(analyst.activation_id) is None
                await session.list_tools()
                assert receipt(founder.activation_id) == observed

    asyncio.run(asyncio.wait_for(check(), timeout=20))
    runtime.finish(founder.activation_id)
    with pytest.raises(FirmError):
        runtime.record_mcp_catalog(founder.token)
    with pytest.raises(FirmError):
        runtime.record_mcp_catalog("invalid-synthetic-bearer")
    assert receipt(analyst.activation_id) is None


@pytest.mark.parametrize("catalog_first", [True, False])
def test_catalog_receipt_and_completion_serialize_without_late_success(tmp_path, catalog_first):
    from firm_runtime.errors import FirmError

    runtime, _, invocation, _, _ = _runtime(tmp_path)
    entered = threading.Event()

    def catalog():
        runtime.record_mcp_catalog(invocation.token)

    def finish():
        runtime.finish(invocation.activation_id, require_mcp_catalog=True)

    first, second = (catalog, finish) if catalog_first else (finish, catalog)

    def competing():
        entered.set()
        second()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with runtime.store.transaction():
            pending = executor.submit(competing)
            assert entered.wait(2)
            first()
        if catalog_first:
            pending.result(timeout=2)
        else:
            with pytest.raises(FirmError):
                pending.result(timeout=2)
    with runtime.store.read() as db:
        result = runtime.activation(db, invocation.activation_id)
    assert result["state"] == ("completed" if catalog_first else "failed")
    assert (result["mcp_catalog_listed_at"] is not None) is catalog_first


def test_host_origin_validation_and_explicit_allowlists(tmp_path):
    runtime, _, founder_run, _, _ = _runtime(tmp_path)
    app = build_http_app(runtime, **MCP_ALLOWED)

    async def post(headers):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=MCP_BASE_URL) as client:
            return await client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )

    async def check():
        async with app.router.lifespan_context(app):
            auth = {"Authorization": f"Bearer {founder_run.token}"}
            bad_host = await post({**auth, "Host": "rebound.test", "Origin": MCP_BASE_URL})
            bad_origin = await post({**auth, "Host": "firm.test", "Origin": "http://evil.test"})
            assert bad_host.status_code == 421
            assert bad_origin.status_code == 403

    asyncio.run(asyncio.wait_for(check(), timeout=20))

    for field in ("allowed_hosts", "allowed_origins"):
        settings = {**MCP_ALLOWED, field: []}
        try:
            build_http_app(runtime, **settings)
        except ValueError as error:
            assert field in str(error)
        else:
            raise AssertionError(f"empty {field} was accepted")


def test_activation_start_accepts_only_authorized_admitted_token(tmp_path):
    runtime = make_runtime(
        tmp_path,
        {
            "max_active": 1,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {"default": {}},
        },
    )
    runtime.start()
    invocation = runtime.admit()
    runtime.mark_launch_attempted(invocation.activation_id)
    app = build_http_app(runtime, **MCP_ALLOWED)

    async def start(token, **headers):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=MCP_BASE_URL) as client:
            return await client.post(
                "/activation/start",
                headers={"Authorization": f"Bearer {token}", "Origin": MCP_BASE_URL, **headers},
            )

    async def check():
        async with app.router.lifespan_context(app):
            assert (await start("wrong-token")).status_code == 401
            assert (await start(invocation.token, Host="rebound.test")).status_code == 421
            ready = await start(invocation.token)
            assert ready.status_code == 200
            assert ready.json() == {
                "status": "ready",
                "activation_id": invocation.activation_id,
                "employee_id": invocation.employee_id,
            }
            assert (await start(invocation.token)).json() == ready.json()
            runtime.finish(invocation.activation_id)
            assert (await start(invocation.token)).status_code == 401

    asyncio.run(asyncio.wait_for(check(), timeout=20))


@pytest.mark.parametrize("gate", ["activation", "summary"])
@pytest.mark.parametrize("close_while_waiting", [False, True])
def test_launch_gate_waiting_for_real_writer_keeps_http_loop_responsive(
    tmp_path, monkeypatch, gate, close_while_waiting
):
    runtime = make_runtime(
        tmp_path,
        {
            "max_active": 1, "staffing": False, "founder_profile": "default",
            "profiles": {"default": {}},
        },
        mandate="Work",
    )
    runtime.start()
    invocation = runtime.admit()
    runtime.mark_launch_attempted(invocation.activation_id)
    token = invocation.token
    service = runtime
    if gate == "summary":
        service = runtime.summary_service
        service.capacity = None
        service.open()
        _, reservation = service._reserve_run(
            summary_snapshot().input_bytes, None, "summary", None
        )
        token = reservation["start_token"]
    entered, held, release, timed_out = (threading.Event() for _ in range(4))
    original = service.begin_execution

    def begin(token):
        entered.set()
        return original(token)

    monkeypatch.setattr(service, "begin_execution", begin)

    def writer():
        with runtime.store.transaction() as db:
            held.set()
            if not release.wait(5):
                timed_out.set()
            if close_while_waiting:
                db.execute("UPDATE firm SET state='stopping'")

    thread = threading.Thread(target=writer)
    thread.start()
    assert held.wait(2)
    app = build_http_app(runtime, **MCP_ALLOWED)

    async def check():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=MCP_BASE_URL) as client:
            pending = asyncio.create_task(client.post(
                f"/{gate}/start",
                headers={"Authorization": f"Bearer {token}", "Origin": MCP_BASE_URL},
            ))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                heartbeat = await asyncio.wait_for(client.post(f"/{gate}/start"), timeout=1)
                assert heartbeat.status_code == 401
                assert not pending.done()
                assert not release.is_set()
                assert not timed_out.is_set()
            finally:
                release.set()
                response = await asyncio.wait_for(pending, timeout=2)
            if not close_while_waiting:
                assert response.status_code == 200
            elif gate == "summary":
                assert response.status_code == 401
            else:
                # Closed admission is a contract refusal, not a bad credential.
                assert response.status_code == 400
                assert response.json() == {
                    "error": "invalid_request", "message": "firm admission is closed"
                }

    try:
        asyncio.run(asyncio.wait_for(check(), timeout=8))
    finally:
        release.set()
        thread.join(timeout=2)
        assert not thread.is_alive()


def test_credential_endpoint_auth_failure_opens_the_hold_with_its_code(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from firm_runtime.credential_store import CredentialStore
    from firm_runtime.provider_contract import ProviderSetupError

    runtime = make_runtime(
        tmp_path,
        {
            "max_active": 1,
            "staffing": False,
            "founder_profile": "p",
            "profiles": {
                "p": {"provider": "claude", "model": "opus", "effort": "high", "accounts": ["a"]}
            },
            "accounts": {
                "a": {"provider": "claude", "auth_file": str(tmp_path / "a"), "max_active": 1}
            },
        },
        mandate="Work",
    )
    runtime.start()
    invocation = runtime.admit()
    runtime.mark_started(invocation.activation_id)

    def refuse(store):
        raise ProviderSetupError(
            category="auth", code="credential_refresh_rejected", message="safe"
        )

    monkeypatch.setattr(CredentialStore, "snapshot", refuse)
    with TestClient(build_http_app(runtime, **MCP_ALLOWED), base_url=MCP_BASE_URL) as client:
        response = client.get(
            "/credentials", headers={"Authorization": f"Bearer {invocation.token}"}
        )
    assert response.status_code == 403
    (incident,) = runtime.accounts.status()["incidents"]
    assert (incident["dependency"], incident["kind"]) == ("a", "auth")
    assert incident["code"] == "credential_refresh_rejected"


@pytest.mark.parametrize("during_refresh", ["finish", "reconfigure", "reconfigure_error"])
def test_credential_endpoint_is_bound_revocable_and_access_only(
    tmp_path, monkeypatch, during_refresh
):
    import json
    import time

    from starlette.testclient import TestClient

    auth = tmp_path / "auth.json"
    auth.write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "fake-access",
                    "refreshToken": "host-only-refresh",
                    "expiresAt": (time.time() + 7200) * 1000,
                }
            }
        )
    )
    auth.chmod(0o600)
    runtime = make_runtime(
        tmp_path,
        {
            "max_active": 1,
            "staffing": False,
            "founder_profile": "p",
            "profiles": {
                "p": {"provider": "claude", "model": "opus", "effort": "high", "accounts": ["a"]}
            },
            "accounts": {"a": {"provider": "claude", "auth_file": str(auth), "max_active": 1}},
        },
        mandate="Work",
    )
    runtime.start()
    invocation = runtime.admit()
    runtime.mark_started(invocation.activation_id)
    app = build_http_app(runtime, **MCP_ALLOWED)
    with TestClient(app, base_url=MCP_BASE_URL) as client:
        assert client.get("/credentials").status_code == 401
        response = client.get(
            "/credentials?account=another", headers={"Authorization": f"Bearer {invocation.token}"}
        )
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["data"]["claudeAiOauth"]["accessToken"] == "fake-access"
        assert "host-only-refresh" not in response.text
        import hashlib

        summary_token = "summary-start-token"
        with runtime.store.transaction() as db:
            db.execute(
                "INSERT INTO summary_runs(run_id,started_at,state,input_bytes,account_id,"
                "provider,deadline,token_hash) VALUES('s-test',?,'running',1,'a','claude',?,?)",
                (time.time(), time.time() + 60, hashlib.sha256(summary_token.encode()).hexdigest()),
            )
        summary_headers = {"Authorization": f"Bearer {summary_token}"}
        assert client.get("/credentials", headers=summary_headers).status_code == 401
        with runtime.store.transaction() as db:
            db.execute(
                "UPDATE summary_runs SET provider_started_at=? WHERE run_id='s-test'",
                (time.time(),),
            )
        assert client.get("/credentials", headers=summary_headers).status_code == 200
        with runtime.store.transaction() as db:
            db.execute("UPDATE summary_runs SET deadline=0 WHERE run_id='s-test'")
        assert client.get("/credentials", headers=summary_headers).status_code == 401
        from firm_runtime.credential_store import CredentialStore
        from firm_runtime.provider_contract import ProviderSetupError

        original = CredentialStore.snapshot

        def change_during_refresh(store):
            result = original(store)
            if during_refresh == "finish":
                runtime.finish(invocation.activation_id, "completed")
            else:
                with runtime.store.read() as db:
                    config = runtime.store.config(db)
                config["accounts"]["a"]["auth_file"] = str(tmp_path / "new-auth.json")
                runtime.owner.configure(OWNER, config)
            if during_refresh == "reconfigure_error":
                raise ProviderSetupError(
                    category="auth", code="authentication_failed", message="safe"
                )
            return result

        monkeypatch.setattr(CredentialStore, "snapshot", change_during_refresh)
        assert (
            client.get(
                "/credentials", headers={"Authorization": f"Bearer {invocation.token}"}
            ).status_code
            == 401
        )
        assert runtime.accounts.status()["incidents"] == []


def test_sync_mcp_tool_does_not_block_concurrent_http_routes(tmp_path, monkeypatch):
    import hashlib
    import time

    runtime, founder, founder_run, _analyst, _analyst_run = _runtime(tmp_path)
    sent = runtime.owner.send_mail(
        OWNER, [founder], "body", subject="Sync tool deadlock check", request_id="sync-deadlock"
    )
    entered = threading.Event()
    release = threading.Event()
    original_read = runtime.messaging.read

    def blocking_read(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return original_read(*args[:2], False, *args[3:], **kwargs)

    monkeypatch.setattr(runtime.messaging, "read", blocking_read)
    summary_token = "summary-concurrent-token"
    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO summary_runs(run_id,started_at,state,input_bytes,account_id,"
            "provider,deadline,token_hash) VALUES('s-concurrent',?,'running',1,'a','agy',?,?)",
            (time.time(), time.time() + 60, hashlib.sha256(summary_token.encode()).hexdigest()),
        )
    app = build_http_app(runtime, **MCP_ALLOWED)

    async def check():
        async with app.router.lifespan_context(app):
            async with mcp_session(app, founder_run.token) as session:
                read_task = asyncio.create_task(
                    session.call_tool("read", {"message_id": sent["message_id"], "summarize": True})
                )
                while not entered.is_set():
                    await asyncio.sleep(0.01)
                transport = httpx.ASGITransport(app=app)
                headers = {"Authorization": f"Bearer {summary_token}", "Origin": MCP_BASE_URL}
                async with httpx.AsyncClient(
                    transport=transport, base_url=MCP_BASE_URL, headers=headers
                ) as client:
                    response = await asyncio.wait_for(
                        client.post("/summary/start"), timeout=2
                    )
                assert response.status_code == 200
                release.set()
                tool_result = await asyncio.wait_for(read_task, timeout=2)
                assert not tool_result.isError

    asyncio.run(check())


def _tools_list(client, token):
    return client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "Origin": MCP_BASE_URL,
            "Accept": "application/json, text/event-stream",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )


def test_verify_token_offloads_off_event_loop(tmp_path, monkeypatch):
    runtime, _, founder_run, _, _ = _runtime(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = runtime.authenticate

    def gated(token):
        entered.set()
        assert release.wait(5)
        return original(token)

    monkeypatch.setattr(runtime, "authenticate", gated)
    app = build_http_app(runtime, **MCP_ALLOWED)

    async def check():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=MCP_BASE_URL) as client:
                pending = asyncio.create_task(_tools_list(client, founder_run.token))
                try:
                    assert await asyncio.to_thread(entered.wait, 2)
                    # The loop still serves other requests while verification waits.
                    other = await asyncio.wait_for(client.post("/activation/start"), timeout=1)
                    assert other.status_code == 401
                    assert not pending.done()
                finally:
                    release.set()
                response = await asyncio.wait_for(pending, timeout=5)
                assert response.status_code == 200

    asyncio.run(asyncio.wait_for(check(), timeout=15))


def test_credentials_auth_pause_offloads_under_write_lock(tmp_path, monkeypatch):
    from firm_runtime.credential_store import CredentialStore
    from firm_runtime.provider_contract import ProviderSetupError

    runtime = make_runtime(
        tmp_path,
        {
            "max_active": 1, "staffing": False, "founder_profile": "p",
            "profiles": {
                "p": {"provider": "claude", "model": "opus", "effort": "high", "accounts": ["a"]}
            },
            "accounts": {
                "a": {"provider": "claude", "auth_file": str(tmp_path / "a"), "max_active": 1}
            },
        },
        mandate="Work",
    )
    runtime.start()
    invocation = runtime.admit()
    runtime.mark_started(invocation.activation_id)

    def refuse(store):
        raise ProviderSetupError(category="auth", code="credential_refresh_rejected", message="x")

    monkeypatch.setattr(CredentialStore, "snapshot", refuse)
    pausing, held, release = (threading.Event() for _ in range(3))
    original_pause = runtime.accounts.pause

    def pause(*args, **kwargs):
        pausing.set()
        return original_pause(*args, **kwargs)

    monkeypatch.setattr(runtime.accounts, "pause", pause)

    def writer():
        with runtime.store.transaction():
            held.set()
            release.wait(5)

    app = build_http_app(runtime, **MCP_ALLOWED)

    async def check():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=MCP_BASE_URL) as client:
            thread = threading.Thread(target=writer)
            thread.start()
            try:
                assert await asyncio.to_thread(held.wait, 2)
                pending = asyncio.create_task(client.get(
                    "/credentials",
                    headers={"Authorization": f"Bearer {invocation.token}", "Origin": MCP_BASE_URL},
                ))
                assert await asyncio.to_thread(pausing.wait, 2)
                # pause() is waiting on BEGIN IMMEDIATE in a worker thread, not the loop.
                other = await asyncio.wait_for(client.post("/summary/start"), timeout=1)
                assert other.status_code == 401
                assert not pending.done()
            finally:
                release.set()
                await asyncio.to_thread(thread.join, 5)
            response = await asyncio.wait_for(pending, timeout=5)
            assert response.status_code == 403
            assert response.headers["cache-control"] == "no-store"

    asyncio.run(asyncio.wait_for(check(), timeout=15))
    (incident,) = runtime.accounts.status()["incidents"]
    assert incident["code"] == "credential_refresh_rejected"


def test_oversized_bearer_tokens_are_refused_without_a_lookup(tmp_path, monkeypatch):
    runtime, _, founder_run, _, _ = _runtime(tmp_path)
    looked_up = []
    original = runtime.authenticate
    monkeypatch.setattr(
        runtime, "authenticate", lambda token: looked_up.append(token) or original(token)
    )
    oversized = "x" * 257
    app = build_http_app(runtime, **MCP_ALLOWED)

    async def check():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=MCP_BASE_URL) as client:
                assert (await _tools_list(client, oversized)).status_code == 401
                headers = {"Authorization": f"Bearer {oversized}", "Origin": MCP_BASE_URL}
                for method, path in (
                    ("POST", "/activation/start"),
                    ("POST", "/summary/start"),
                    ("GET", "/credentials"),
                    ("GET", "/github/token"),
                    ("POST", "/llm/start"),
                    ("POST", "/llm/heartbeat"),
                    ("POST", "/llm/finish"),
                ):
                    response = await client.request(method, path, headers=headers, json={})
                    assert response.status_code == 401, path
                    assert response.headers["cache-control"] == "no-store"
                assert (await _tools_list(client, founder_run.token)).status_code == 200

    asyncio.run(asyncio.wait_for(check(), timeout=15))
    assert oversized not in looked_up
    assert looked_up


@pytest.mark.parametrize(
    "path,limit",
    [("/llm/start", 64 * 1024), ("/llm/heartbeat", 16 * 1024), ("/llm/finish", 1024 * 1024)],
)
def test_llm_routes_refuse_malformed_or_oversized_bodies_before_the_service(
    tmp_path, monkeypatch, path, limit
):
    """A guest's authenticated LLM call still cannot hand the service an unbounded or
    non-object body: each is refused as an invalid request without reaching it."""
    runtime, _, founder_run, _, _ = _runtime(tmp_path)
    reached = []
    for name in ("start", "heartbeat", "finish"):
        monkeypatch.setattr(runtime.llm_service, name, lambda *a, **kw: reached.append(a))
    app = build_http_app(runtime, **MCP_ALLOWED)

    async def streamed(size):
        for _ in range(size // 4096 + 1):
            yield b" " * 4096

    async def check():
        transport = httpx.ASGITransport(app=app)
        auth = {"Authorization": f"Bearer {founder_run.token}", "Origin": MCP_BASE_URL}
        async with httpx.AsyncClient(transport=transport, base_url=MCP_BASE_URL) as client:
            for label, content, headers in (
                ("declared-oversize", b"{}", {"Content-Length": str(limit + 1)}),
                ("unparseable-length", b"{}", {"Content-Length": "two"}),
                ("streamed-oversize", streamed(limit), {}),
                ("invalid-utf8", b"\xff", {}),
                ("invalid-json", b"{", {}),
                ("not-an-object", b"[]", {}),
                ("long-integer", b'{"n":' + b"9" * 5000 + b"}", {}),
                ("deep-nesting", b"[" * 10000 + b"]" * 10000, {}),
                # Valid to a plain decoder, refused by the one for untrusted JSON.
                ("nan", b'{"provider":"claude","exit_code":0,"logs":"","n":NaN}', {}),
                ("overflow", b'{"provider":"claude","exit_code":0,"logs":"","n":1e999}', {}),
                ("duplicate-key",
                 b'{"provider":"claude","provider":"codex","exit_code":0,"logs":"",'
                 b'"logs":""}', {}),
                # Each member is read by its typed accessor before the service sees it.
                ("ill-typed", {
                    "/llm/start": b'{"provider":"claude","resumed":"yes"}',
                    "/llm/heartbeat": b'{"progress":1}',
                    "/llm/finish": b'{"exit_code":0,"logs":"","reason":[]}',
                }[path], {}),
                ("lone-surrogate", {
                    "/llm/start": b'{"provider":"\\ud800"}',
                    "/llm/heartbeat": b'{"progress":"\\ud800"}',
                    "/llm/finish": b'{"exit_code":0,"logs":"\\ud800"}',
                }[path], {}),
            ):
                response = await client.post(
                    path, content=content, headers={**auth, **headers}
                )
                assert response.status_code == 400, (path, label)
                assert response.json() == {"error": "invalid_request"}, (path, label)
                assert response.headers["cache-control"] == "no-store"
            if path == "/llm/start":
                response = await client.post(path, json={"provider": 7}, headers=auth)
                assert response.status_code == 400

    asyncio.run(asyncio.wait_for(check(), timeout=15))
    assert reached == []


def test_mcp_route_refuses_bodies_over_the_library_four_mib_cap(tmp_path):
    """The MCP library's own body limit bounds /mcp after bearer auth; pin it, since
    pyproject accepts a range of mcp releases and build_http_app does not set it."""
    runtime, _, founder_run, _, _ = _runtime(tmp_path)
    app = build_http_app(runtime, **MCP_ALLOWED)
    limit = 4 * 1024 * 1024
    headers = {
        "Authorization": f"Bearer {founder_run.token}",
        "Origin": MCP_BASE_URL,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    def tools_list(size):
        envelope = b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"_meta":{"p":""}}}'
        padding = size - len(envelope)
        return envelope.replace(b'"p":""', b'"p":"' + b"x" * padding + b'"')

    async def chunked(size):
        for _ in range(size // (64 * 1024)):
            yield b" " * (64 * 1024)

    async def check():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=MCP_BASE_URL) as client:
                at_limit = await client.post("/mcp", content=tools_list(limit), headers=headers)
                assert at_limit.status_code == 200
                declared = tools_list(limit + 1)
                assert len(declared) == 4_194_305
                over = await client.post("/mcp", content=declared, headers=headers)
                assert over.status_code == 413
                streamed = await client.post(
                    "/mcp", content=chunked(6 * 1024 * 1024), headers=headers
                )
                assert "content-length" not in streamed.request.headers
                assert streamed.status_code == 413

    asyncio.run(asyncio.wait_for(check(), timeout=20))


@pytest.mark.parametrize(
    "failure, status",
    [
        ("contract", 400),
        ("auth", 401),
    ],
)
def test_route_errors_are_classified_by_type_not_message(tmp_path, monkeypatch, failure, status):
    from firm_runtime.errors import AuthError, FirmError

    runtime, _, founder_run, _, _ = _runtime(tmp_path)

    def fail(*_args, **_kwargs):
        if failure == "contract":
            raise FirmError("token budget for this provider is exhausted")
        raise AuthError("lease expired")

    for name in ("start", "heartbeat", "finish"):
        monkeypatch.setattr(runtime.llm_service, name, fail)
    monkeypatch.setattr(runtime, "begin_execution", fail)
    monkeypatch.setattr(runtime.summary_service, "begin_execution", fail)
    monkeypatch.setattr(runtime.summary_service, "resolve_credential_account", fail)
    monkeypatch.setattr(runtime.github, "issue", fail)
    app = build_http_app(runtime, **MCP_ALLOWED)

    async def check():
        transport = httpx.ASGITransport(app=app)
        headers = {"Authorization": f"Bearer {founder_run.token}", "Origin": MCP_BASE_URL}
        async with httpx.AsyncClient(transport=transport, base_url=MCP_BASE_URL) as client:
            for method, path, body in (
                ("POST", "/activation/start", None),
                ("POST", "/summary/start", None),
                ("GET", "/credentials", None),
                ("GET", "/github/token", None),
                ("POST", "/llm/start", {"provider": "claude"}),
                ("POST", "/llm/heartbeat", {}),
                ("POST", "/llm/finish", {"exit_code": 0, "logs": ""}),
            ):
                response = await client.request(method, path, headers=headers, json=body)
                assert response.status_code == status, path
                if status == 400:
                    assert response.json()["error"] == "invalid_request"
                else:
                    assert response.headers["www-authenticate"].startswith("Bearer")

    asyncio.run(asyncio.wait_for(check(), timeout=15))
