"""Console unlock, key, origin and mutation guards, static assets, and the
control and analysis routes (``console``, ``console_context``,
``console_control``).
"""

import re
import stat
import time

import pytest
from runtime_test_support import CONSOLE_HOST as HOST
from runtime_test_support import CONSOLE_ORIGIN as ORIGIN
from runtime_test_support import console_login as _login
from runtime_test_support import console_post as _post
from runtime_test_support import console_system as _system
from runtime_test_support import make_runtime
from starlette.routing import Route
from starlette.testclient import TestClient

from firm_runtime.console import build_console_app
from firm_runtime.console_context import MAX_MUTATION_BYTES
from firm_runtime.errors import FirmError
from firm_runtime.store import Store
from firm_sandbox.firm_paths import FirmDirectory


def _firm_runtime(tmp_path):
    """A firm in its own directory, which a host could be asked to start."""
    return make_runtime(tmp_path, store=Store(FirmDirectory(tmp_path / "firm", create=True)))


def test_console_authentication_and_local_origin_boundary(tmp_path):
    runtime, _, _, _ = _system(tmp_path)

    class Unreachable:
        def __getattr__(self, name):
            raise AssertionError(f"an anonymous request reached {name}")

    class Box:
        file_server = Unreachable()

    app = build_console_app(runtime, allowed_host=HOST, sandbox=Box(), control=Unreachable())
    with TestClient(app, base_url=ORIGIN) as anonymous:
        probed = 0
        for route in app.routes:
            assert isinstance(route, Route), route
            if route.path.startswith("/unlock/"):
                continue
            path = re.sub(r"\{[^}]+\}", "x", route.path)
            for method in sorted(route.methods or {"GET", "HEAD", "POST"}):
                if method == "POST":
                    response = _post(anonymous, path, {"operation_id": "op"})
                else:
                    response = anonymous.request(method, path)
                assert response.status_code == 401, (method, route.path)
                probed += 1
        assert probed > 40
        assert anonymous.get("/unlock/wrong").status_code == 404
        assert anonymous.get("/unlock/%C3%A9").status_code == 404
    with _login(app) as client:
        # The unlock link is reusable: the console's address is stable and bookmarkable.
        assert client.get(f"/unlock/{app.state.console_key}").status_code == 200
        assert client.get("/", headers={"Host": "rebound.test"}).status_code == 421
        assert (
            client.get("/api/snapshot", headers={"Origin": "http://evil.test"}).status_code == 403
        )
        response = client.get("/")
        assert response.headers["content-security-policy"].startswith("default-src 'self'")
        assert response.headers["cache-control"] == "no-store"


def test_console_serves_every_module_its_pages_import(tmp_path):
    _, _, _, app = _system(tmp_path)
    with _login(app) as client:
        page = client.get("/").text
        imported = set(re.findall(r'(?:src|href)="/([\w.]+)"', page))
        for name in ("app.js", "analysis.js", "styles.css"):
            assert name in imported
        for module in ("/app.js", "/analysis.js"):
            imported.update(re.findall(r'from "\./([\w.]+)"', client.get(module).text))
        assert "format.js" in imported
        for name in sorted(imported):
            response = client.get(f"/{name}")
            assert response.status_code == 200, name


def test_console_resources_route_carries_current_per_machine_disk_state(tmp_path):
    """System health's disk line is fed by this same, already-polled route."""
    from firm_runtime import analysis_observer

    runtime, _, _, app = _system(tmp_path)
    with runtime.store.transaction() as db:
        for machine in ("mac", "mac-1", "mac-2"):
            analysis_observer.record_resources(
                db,
                time.time(),
                machine,
                {"disk_used_bytes": 55 * (1 << 30), "disk_total_bytes": 60 * (1 << 30)},
            )
    with _login(app) as client:
        page = client.get("/api/analysis/resources?row_type=role&from=0&limit=200").json()
    assert set(page["disk"]) == {"mac"}
    disk = page["disk"]["mac"]
    assert disk["low_disk"] is True
    assert disk["free_bytes"] == 5 * (1 << 30)
    assert disk["stale"] is False and disk["unknown"] is False


