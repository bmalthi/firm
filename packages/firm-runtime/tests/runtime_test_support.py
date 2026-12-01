"""Reusable behavior fakes and builders for runtime tests.

Keep helpers here independent of test modules so tests do not rely on pytest's
collection order or expose another test's private setup as an implicit API.
"""

import json
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from starlette.testclient import TestClient

from firm_runtime import agy_auth
from firm_runtime.analysis import AnalysisReader
from firm_runtime.console import build_console_app
from firm_runtime.credential_store import CredentialStore
from firm_runtime.lifecycle import FOUNDER_ID
from firm_runtime.notify import OwnerNotifier
from firm_runtime.provider_contract import Invocation, ProviderError, ProviderResult, ProviderUsage
from firm_runtime.runtime import Runtime
from firm_runtime.store import Store, encoded
from firm_runtime.summaries import SummaryOutput
from firm_runtime.summary_context import select_context
from firm_sandbox import (
    Config,
    Layout,
    RequestRefused,
    Run,
    RunSpec,
    RunUnsettled,
    SandboxUnavailable,
    linux_vm_guest,
)
from firm_sandbox.errors import LEASE_NOT_HELD, NEEDS_RECOVERY, STATION_BUSY
from firm_sandbox.file_server import FileServer
from firm_sandbox.firm_paths import FirmDirectory
from firm_sandbox.models import host_entries
from firm_sandbox.sandbox import NO_MAC, STOP_TIMEOUT
from tools.test_support.linux_stand_in import local_runner

# Sanitized AGY protocol streams, shipped with this package's sdist.
AGY_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "agy"


def wait_for_exit(pid, timeout=10.0):
    """Return once ``pid`` no longer exists; fail if it outlives ``timeout`` seconds.

    For a process this test did not start (an orphan its init reaps), so a killed one
    disappears rather than lingering as this process's zombie.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        assert time.monotonic() < deadline, f"process {pid} is still running"
        time.sleep(0.01)


def agy_bundle(expiry=10000):
    return {
        "auth_method": "oauth-personal",
        "email": "removed",
        "unknown": "discard",
        "token": {
            "access_token": "synthetic-access",
            "refresh_token": "synthetic-host-refresh",
            "token_type": "Bearer",
            "expiry": datetime.fromtimestamp(expiry, UTC).isoformat(),
            "expires_in": 3600,
            "unknown": "discard",
        },
    }


def agy_account(tmp_path, expiry=10000):
    """A saved AGY login under ``tmp_path``; returns its token path."""
    path = tmp_path / "profile/home" / agy_auth.TOKEN_PATH
    CredentialStore("agy", path).save(json.dumps(agy_bundle(expiry)).encode())
    return path


def fake_agy(tmp_path, body):
    executable = tmp_path / "agy"
    executable.write_text(f"#!{sys.executable}\n" + body)
    executable.chmod(0o700)
    return executable


def agy_stream(*, status="SUCCESS", usage=None):
    return [
        {"event": "init", "conversation_id": "synthetic-id", "init": {}},
        {
            "event": "result",
            "result": {
                "conversation_id": "synthetic-id",
                "status": status,
                "response": "FIRM_OK",
                "usage": usage,
            },
        },
    ]


def encode(events):
    """AGY's newline-delimited JSON output for ``events``."""
    return "\n".join(json.dumps(event) for event in events) + "\n"


AGY_QUOTA_SENTENCE = (
    "Individual quota reached. Please upgrade your subscription to increase your limits. "
    "Resets in {wait}."
)


def agy_quota_stream(error=None, *, status="ERROR", response=""):
    error = AGY_QUOTA_SENTENCE.format(wait="106h1m57s") if error is None else error
    events = agy_stream(status=status)
    events.insert(
        1,
        {
            "event": "step_update",
            "step_update": {"conversation_id": "synthetic-id", "step_type": "error_message"},
        },
    )
    events[-1]["result"].update(
        error=error, response=response, finished_reason="error", num_turns=1
    )
    return events


