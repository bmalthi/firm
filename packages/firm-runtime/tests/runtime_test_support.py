"""Reusable behavior fakes and builders for runtime tests.

Keep helpers here independent of test modules so tests do not rely on pytest's
collection order or expose another test's private setup as an implicit API.
"""

import json
import os
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from starlette.testclient import TestClient

from firm_runtime import agy_auth
from firm_runtime.analysis import AnalysisReader
from firm_runtime.console import build_console_app
from firm_runtime.credential_store import CredentialStore
from firm_runtime.lifecycle import FOUNDER_ID
from firm_runtime.notify import OwnerNotifier
from firm_runtime.provider_contract import Invocation, ProviderUsage
from firm_runtime.runtime import Runtime
from firm_runtime.store import Store
from firm_runtime.summary_context import select_context
from firm_sandbox import Config, Layout, Run, RunSpec
from firm_sandbox import linux_vm_guest as guest
from firm_sandbox.file_server import FileServer
from firm_sandbox.models import host_entries

# Sanitized AGY protocol streams, shipped with this package's sdist.
AGY_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "agy"


class _LocalFilePrivileged(guest.Privileged):
    """The guest's privileged steps recorded, never run, for file steps on a local tree.

    Accounts a recorded ``useradd`` creates are visible to later lookups, ``mount`` and
    ``umount`` decide what is mounted, ownership set through ``chown`` is what ``owner``
    reports, and ``smbstatus`` reports no open session.
    """

    def __init__(self):
        super().__init__()
        self.accounts = {}
        self.mounts = set()
        self.owned = {}

    def run(self, argv, *, input=None, env=None, check=True, timeout=None, pass_fds=()):
        argv = [str(item) for item in argv]
        self.commands.append(argv)
        output = '{"sessions": {}}' if argv[0] == "smbstatus" else ""
        if argv[0] == "useradd":
            name = argv[-1]
            uid = int(argv[argv.index("-u") + 1]) if "-u" in argv else 65533
            self.accounts[name] = SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=uid, pw_dir="")
        elif argv[0] == "mount":
            self.mounts.add(argv[-1])
        elif argv[0] == "umount":
            self.mounts.discard(argv[-1])
        return subprocess.CompletedProcess(argv, 0, output, output)

    def lookup(self, *, name=None, uid=None):
        for entry in self.accounts.values():
            if entry.pw_name == name or entry.pw_uid == uid:
                return entry
        return None

    def chown(self, fd, uid, gid):
        self.owned[os.fstat(fd).st_ino] = uid

    def owner(self, fd):
        return self.owned.get(os.fstat(fd).st_ino, 0)

    def mounted(self, point):
        return point in self.mounts

    @contextmanager
    def as_user(self, info):
        yield


def local_runner(root: Path):
    """A ``FileServer`` runner doing the guest controller's file steps on a local tree."""
    recorder = _LocalFilePrivileged()  # Accounts persist across calls, as in a guest.

    def run(request: dict) -> list[dict]:
        previous, samba = guest.privileged, guest.SMB_CONF
        guest.privileged, guest.SMB_CONF = recorder, Path(root) / "smb.conf"
        try:
            return guest.files({**request, "root": str(root)})
        finally:
            guest.privileged, guest.SMB_CONF = previous, samba

    return run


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
        store=Store(tmp_path / "durable" / "firm.sqlite3", clock=lambda: now[0]),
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
        self.unavailable = False
        self.refuse_stop = False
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

    def dispose(self, role_id):
        self.disposals.append(role_id)
        return {"disposed": role_id, "reclaim": {"categories": {}}}

    def retire(self, role_id):
        self.retirements.append(role_id)
        self.file_server.retire_role(role_id)

    def set_allowed_hosts(self, hosts):
        self.allowed_hosts = list(hosts)

    def layout(self, role_id):
        return Layout()

    def identity(self):
        return self.runtime_id

    def mac_acquire(self, role_id, activation_id):
        raise RuntimeError("The Mac lease is not exercised by this fixture")

    def mac_release(self, lease_id):
        return {"status": "ok", "lease_id": lease_id, "gone": True}

    def mac_status(self):
        return {"configured": False, "enrolled": False, "stations": []}

    def mac_connect(self, lease_id):
        raise RuntimeError("The Mac lease is not exercised by this fixture")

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
            raise OSError("guest controller disconnected after create")
        return run

    def _status(self, state):
        return {
            "running": state[1],
            "exit_code": state[3],
            "usage": self.usage,
            "log_bytes": len(state[2]),
            "ended": self.ended.get(state[0].run_id, time.time()),
        }

    def status(self, run):
        if self.unavailable:
            raise OSError("engine unavailable")
        current = self.invocations[run.run_id]
        assert current[0] == run
        self.status_calls += 1
        return self._status(current)

    def inventory(self):
        if self.unavailable:
            raise OSError("engine unavailable")
        self.inventory_calls += 1
        return {
            run_id: (state[0], self._status(state))
            for run_id, state in self.invocations.items()
        }

    def stop(self, run, timeout=0):
        self.stops.append(run)
        if not self.refuse_stop:
            self.invocations[run.run_id][1] = False
            self.invocations[run.run_id][3] = 137
        return self.status(run)

    def logs(self, run, *, offset=0, until=None):
        self.log_calls.append((run.run_id, offset))
        return self.invocations[run.run_id][2][offset:until]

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
            raise RuntimeError("Allowed hosts change incomplete: mac: not confirmed")
        if self.fail:
            raise RuntimeError("Allowed hosts change incomplete: linux: not confirmed")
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
        return SimpleNamespace(
            provider_session_id=result.get("session"),
            success=exit_code == 0 and result.get("success", False),
            error=SimpleNamespace(kind=result.get("error", "process_exit")),
        )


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


def run_claude(command, path):
    os.execvpe(command[0], command, os.environ)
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
