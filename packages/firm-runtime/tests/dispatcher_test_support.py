"""Fixture and helpers shared by the sandbox dispatcher test files."""

import pytest
from runtime_test_support import FakeProvider, FakeSandbox, make_runtime

from firm_runtime.sandbox_dispatcher import SandboxDispatcher
from firm_runtime.store import Store


def dispatcher_runtime(tmp_path):
    """The firm every dispatcher test hosts: two active roles on one ``codex`` profile."""
    return make_runtime(
        tmp_path,
        {
            "max_active": 2,
            "staffing": False,
            "founder_profile": "codex",
            "profiles": {"codex": {}},
        },
        mandate="Do useful work",
        store=Store.scratch(tmp_path / "runtime" / "firm.sqlite3"),
    )


@pytest.fixture
def system(tmp_path):
    return dispatcher_runtime(tmp_path), FakeSandbox(tmp_path / "sandbox"), FakeProvider()


def host(system):
    runtime, box, provider = system
    return SandboxDispatcher(runtime, box, {"codex": provider}, mcp_url="http://127.0.0.1:9000/mcp")


def launch(dispatcher, runtime):
    (invocation,) = dispatcher.tick()
    for future in dispatcher._launches.values():
        future.result(timeout=2)
    # Simulate the guest launcher's authenticated handshake, not an owner-side start guess.
    runtime.begin_execution(invocation.token)
    dispatcher.tick()
    return invocation


def usage_row(runtime):
    with runtime.store.read() as db:
        return dict(
            db.execute("SELECT memory_peak_bytes,cpu_usec,oom_kills FROM sandbox_runs").fetchone()
        )