def sample_invocation(*, context=None, token="activation-secret", session_id=None):
    """A founder's birth invocation, or one carrying ``context`` with the mandate added."""
    if context is not None:
        context = {
            "mandate": {"body": "Build the firm.", "author_id": "owner", "revision": 0},
            **context,
        }
    return Invocation(
        activation_id=str(uuid4()),
        employee_id="founder",
        token=token,
        session_id=session_id or str(uuid4()),
        context=context
        or {
            "employee_id": "founder",
            "address": "founder",
            "manager_id": "owner",
            "mandate_revision": 0,
            "mandate": {"revision": 0, "author_id": "owner", "body": "Build the firm."},
            "birth": True,
            "fresh_session": True,
            "workspace_references": {
                "private": "/home/agent", "scratch": "/home/agent/scratch",
                "workspace": "/work",
                "shared": "/shared",
                "drive": "/drive",
                "organization": "/org",
            },
            "execution_profiles": ["codex-heavy", "claude-heavy"],
            "inbox": {"messages": [], "count": 0},
        },
    )


CONSOLE_HOST = "127.0.0.1:8765"
CONSOLE_ORIGIN = f"http://{CONSOLE_HOST}"


def console_login(app):
    """A console client unlocked with the app's key, holding a strict session cookie."""
    client = TestClient(app, base_url=CONSOLE_ORIGIN)
    response = client.get(f"/unlock/{app.state.console_key}", follow_redirects=False)
    assert response.status_code == 303
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=strict" in response.headers["set-cookie"]
    assert client.get("/api/session").status_code == 200
    return client


def console_system(tmp_path):
    """A firm with its founder and one hired analyst, and a console app over it."""
    runtime = make_runtime(tmp_path)
    analyst = runtime.lifecycle.hire(
        FOUNDER_ID, "analyst", "Own analyst tasks.", "default", request_id="hire-analyst"
    )["employee_id"]
    app = build_console_app(runtime, allowed_host=CONSOLE_HOST)
    return runtime, FOUNDER_ID, analyst, app


def console_post(client, path, value):
    """A console mutation carrying the exact origin and fetch markers the console requires."""
    return client.post(
        path,
        headers={
            "Origin": CONSOLE_ORIGIN,
            "Sec-Fetch-Site": "same-origin",
        },
        json=value,
    )


def analysis_system(tmp_path):
    """A four-slot codex firm on a settable clock, and an analysis reader on the same clock.

    Returns ``(runtime, now, reader)``; assign ``now[0]`` to move both clocks.
    """
    now = [1000.0]
    runtime = make_runtime(
        tmp_path,
        {
            "max_active": 4,
            "staffing": False,
            "founder_profile": "main",
            "accounts": {"a": {"provider": "codex", "max_active": 4, "auth_file": "/secret/auth"}},
            "profiles": {
                "main": {
                    "provider": "codex",
                    "model": "captured-model",
                    "effort": "low",
                    "accounts": ["a"],
                    "context_window": 10000,
                    "handoff_reserve": 5000,
                }
            },
        },
        name="analysis-test",
        mandate="Build things",
        store=Store(FirmDirectory(tmp_path), clock=lambda: now[0]),
    )
    return runtime, now, AnalysisReader(runtime.store.path, clock=lambda: now[0])


def start_and_admit(runtime):
    """Start the firm and begin the next admitted activation."""
    runtime.start()
    return start_activation(runtime)


def analysis_read(reader, section=None, **kwargs):
    """One analysis section over a window wide enough for every test clock."""
    return reader.read(section, from_at=0, until=10000, **kwargs)


def store_dump(runtime):
    with runtime.store.read() as db:
        return list(db.iterdump())