def test_console_key_is_durable_owner_readable_and_survives_a_restart(tmp_path):
    runtime, _, _, app = _system(tmp_path)
    key_file = tmp_path / "console-key"
    assert key_file.read_text() == app.state.console_key
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    restarted = build_console_app(runtime, allowed_host=HOST)
    assert restarted.state.console_key == app.state.console_key
    with _login(restarted) as client:
        assert client.get("/api/session").status_code == 200


@pytest.mark.parametrize("contents", ["", "guessable", "\u00e9" * 43])
def test_damaged_console_key_cannot_start_an_unprotected_console(tmp_path, contents):
    runtime, _, _, _ = _system(tmp_path)
    (tmp_path / "console-key").write_text(contents)
    with pytest.raises(FirmError, match="console key"):
        build_console_app(runtime, allowed_host=HOST)


def test_console_refuses_a_public_or_linked_key(tmp_path):
    runtime, _, _, _ = _system(tmp_path)
    path = tmp_path / "console-key"
    path.chmod(0o644)
    with pytest.raises(FirmError, match="not private"):
        build_console_app(runtime, allowed_host=HOST)
    path.chmod(0o600)
    target = path.with_name("other-key")
    path.rename(target)
    path.symlink_to(target)
    with pytest.raises(FirmError, match="console key"):
        build_console_app(runtime, allowed_host=HOST)


def test_console_rejects_an_unknown_control_action_without_writing(tmp_path):
    runtime, _, _, app = _system(tmp_path)
    with runtime.store.read() as db:
        before = list(db.iterdump())
    with _login(app) as client:
        response = _post(client, "/api/control/start", {"operation_id": "console-mutation"})
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "unknown_control_action"
        snapshot = client.get("/api/snapshot").json()
        assert snapshot["firm"]["state"] == "stopped"
    with runtime.store.read() as db:
        assert list(db.iterdump()) == before


@pytest.mark.parametrize(
    "path,payload",
    [
        ("/api/messages/dismiss", {"message_ids": ["m1"]}),
        ("/api/incidents/clear", {"incident_id": "i1"}),
    ],
)
def test_new_console_mutations_use_all_existing_guards(tmp_path, path, payload):
    _, _, _, app = _system(tmp_path)
    payload = {**payload, "operation_id": "operation"}
    with TestClient(app, base_url=ORIGIN) as client:
        assert _post(client, path, payload).status_code == 401
    with _login(app) as client:
        assert client.post(path, json=payload).status_code == 403
        assert _post(client, path, {**payload, "operation_id": "bad key"}).status_code == 400
        oversized = {**payload, "padding": "x" * MAX_MUTATION_BYTES}
        assert _post(client, path, oversized).status_code == 413
        headers = {
            "Origin": ORIGIN,
            "Sec-Fetch-Site": "same-origin",
        }
        assert client.post(path, headers=headers, content="{}").status_code == 415
        assert (
            client.post(
                path, headers={**headers, "Content-Type": "application/json"}, content="{"
            ).status_code
            == 400
        )


def test_console_lifecycle_mutation_replays_its_durable_receipt(tmp_path):
    runtime, _, _, _ = _system(tmp_path)

    class Control:
        calls = 0

        def stop(self, force=False):
            self.calls += 1
            return {"status": "stopped", "force": force}

        def wake(self):
            raise AssertionError("stop replay must not start")

        def request_close(self):
            raise AssertionError("stop replay must not close")

    control = Control()
    app = build_console_app(runtime, allowed_host=HOST, control=control)
    with _login(app) as client:
        payload = {"operation_id": "op-stop-1", "action": "stop"}
        first = _post(client, "/api/control/stop", payload)
        second = _post(client, "/api/control/stop", payload)
        conflict = _post(
            client,
            "/api/control/force-stop",
            {"operation_id": "op-stop-1", "action": "force-stop", "confirmed": True},
        )
    assert first.json() == second.json() == {"status": "stopped", "force": False}
    assert control.calls == 1
    assert conflict.status_code == 409