class FakeSandbox:
    def __init__(self, root):
        self.config = Config(root=root)
        self.config.root.mkdir(parents=True, exist_ok=True)
        self.config.root.chmod(0o700)
        tree = root / "tree"
        tree.mkdir(exist_ok=True)
        self.file_server = FileServer(self.config, local_runner(tree))
        self.file_server.start()
        self.file_server.tree = tree
        self.runtime_id = uuid4().hex[:16]
        self.mac = None
        self.live = False
        self.invocations = {}
        self.specs = {}
        # What the real Sandbox reports, by the test's choice: ``unavailable``, a control
        # channel that does not answer; ``silent``, a guest controller that never replies;
        # ``refuse_stop``, a run that outlives its stop; ``cleanup_fails``, a stop whose
        # guest settlement fails.
        self.unavailable = False
        self.silent = False
        self.refuse_stop = False
        self.cleanup_fails = False
        self.refuse_down = False
        self.start_error_after_create = False
        self.block_up = False
        self.up_started = threading.Event()
        self.release_up = threading.Event()
        self.block_start = False
        self.resurrect_on_release = False
        self.start_created = threading.Event()
        self.release_start = threading.Event()
        self.stops = []
        self.disposals = []
        self.retirements = []
        self.force_downs = 0
        self.usage = None
        self.ended = {}
        self.status_calls = 0
        self.inventory_calls = 0
        self.log_calls = []
        self.allowed_hosts = []

    def _require_settled(self, role_id, action):
        """Like ``Sandbox``: a role with a run still running or unresolved is refused."""
        self._answer()
        if any(
            state[0].role_id == role_id and state[1] for state in self.invocations.values()
        ):
            raise RequestRefused(f"Stop and resolve a role's runs before {action}")

    def dispose(self, role_id):
        self._require_settled(role_id, "disposal")
        self.disposals.append(role_id)
        return {"disposed": role_id, "reclaim": {"categories": {}}}

    def retire(self, role_id):
        self._require_settled(role_id, "retirement")
        self.retirements.append(role_id)
        self.file_server.retire_role(role_id)

    def set_allowed_hosts(self, hosts):
        self.allowed_hosts = list(hosts)

    def layout(self, role_id):
        return Layout()

    def identity(self):
        return self.runtime_id

    # A firm without a Mac, answering as ``Sandbox`` does then.

    def mac_acquire(self, role_id, activation_id, *, station=None, commit=None):
        return {"status": "unavailable", "reason": "no_mac"}

    def mac_release(self, lease_id):
        raise RequestRefused(NO_MAC)

    def mac_status(self):
        return {"configured": False, "enrolled": False, "stations": []}

    def mac_connect(self, lease_id):
        raise RequestRefused(NO_MAC)

    def up(self):
        self.up_started.set()
        if self.block_up:
            self.release_up.wait(timeout=5)
        self.live = True

    def down(self, *, expected_runs=(), force=False):
        if force:
            self.force_downs += 1
        else:
            assert all(not self.status(run)["running"] for run in expected_runs)
        if not self.refuse_down:
            self.live = False
            if force:
                for state in self.invocations.values():
                    state[1], state[3] = False, 137

    def infrastructure_status(self):
        return {"running": self.live}

    def start(self, spec):
        run = Run(spec.role_id, spec.run_id, f"{len(self.invocations) + 1:064x}")
        self.invocations[spec.run_id] = [run, True, b"", None]
        self.specs[spec.run_id] = spec
        self.start_created.set()
        if self.block_start:
            self.release_start.wait(timeout=5)
            if self.resurrect_on_release:
                self.live = True
                self.invocations[spec.run_id][1] = True
        if self.start_error_after_create:
            raise SandboxUnavailable("guest controller disconnected after create")
        return run

    def _status(self, state):
        return {
            "running": state[1],
            "exit_code": state[3],
            "usage": self.usage,
            "log_bytes": len(state[2]),
            "ended": self.ended.get(state[0].run_id, time.time()),
        }

    def _answer(self):
        """What ``Sandbox`` raises when its control channel does not answer, or its
        guest controller does not reply in time (``silent``)."""
        if self.unavailable:
            raise SandboxUnavailable("engine unavailable")
        if self.silent:
            raise SandboxUnavailable("Guest controller reply deadline exceeded")

    def _current(self, run):
        current = self.invocations.get(run.run_id)
        if current is None or current[0] != run:
            raise RequestRefused("No such run in this VM generation")
        return current

    def status(self, run, *, timeout=120):
        self._answer()
        current = self._current(run)
        self.status_calls += 1
        return self._status(current)

    def inventory(self):
        self._answer()
        self.inventory_calls += 1
        return {
            run_id: (state[0], self._status(state))
            for run_id, state in self.invocations.items()
        }

    def stop(self, run, timeout=STOP_TIMEOUT):
        # Like ``Sandbox.stop``: a bound the guest's settlement could never answer within
        # is the caller's error.
        if not isinstance(timeout, (int, float)) or not (
            linux_vm_guest.SETTLE_TIMEOUT <= timeout < float("inf")
        ):
            raise ValueError("Stop timeout must be finite and at least the guest's to settle")
        self.stops.append(run)
        self._answer()
        current = self._current(run)
        if self.cleanup_fails:
            raise RunUnsettled("The guest did not settle the run: Role slice stop did not complete")
        if not self.refuse_stop and current[1]:
            current[1], current[3] = False, 137
        # Like ``Sandbox.stop``: a run still running or a cleanup still unresolved is
        # raised, never returned as a status.
        result = self.status(run)
        if result["running"]:
            raise RunUnsettled("Role is still running")
        if result.get("unresolved"):
            raise RunUnsettled("Role cleanup remains unresolved; restart or replace the VM")
        return result

    def remove(self, run):
        self._answer()
        state = self._status(self._current(run))
        if state["running"] or state.get("unresolved"):
            raise RequestRefused("Stop and resolve a run before removing it")
        del self.invocations[run.run_id]

    def logs(self, run, *, offset=0, until=None):
        self._answer()
        self.log_calls.append((run.run_id, offset))
        return self._current(run)[2][offset:until]

    def finish(self, run_id, output, exit_code):
        """The run wrote ``output`` and exited with ``exit_code``."""
        self.invocations[run_id][1:] = [False, output, exit_code]

    def complete(self, run_id, *, success=True, session="native-session"):
        state = self.invocations[run_id]
        state[1:] = [
            False,
            json.dumps({"success": success, "session": session}).encode(),
            0 if success else 1,
        ]

    def gate_refused(self, run_id):
        self.invocations[run_id][1:] = [
            False,
            json.dumps({"error": "activation_gate"}).encode(),
            70,
        ]


class FakeNetwork:
    """The sandbox's network surface, in the shapes ``firm_sandbox.Sandbox`` returns.

    ``egress`` is the Linux proxy's tally (``entries``, ``overflow``, ``live``); the firm
    view tags each entry with its ``vm`` as the real ``network_status`` does. Hosts are
    checked with the sandbox's own validator, so a grant the sandbox would refuse fails.
    """

    def __init__(self, baseline=()):
        self.baseline = list(baseline)
        self.granted = []
        self.writes = []
        # False: succeed. True: refuse before any VM changed. "applied": raise after the new
        # list reached a VM and the sandbox's restore did not take, so it is live anyway.
        self.fail = False
        self.enabled = True
        self.mode = "enforce"
        self.egress = {"live": True, "entries": [], "overflow": 0}

    def granted_hosts(self):
        return list(self.granted)

    def set_allowed_hosts(self, hosts):
        hosts = host_entries(hosts)
        if self.fail == "applied":
            self.writes.append(list(hosts))
            self.granted = list(hosts)
            raise SandboxUnavailable("Allowed hosts change incomplete: mac: not confirmed")
        if self.fail:
            raise SandboxUnavailable("Allowed hosts change incomplete: linux: not confirmed")
        self.writes.append(list(hosts))
        self.granted = list(hosts)
        return {"hosts": list(hosts)}

    def set_network_enabled(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("Egress control requires a boolean")
        self.enabled = enabled
        return {"linux": {"egress": enabled, "live": False}}

    def network_status(self):
        linux = {
            "enabled": self.enabled,
            "egress": self.egress,
            "traffic": {"live": self.egress["live"], "egress": self.enabled, "destinations": []},
        }
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "allowed_hosts": [
                *({"host": host, "source": "baseline"} for host in self.baseline),
                *({"host": host, "source": "granted"} for host in self.granted),
            ],
            "egress": {
                "live": self.egress["live"],
                "entries": [{**entry, "vm": "linux"} for entry in self.egress["entries"]],
                "overflow": self.egress["overflow"],
            },
            "vms": {"linux": linux},
        }