def test_console_surfaces_startup_failure_and_holds_resume_until_vm_shutdown(tmp_path):
    runtime, _, _, _ = _system(tmp_path)

    class Control:
        def startup_error(self):
            return "Firm startup failed; VM shutdown is not yet confirmed."

        def wake(self):
            raise AssertionError("resume must remain disabled until shutdown is confirmed")

        def request_close(self):
            raise AssertionError("close must remain disabled until shutdown is confirmed")

        def stop(self, force=False):
            raise AssertionError("stop is not expected")

    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO execution_host(singleton,sandbox_root,sandbox_firm_id,"
            "sandbox_identity,infrastructure_state) VALUES(1,?,?,?,'unknown')",
            (str(tmp_path), "test", "sandbox-identity"),
        )
    app = build_console_app(runtime, allowed_host=HOST, control=Control())
    with _login(app) as client:
        status = client.get("/api/control/status").json()
        assert status["startup_error"] == "Firm startup failed; VM shutdown is not yet confirmed."
        assert status["can_resume"] is False and status["can_close"] is False
        with runtime.store.transaction() as db:
            db.execute("UPDATE execution_host SET infrastructure_state='stopped' WHERE singleton=1")
        stopped = client.get("/api/control/status").json()
        assert stopped["startup_error"] == status["startup_error"]
        assert stopped["can_resume"] is True and stopped["can_close"] is True
        assert 'id="startup-error"' in client.get("/").text