class FakeProvider:
    name = "test"
    model = "test"

    def __init__(self):
        self.resumed = []
        self.requests = []
        self.setup_error = None

    def validate_credentials(self):
        return None

    def build_spec(self, request, *, layout):
        if self.setup_error:
            raise RuntimeError(self.setup_error)
        self.requests.append(request)
        self.resumed.append(request.provider_session_id)
        return RunSpec(
            request.role_id,
            ("analyst",),
            run_id=request.run_id,
            secrets={"activation-token": request.invocation.token.encode()},
        )

    def build_summary_spec(self, request, layout):
        raise NotImplementedError("role fake has no isolated runner")

    def parse_summary(self, logs, exit_code):
        raise NotImplementedError("role fake has no isolated runner")

    def parse_usage(self, logs):
        return None

    def parse_tool_calls(self, logs):
        return {}

    def parse_subscription(self, logs):
        return None

    def parse_result(self, logs, exit_code):
        result = json.loads(logs or b"{}")
        success = exit_code == 0 and result.get("success", False)
        return ProviderResult(
            result.get("session"),
            success,
            None,
            None if success else provider_error(result.get("error", "process_exit"), exit_code),
        )


def provider_error(kind, exit_code=1, **fields):
    """A ``ProviderError`` of ``kind``; ``fields`` set its category, code or retry time."""
    return ProviderError(
        kind=kind,
        category=fields.pop("category", "unknown"),
        message=f"test provider: {kind}",
        exit_code=exit_code,
        **fields,
    )


class ChooserRunner:
    """An isolated runner that answers each staffing turn with ``reply(prompt)`` as JSON.

    The turn goes through the firm's real isolated path: reservation, slots and its
    ``summary_runs`` record. An exception from ``reply`` fails the turn as a provider
    error, so the hire's decision records ``provider_error``.
    """

    def __init__(self, reply):
        self.reply = reply
        self.requests = []

    def start(self, request):
        self.requests.append(request)
        return request

    def wait(self, handle, timeout):
        return SummaryOutput(encoded(self.reply(handle.prompt)))

    def stop(self, handle):
        return True


def use_chooser(runtime, reply):
    """Answer the firm's staffing turns with ``reply(prompt)``; returns the installed runner."""
    runtime.summary_service.provider = ChooserRunner(reply)
    return runtime.summary_service.provider


def summary_snapshot():
    participants = [{"employee_id": "a"}]
    rows = [
        {
            "message_id": "m1",
            "sequence": 1,
            "participants_json": json.dumps(participants),
            "body": "body",
        }
    ]
    return select_context(
        rows,
        "c1",
        envelope=lambda value: {
            "message_id": value["message_id"],
            "participants": json.loads(value["participants_json"]),
            "body": value["body"],
        },
    )


def make_runtime(
    tmp_path, config=None, *, name="test", mandate="Build useful things.", clock=time.time,
    store=None, start=False,
):
    """An initialized firm on a scratch store under ``tmp_path``; ``start`` also starts it.

    ``config`` defaults to one ``default`` profile with two active roles and no staffing.
    ``store`` replaces the scratch store (which ``clock`` then no longer applies to).
    """
    if config is None:
        config = {
            "max_active": 2,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {"default": {}},
        }
    if store is None:
        store = Store.scratch(tmp_path / "firm.sqlite3", clock=clock)
    runtime = Runtime(store)
    runtime.lifecycle.initialize(name, mandate, config)
    if start:
        runtime.start()
    return runtime


def telemetry_runtime(tmp_path, *, clock=lambda: 1000.0, context_window=10_000):
    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3", clock=clock))
    profile = {"handoff_reserve": 1000}
    if context_window is not None:
        profile = {
            "context_window": context_window,
            "context_advisory_fraction": 0.6,
            "handoff_reserve": 1_000,
        }
    runtime.lifecycle.initialize(
        "test",
        "Build useful things.",
        {
            "max_active": 2,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {"default": profile},
        },
    )
    runtime.start()
    return runtime


def start_activation(runtime):
    invocation = runtime.admit()
    assert invocation is not None
    runtime.mark_started(invocation.activation_id)
    return invocation


def request_firm(tmp_path, clock, baseline=()):
    """A started firm with a founder running, a fake sandbox and a recording notifier."""
    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3", clock=clock))
    runtime.lifecycle.initialize(
        "test",
        "Build useful things.",
        {"max_active": 2, "staffing": False, "founder_profile": "default",
         "profiles": {"default": {}}},
    )
    runtime.start()
    founder = runtime.admit()
    runtime.mark_started(founder.activation_id)
    runtime.hosts.sandbox = FakeNetwork(baseline)
    posted = []
    runtime.messaging.notifier = OwnerNotifier(
        runner=posted.append, clock=clock, platform="darwin"
    )
    runtime.posted = posted
    return runtime, founder


def hire_running(runtime, founder, slug):
    runtime.lifecycle.hire(founder.employee_id, slug, "Work", "default", request_id=f"h-{slug}")
    return start_activation(runtime)


def rows(runtime, sql, *args):
    with runtime.store.read() as db:
        return [dict(row) for row in db.execute(sql, args)]


def request_events(runtime):
    return [
        (row["kind"], json.loads(row["payload_json"]))
        for row in rows(
            runtime,
            "SELECT kind,payload_json FROM analysis_events WHERE kind LIKE 'request.%' "
            "ORDER BY sequence",
        )
    ]


def mail_to(runtime, employee_id):
    return rows(
        runtime,
        "SELECT m.author_id,m.subject,m.body,d.scheduling_ready_at FROM messages m "
        "JOIN message_deliveries d USING(message_id) WHERE d.employee_id=? ORDER BY m.sequence",
        employee_id,
    )


def provider_usage(current, *, high=None, compactions=0, native_window=12_000, inputs=100):
    return ProviderUsage(
        current_context_tokens=current,
        high_water_context_tokens=current if high is None else high,
        provider_context_window=native_window,
        input_tokens=inputs,
        cached_input_tokens=20,
        output_tokens=10,
        reasoning_output_tokens=5,
        native_compactions=compactions,
        source="test_provider",
    )


MCP_BASE_URL = "http://firm.test"
MCP_ALLOWED = {
    "allowed_hosts": ["firm.test"],
    "allowed_origins": [MCP_BASE_URL],
}