def test_console_mutations_require_session_exact_origin_and_same_origin_fetch(tmp_path):
    _, _, _, app = _system(tmp_path)
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.post(
            "/api/messages/send",
            json={},
            headers={
                "Origin": ORIGIN,
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert response.status_code == 401
    with _login(app) as client:
        payload = {"operation_id": "op", "recipients": ["founder/analyst"], "body": "Hi"}
        assert (
            client.post(
                "/api/messages/send",
                json=payload,
                headers={"Origin": ORIGIN},
            ).status_code
            == 403
        )
        response = client.post(
            "/api/messages/send",
            json=payload,
            headers={
                "Origin": "http://evil.test",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert response.status_code == 403
        # Exact Origin and a same-origin fetch are the whole check; no custom marker is needed.
        assert _post(client, "/api/messages/send", payload).status_code == 200


def test_console_routes_keep_sqlite_off_the_event_loop(tmp_path, monkeypatch):
    import asyncio
    from contextlib import contextmanager

    runtime = _firm_runtime(tmp_path)

    class Control:
        def startup_error(self):
            return None

        def wake(self):
            return None

        def request_close(self):
            return None

        def stop(self, force=False):
            return {"status": "stopping"}

    app = build_console_app(runtime, allowed_host=HOST, control=Control())
    on_loop = []

    def guard(name, original):
        @contextmanager
        def guarded():
            try:
                asyncio.get_running_loop()
                on_loop.append(name)
            except RuntimeError:
                pass  # A worker thread: no event loop to block.
            with original() as db:
                yield db

        return guarded

    for name in ("read", "transaction"):
        monkeypatch.setattr(runtime.store, name, guard(name, getattr(runtime.store, name)))
    with _login(app) as client:
        assert client.get("/api/session").status_code == 200
        assert client.get("/api/control/status").status_code == 200
        assert client.get("/api/snapshot").status_code == 200
        # Close first: once Resume records a start request, close is refused for it.
        for action in ("close", "resume", "stop"):
            response = _post(client, f"/api/control/{action}", {"operation_id": f"op-{action}"})
            assert response.status_code in {200, 202}, response.text
    assert on_loop == []


def test_console_close_waits_for_a_waiting_start_request(tmp_path):
    """A start request waiting is answered before any close: status does not offer close,
    and close is refused until the host has taken the request."""
    runtime = _firm_runtime(tmp_path)

    class Control:
        def startup_error(self):
            return None

        def wake(self):
            return None

        def request_close(self):
            raise AssertionError("close must wait for the waiting start request")

    app = build_console_app(runtime, allowed_host=HOST, control=Control())
    with _login(app) as client:
        resumed = _post(client, "/api/control/resume", {"operation_id": "op-resume"})
        assert resumed.status_code == 202
        status = client.get("/api/control/status").json()
        refused = _post(client, "/api/control/close", {"operation_id": "op-close"})
    assert status["start_requested"] is True
    assert status["can_resume"] is True and status["can_close"] is False
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "start_requested"
    assert _start_requests(runtime) == 1


def _start_requests(runtime):
    with runtime.store.read() as db:
        return db.execute("SELECT COUNT(*) FROM start_request").fetchone()[0]


def test_console_without_an_execution_host_row_reads_stopped_and_allows_resume(tmp_path):
    runtime = _firm_runtime(tmp_path)
    started = []

    class Control:
        def startup_error(self):
            return None

        def wake(self):
            started.append(_start_requests(runtime))

        def request_close(self):
            raise AssertionError("close is not expected")

        def stop(self, force=False):
            raise AssertionError("stop is not expected")

    with runtime.store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM execution_host").fetchone()[0] == 0
    app = build_console_app(runtime, allowed_host=HOST, control=Control())
    with _login(app) as client:
        status = client.get("/api/control/status").json()
        resumed = _post(client, "/api/control/resume", {"operation_id": "op-resume"})
    assert status["infrastructure_state"] == "stopped"
    assert status["can_resume"] is True and status["can_close"] is True
    assert resumed.status_code == 202 and resumed.json() == {"status": "requested"}
    # The host is woken once the durable request is committed, so it finds it.
    assert started == [1]


def test_console_resume_refuses_while_a_stop_drains_and_records_nothing(tmp_path):
    runtime = _firm_runtime(tmp_path)

    class Control:
        def startup_error(self):
            return None

        def wake(self):
            raise AssertionError("a refused start must not wake the host")

    with runtime.store.transaction() as db:
        db.execute(
            "INSERT INTO execution_host(singleton,sandbox_root,sandbox_firm_id,"
            "sandbox_identity,infrastructure_state) VALUES(1,?,?,?,'running')",
            (str(tmp_path), "test", "sandbox-identity"),
        )
    runtime.start()
    assert runtime.stop()["state"] == "draining"
    app = build_console_app(runtime, allowed_host=HOST, control=Control())
    with _login(app) as client:
        refused = _post(client, "/api/control/resume", {"operation_id": "op-resume"})
    assert refused.status_code == 409, refused.text
    assert "still stopping" in refused.json()["error"]["message"]
    assert _start_requests(runtime) == 0


def test_console_resume_refuses_a_firm_directory_others_can_write(tmp_path):
    """The host would start this firm, so a firm directory other users may write is
    refused before the start is asked for, and nothing is recorded."""
    runtime = _firm_runtime(tmp_path)
    unsafe = runtime.store.directory.root
    started = []

    class Control:
        def startup_error(self):
            return None

        def wake(self):
            started.append(True)

    app = build_console_app(runtime, allowed_host=HOST, control=Control())
    unsafe.chmod(0o777)
    try:
        with _login(app) as client:
            refused = _post(client, "/api/control/resume", {"operation_id": "op-resume"})
            assert refused.status_code == 409, refused.text
            error = refused.json()["error"]
            assert error["code"] == "unsafe_firm_directory"
            assert str(unsafe) in error["message"] and "chmod 700" in error["message"]
            assert started == [] and _start_requests(runtime) == 0
            unsafe.chmod(0o700)
            # The refusal recorded no operation: the same request now goes ahead.
            resumed = _post(client, "/api/control/resume", {"operation_id": "op-resume"})
    finally:
        unsafe.chmod(0o700)
    assert resumed.status_code == 202 and started == [True]
    assert _start_requests(runtime) == 1