@asynccontextmanager
async def mcp_session(app, token):
    """An initialized MCP client session to ``app`` over in-process streamable HTTP."""
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": f"Bearer {token}", "Origin": MCP_BASE_URL}
    async with httpx.AsyncClient(
        transport=transport, base_url=MCP_BASE_URL, headers=headers
    ) as client:
        async with streamable_http_client(f"{MCP_BASE_URL}/mcp", http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield session


STUB_CREDENTIAL_MIRROR = """\
import os


class MirrorUnavailable(Exception):
    pass


class CredentialMirror:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def run_claude(command, path, *, env=None):
    os.execvpe(command[0], command, os.environ if env is None else env)
"""


def stage_stub_credential_mirror(directory):
    """Stage a guest ``credential-mirror`` that keeps nothing current, for launcher tests.

    Every launcher runs under the mirror; this one only enters and leaves, and its
    ``run_claude`` execs the command directly.
    """
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    (directory / "credential-mirror").write_text(STUB_CREDENTIAL_MIRROR)
    return directory

# ---- the sandbox's Mac lease surface, as the runtime's MacLease reaches it -----------

LEASE = {
    "ssh_host": "127.0.0.1",
    "user": "firmstation1",
    "drive": "/Users/firmstation1/drive",
    "project_dir": "/Users/firmstation1/drive/org/founder/work",
    "scratch": "/Users/firmstation1/scratch",
}
CLEAN = {name: {"ok": True} for name in
         ("access_revoked", "work_stopped", "drive_detached", "desktop_usable")}
GIB = 1 << 30
# Distinct so a test can tell the acquire and release readings apart.
ACQUIRE_DISK = {"free_bytes": 60 * GIB, "total_bytes": 100 * GIB}
RELEASE_DISK = {"free_bytes": 30 * GIB, "total_bytes": 100 * GIB}
ACQUIRE_RECLAIMED = 2 * GIB
RELEASE_RECLAIMED = 5 * GIB


def endpoint(lease_id, station):
    """What a granted lease returns: the station's own SSH port, key and disk evidence."""
    user = f"firmstation{station}"
    paths = {
        "user": user,
        "drive": f"/Users/{user}/drive",
        "project_dir": f"/Users/{user}/drive/org/founder/work",
        "scratch": f"/Users/{user}/scratch",
    }
    return {**LEASE, **paths, "lease_id": lease_id, "station": station, "ssh_port": 2221 + station,
            "key_path": f"/state/credentials/mac-{lease_id}",
            "disk": ACQUIRE_DISK, "disk_reclaimed": ACQUIRE_RECLAIMED}


class FakeHelper:
    def __init__(self, lease_id, apps=None, adopted=False):
        self.lease_id = lease_id
        # The lease's applications: the helper keeps them across connections,
        # so a relay opened after this one's deadline adopts the same open applications.
        self.apps = [] if apps is None else apps
        self.adopted = adopted
        self.calls = []
        self.closed = False
        self.fail = False
        self.expired = False
        self.answers = {}
        self.entered = threading.Event()
        self.hold = None  # an event the next request waits on, for the concurrency test

    def usable(self):
        return not self.closed and not self.expired

    def request(self, op, **arguments):
        self.calls.append((op, arguments))
        self.entered.set()
        if self.hold is not None:
            self.hold.wait(timeout=5)
        if self.fail:
            raise SandboxUnavailable("FakeStation helper disconnected")
        if op in self.answers:
            return self.answers[op]
        if op == "launch_app":
            self.apps.append(arguments["path"])
        if op == "release":
            self.apps.clear()
        if op == "status":
            return {
                "status": "ok",
                "ready": True,
                "lease_bound": True,
                "clean": True,
                "configured_control_uid": 501,
                "configured_station_uid": 502,
                "session": {
                    "uid": 502,
                    "gui_uid": 502,
                    "console_uid": 501,
                    "login_done": True,
                    "screen_locked": False,
                },
            }
        if op == "release":
            return {"status": "ok", "clean": True}
        return {"status": "ok", "pid": 123}

    def bind_lease(self):
        self.calls.append(("bind_lease", {}))
        return {"lease_bound": True, "status": "ok"}

    def close(self):
        self.closed = True


class FakeStation:
    """One station: its lease record and its dirty marker."""

    def __init__(self, number):
        self.station = number
        self.record = None
        self.held = False
        self.dirty = False

    def status(self):
        record = self.record or {}
        return {
            "station": self.station,
            "configured": True,
            "enrolled": True,
            "held": self.held,
            "lease_id": record.get("lease_id"),
            "holder": record.get("role_id"),
            "since": record.get("since"),
            "dirty": not self.held and (self.dirty or self.record is not None),
        }


class FakeMacs:
    """The sandbox facade: it picks the station, and routes release and connect itself."""

    def __init__(self, count):
        self.stations = [FakeStation(number) for number in range(1, count + 1)]
        self.calls = []
        self.next_id = 0
        self.release_result = {
            "clean": True, "checks": CLEAN, "disk": RELEASE_DISK,
            "disk_reclaimed": RELEASE_RECLAIMED,
        }
        self.acquire_disk = ACQUIRE_DISK
        self.acquire_reclaimed = ACQUIRE_RECLAIMED
        self.disk_refusals = []  # full stations the sandbox passed over before granting
        self.helpers = []
        self.lease_apps = {}  # lease_id -> its open applications
        self.acquire_error = None
        self.release_error = None
        self.connect_error = None
        self.written = []
        self.write_error = None
        self.acquire_hold = None  # an event acquire waits on, for the concurrency tests
        self.acquire_entered = threading.Event()

    # -- the station the caller means

    def station(self, number):
        return self.stations[number - 1]

    def of(self, lease_id):
        return next(
            (s for s in self.stations
             if s.record is not None and s.record["lease_id"] == lease_id),
            None,
        )

    def helper(self, lease_id):
        return next(h for h in self.helpers if h.lease_id == lease_id and not h.closed)

    def recover(self, number):
        station = self.station(number)
        station.record, station.dirty = None, False

    # -- the calls the runtime is given

    def write_work_file(self, employee_id, directory, name, data):
        if self.write_error:
            raise self.write_error
        self.written.append((employee_id, directory, name, data))
        return f"org/founder/work/{directory}/{name}"

    def acquire(self, employee_id, activation_id, *, commit):
        """As the sandbox's: ``commit`` is the lease's last step, and its failure unwinds it."""
        self.calls.append(("acquire", employee_id, activation_id))
        self.acquire_entered.set()
        if self.acquire_hold is not None:
            self.acquire_hold.wait(timeout=5)
        if self.acquire_error:
            raise self.acquire_error
        free = [s for s in self.stations if s.record is None and not s.dirty]
        if not free:
            if any(s.held for s in self.stations):
                raise RequestRefused("Every Mac station is leased", code=STATION_BUSY)
            raise RequestRefused(
                "The Mac station needs a verified release or owner recovery",
                code=NEEDS_RECOVERY,
            )
        station = free[0]
        self.next_id += 1
        lease_id = f"{self.next_id:032x}"
        station.record = {"lease_id": lease_id, "role_id": "r-" + employee_id, "since": 100.0}
        station.held = station.dirty = True
        refusals = list(self.disk_refusals)
        granted = {**endpoint(lease_id, station.station), "disk": self.acquire_disk,
                   "disk_reclaimed": self.acquire_reclaimed, "disk_refusals": refusals}
        try:
            commit(granted)
        except BaseException as exc:
            self.calls.append(("unwound", lease_id))
            station.record, station.held, station.dirty = None, False, False
            exc.disk_refusals = refusals
            raise
        return granted

    def release(self, lease_id):
        self.calls.append(("release", lease_id))
        if self.release_error:
            raise self.release_error
        # The station's release reaches the helper, which releases the lease binding.
        self.lease_apps.pop(lease_id, None)
        station = self.of(lease_id)
        if station is None:
            return {"status": "ok", "lease_id": lease_id, "gone": True}
        result = {"status": "ok", "lease_id": lease_id, **self.release_result}
        # The lock is dropped either way; an unclean release keeps record and marker.
        station.held = False
        if result["clean"]:
            station.record, station.dirty = None, False
        return result

    def status(self):
        return {
            "configured": True,
            "enrolled": True,
            "stations": [station.status() for station in self.stations],
        }

    def connect(self, lease_id):
        station = self.of(lease_id)
        if station is None or not station.held:
            raise RequestRefused("The Mac lease is not held", code=LEASE_NOT_HELD)
        if self.connect_error:
            raise self.connect_error
        # The binding names the lease, so a reopened connection adopts its tracked applications.
        adopted = lease_id in self.lease_apps
        helper = FakeHelper(lease_id, self.lease_apps.setdefault(lease_id, []), adopted=adopted)
        self.helpers.append(helper)
        return helper
