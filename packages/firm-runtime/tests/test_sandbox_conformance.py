"""One contract for the Sandbox operations the runtime uses, held by both implementations.

Every dispatcher test runs on ``FakeSandbox``, and every Mac lease test on ``FakeMacs``.
Each test here runs twice: on the fake, and on the real ``Sandbox`` over VMs whose guest
controllers run in this process (``simulated_sandbox``, and ``simulated_firm`` for a firm
with a Mac), so what the fakes answer and raise cannot drift from what the runtime meets
in a firm: the run operations, a role's disposal and retirement, a guest that does not
reply in time, the Mac lease surface of a firm without a Mac, and the leases, releases
and helper connections of a firm with one.
"""

import inspect

import pytest
from runtime_test_support import FakeMacs, FakeSandbox, make_runtime

from firm_runtime.errors import FirmError
from firm_runtime.sandbox_dispatcher import SandboxDispatcher
from firm_sandbox import (
    Organization,
    RequestRefused,
    Run,
    RunSpec,
    RunUnsettled,
    Sandbox,
    SandboxError,
    SandboxUnavailable,
)
from firm_sandbox import linux_vm_guest as guest_controller
from firm_sandbox.errors import LEASE_NOT_HELD, STATION_BUSY
from firm_sandbox.guest_control import RequestNotSent
from tools.test_support.linux_stand_in import simulated_sandbox
from tools.test_support.mac_stand_in import simulated_firm


class _Fake:
    """Drives ``FakeSandbox`` into each state through the knobs the dispatcher tests use."""

    def __init__(self, box):
        self.box = box

    def start(self, role):
        return self.box.start(RunSpec(role, ("work",), run_id=f"run-{role}"))

    def finish(self, run, output, code):
        self.box.finish(run.run_id, output, code)

    def outlive_stops(self, run):
        self.box.refuse_stop = True

    def fail_cleanup(self):
        self.box.cleanup_fails = True

    def lose(self, how):
        self.box.unavailable = True

    def go_silent(self):
        self.box.silent = True


class _Real:
    """Drives the real ``Sandbox`` into each state through its simulated guest."""

    def __init__(self, box, guest, monkeypatch):
        self.box, self.guest, self.patch = box, guest, monkeypatch

    def start(self, role):
        run = self.box.start(RunSpec(role, ("work",), run_id=f"run-{role}"))
        self.guest.role_process(run.run_id)
        return run

    def finish(self, run, output, code):
        self.guest.role_process(run.run_id).exit(output, code)
        self.guest.supervisors[run.run_id].join(10)

    def outlive_stops(self, run):
        # The guest gives up on the slice within its settlement budget, here shorter
        # than the stop's own wait, and refuses the stop.
        self.patch.setattr(guest_controller, "SETTLE_TIMEOUT", 0.2)
        self.guest.unkillable.add(run.run_id)

    def fail_cleanup(self):
        self.guest.slice_stop_fails = True

    def lose(self, how):
        if how == "boundary":
            self.box.linux.network.enforced = False
        else:
            self.guest.lost = True

    def go_silent(self):
        self.guest.silent = True


@pytest.fixture(params=["fake", "real"])
def sandbox(request, tmp_path, monkeypatch):
    if request.param == "fake":
        box = FakeSandbox(tmp_path / "sandbox")
        box.up()  # The real one's VM is already booted.
        yield _Fake(box)
        return
    with simulated_sandbox(tmp_path, monkeypatch) as (box, guest):
        yield _Real(box, guest, monkeypatch)


def settled(info):
    return not info["running"] and not info.get("unresolved")


def test_a_started_run_is_running_in_the_inventory_and_its_status(sandbox):
    box = sandbox.box
    assert box.infrastructure_status()["running"] is True
    run = sandbox.start("r-alpha")
    entry, info = box.inventory()[run.run_id]
    assert entry == run
    assert info["running"] is True and not info.get("unresolved")
    assert info["log_bytes"] == 0
    assert box.status(run)["running"] is True


def test_an_exited_run_reports_its_exit_its_log_and_its_end(sandbox):
    box = sandbox.box
    run = sandbox.start("r-alpha")
    sandbox.finish(run, b"hello world\n", 3)
    for info in (box.status(run), box.inventory()[run.run_id][1]):
        assert settled(info)
        assert info["exit_code"] == 3
        assert info["log_bytes"] == len(b"hello world\n")
        assert isinstance(info["ended"], float)
    assert box.logs(run) == b"hello world\n"
    assert box.logs(run, offset=6, until=12) == b"world\n"


def test_a_stop_returns_the_settled_status_of_a_running_or_an_exited_run(sandbox):
    box = sandbox.box
    running, exited = sandbox.start("r-alpha"), sandbox.start("r-beta")
    sandbox.finish(exited, b"done\n", 0)
    stopped = box.stop(running)
    assert settled(stopped) and isinstance(stopped["exit_code"], int)
    assert settled(box.status(running))
    again = box.stop(exited)
    assert settled(again) and again["exit_code"] == 0


def test_a_stop_bounded_below_the_guests_settlement_is_the_callers_error(sandbox):
    run = sandbox.start("r-alpha")
    for timeout in (0, guest_controller.SETTLE_TIMEOUT - 1):
        with pytest.raises(ValueError):
            sandbox.box.stop(run, timeout=timeout)
    assert sandbox.box.status(run)["running"] is True


def test_a_run_that_outlives_its_stop_is_unsettled_and_still_running(sandbox):
    run = sandbox.start("r-alpha")
    sandbox.outlive_stops(run)
    with pytest.raises(RunUnsettled):
        sandbox.box.stop(run)
    assert sandbox.box.status(run)["running"] is True


def test_a_stop_whose_cleanup_fails_is_unsettled_and_the_run_unsettled(sandbox):
    run = sandbox.start("r-alpha")
    sandbox.fail_cleanup()
    with pytest.raises(RunUnsettled):
        sandbox.box.stop(run)
    assert not settled(sandbox.box.status(run))


@pytest.mark.parametrize("how", ["boundary", "connection"])
def test_a_channel_that_does_not_answer_is_unavailable_for_every_run_operation(sandbox, how):
    box = sandbox.box
    run = sandbox.start("r-alpha")
    sandbox.lose(how)
    for operation in (
        box.inventory,
        lambda: box.status(run),
        lambda: box.logs(run),
        lambda: box.stop(run),
        lambda: box.remove(run),
        lambda: box.dispose(run.role_id),
        lambda: box.retire(run.role_id),
    ):
        with pytest.raises(SandboxUnavailable) as raised:
            operation()
        # Never mistaken for this run's own state; a boundary already down sent nothing.
        assert type(raised.value) in {SandboxUnavailable, RequestNotSent}


def test_a_request_that_does_not_apply_is_refused(sandbox):
    box = sandbox.box
    run = sandbox.start("r-alpha")
    with pytest.raises(RequestRefused):
        box.remove(run)
    for stranger in (Run(run.role_id, run.run_id, "f" * 64), Run(run.role_id, "run-other",
                                                                   run.vm_generation)):
        with pytest.raises(RequestRefused):
            box.status(stranger)
    sandbox.finish(run, b"", 0)
    box.remove(run)
    assert run.run_id not in box.inventory()


def test_a_reply_that_does_not_come_in_time_is_unavailable(sandbox):
    run = sandbox.start("r-alpha")
    sandbox.go_silent()
    with pytest.raises(SandboxUnavailable, match="reply deadline") as raised:
        sandbox.box.status(run, timeout=0.3)
    assert type(raised.value) is SandboxUnavailable


def test_a_role_is_disposed_and_retired_only_once_its_runs_are_settled(sandbox):
    box = sandbox.box
    run = sandbox.start("r-alpha")
    for operation in (box.dispose, box.retire):
        with pytest.raises(RequestRefused, match="Stop and resolve"):
            operation("r-alpha")
    sandbox.finish(run, b"", 0)
    assert isinstance(box.dispose("r-alpha"), dict)
    box.retire("r-alpha")
    assert "r-alpha" in box.file_server.retired_roles()


def test_a_firm_without_a_mac_answers_the_lease_surface_the_runtime_uses(sandbox):
    box = sandbox.box
    committed = []
    assert box.mac_acquire("r-alpha", "activation-1", commit=committed.append) == {
        "status": "unavailable", "reason": "no_mac",
    }
    assert committed == []
    assert box.mac_status() == {"configured": False, "enrolled": False, "stations": []}
    for operation in (box.mac_release, box.mac_connect):
        with pytest.raises(RequestRefused, match="No Mac station is configured"):
            operation("0" * 32)


# ---- a firm with a Mac -----------------------------------------------------------------
#
# The runtime's Mac tests run on ``FakeMacs``, the lease surface ``MacLease`` is given.
# Each test here runs on it and on the real ``Sandbox`` over a Mac whose guest controller
# runs in this process (``simulated_firm``), reached as the dispatcher reaches it.

MAC_ROLES = ("r-alpha", "r-beta", "r-gamma")


class _FakeMacs:
    """Drives ``FakeMacs`` into each state through the knobs the Mac tests use."""

    def __init__(self, macs):
        self.macs = macs

    def acquire(self, role, activation, commit):
        return self.macs.acquire(role.removeprefix("r-"), activation, commit=commit)

    def release(self, lease_id):
        return self.macs.release(lease_id)

    def status(self):
        return self.macs.status()

    def connect(self, lease_id):
        return self.macs.connect(lease_id)

    def release_unclean(self, lease):
        clean = self.macs.release_result
        self.macs.release_result = {
            **clean, "clean": False, "checks": {**clean["checks"], "drive_detached": {"ok": False}},
        }
        try:
            return self.release(lease["lease_id"])
        finally:
            self.macs.release_result = clean


class _RealMacs:
    """Drives the real ``Sandbox`` into each state through its simulated Mac."""

    def __init__(self, firm):
        self.box, self.mac = firm.box, firm.mac

    def acquire(self, role, activation, commit):
        return self.box.mac_acquire(role, activation, commit=commit)

    def release(self, lease_id):
        return self.box.mac_release(lease_id)

    def status(self):
        return self.box.mac_status()

    def connect(self, lease_id):
        return self.box.mac_connect(lease_id)

    def release_unclean(self, lease):
        # The lease's drive will not unmount while it is released.
        drive = str(self.mac.home(lease["station"]) / "drive")
        self.mac.stuck_mounts.add(drive)
        try:
            return self.release(lease["lease_id"])
        finally:
            self.mac.stuck_mounts.discard(drive)


@pytest.fixture(params=["fake", "real"])
def macs(request, tmp_path, monkeypatch):
    if request.param == "fake":
        yield _FakeMacs(FakeMacs(2))
        return
    with simulated_firm(tmp_path, monkeypatch, stations=2) as firm:
        for role in MAC_ROLES:
            firm.box.file_server.provision(role, Organization(f"founder/{role}"))
            run = firm.box.start(RunSpec(role, ("work",), run_id=f"run-{role}"))
            firm.linux.role_process(run.run_id)
        yield _RealMacs(firm)


GRANT = {"lease_id", "station", "ssh_host", "ssh_port", "user", "drive", "project_dir",
         "scratch", "key_path", "disk", "disk_reclaimed", "disk_refusals"}
STATION_ROW = {"configured", "station", "enrolled", "held", "lease_id", "holder", "since",
               "dirty"}


def test_a_grant_is_committed_and_names_its_station_and_endpoint(macs):
    committed = []
    granted = macs.acquire("r-alpha", "activation-1", committed.append)
    assert committed == [granted] and GRANT <= set(granted)
    station = granted["station"]
    assert granted["user"] == f"firmstation{station}"
    assert granted["ssh_port"] == 2221 + station
    assert granted["drive"] == f"/Users/firmstation{station}/drive"
    assert granted["project_dir"].startswith(granted["drive"] + "/org/")
    assert set(granted["disk"]) == {"free_bytes", "total_bytes"}
    status = macs.status()
    assert status["configured"] is True and status["enrolled"] is True
    rows = {row["station"]: row for row in status["stations"]}
    assert all(set(row) >= STATION_ROW for row in rows.values())
    assert rows[station]["held"] is True and rows[station]["holder"] == "r-alpha"
    assert rows[station]["lease_id"] == granted["lease_id"]


def test_every_station_held_refuses_the_next_caller_as_busy(macs):
    first = macs.acquire("r-alpha", "activation-1", lambda granted: None)
    second = macs.acquire("r-beta", "activation-2", lambda granted: None)
    assert {first["station"], second["station"]} == {1, 2}
    with pytest.raises(RequestRefused) as busy:
        macs.acquire("r-gamma", "activation-3", lambda granted: None)
    assert busy.value.code == STATION_BUSY


def test_a_clean_release_frees_the_station_and_a_second_finds_it_gone(macs):
    granted = macs.acquire("r-alpha", "activation-1", lambda granted: None)
    released = macs.release(granted["lease_id"])
    assert released["status"] == "ok" and released["lease_id"] == granted["lease_id"]
    assert released["clean"] is True
    assert set(released["checks"]) == {
        "access_revoked", "work_stopped", "drive_detached", "desktop_usable",
    }
    assert set(released["disk"]) == {"free_bytes", "total_bytes"}
    assert macs.release(granted["lease_id"]) == {
        "status": "ok", "lease_id": granted["lease_id"], "gone": True,
    }
    row = next(row for row in macs.status()["stations"] if row["station"] == granted["station"])
    assert row["held"] is False and row["dirty"] is False
    assert macs.acquire("r-alpha", "activation-2", lambda granted: None)["station"] == 1


def test_an_unclean_release_keeps_the_station_dirty_until_recovered(macs):
    first = macs.acquire("r-alpha", "activation-1", lambda granted: None)
    second = macs.acquire("r-beta", "activation-2", lambda granted: None)
    assert macs.release_unclean(first)["clean"] is False
    row = next(row for row in macs.status()["stations"] if row["station"] == first["station"])
    assert row["held"] is False and row["dirty"] is True
    assert macs.release(second["lease_id"])["clean"] is True
    # The dirty station is passed over for the clean one, and refuses once it is alone.
    third = macs.acquire("r-gamma", "activation-3", lambda granted: None)
    assert third["station"] == second["station"]
    with pytest.raises(RequestRefused) as refused:
        macs.acquire("r-beta", "activation-4", lambda granted: None)
    assert refused.value.code == STATION_BUSY


def test_a_commit_that_fails_unwinds_the_grant_and_is_raised_as_itself(macs):
    failure = OSError("journal unwritable")

    def commit(granted):
        raise failure

    with pytest.raises(OSError) as raised:
        macs.acquire("r-alpha", "activation-1", commit)
    assert raised.value is failure
    assert all(not row["held"] and not row["dirty"] for row in macs.status()["stations"])


def test_only_the_held_lease_connects_to_its_helper(macs):
    granted = macs.acquire("r-alpha", "activation-1", lambda granted: None)
    connection = macs.connect(granted["lease_id"])
    try:
        assert connection.request("status")["ready"] is True
    finally:
        connection.close()
    with pytest.raises(RequestRefused) as refused:
        macs.connect("f" * 32)
    assert refused.value.code == LEASE_NOT_HELD


RUNTIME_OPERATIONS = (
    "up", "down", "infrastructure_status", "identity", "layout", "set_allowed_hosts",
    "start", "status", "inventory", "logs", "stop", "remove", "dispose", "retire",
    "mac_acquire", "mac_release", "mac_status", "mac_connect",
)


@pytest.mark.parametrize("name", RUNTIME_OPERATIONS)
def test_the_fake_takes_the_arguments_the_real_sandbox_takes(name):
    def shape(method):
        return [(p.name, p.kind) for p in inspect.signature(method).parameters.values()]

    assert shape(getattr(FakeSandbox, name)) == shape(getattr(Sandbox, name))


@pytest.mark.parametrize("loss", ["boundary", "connection", "cleanup"])
def test_the_dispatcher_holds_a_run_stuck_only_when_the_real_sandbox_says_so(
    tmp_path, monkeypatch, loss
):
    """A lost boundary or connection during a stop is the VM's failure, not one run's
    unconfirmed cleanup; only a settlement the guest answered and failed holds the run."""
    with simulated_sandbox(tmp_path, monkeypatch) as (box, guest):
        dispatcher = SandboxDispatcher(make_runtime(tmp_path), box, {}, mcp_url="http://x/mcp")
        driver = _Real(box, guest, monkeypatch)
        run = driver.start("r-alpha")
        if loss == "cleanup":
            driver.fail_cleanup()
            # Held, and saying what the guest answered.
            with pytest.raises(
                FirmError, match="not confirmed execution termination: .*slice stop did not"
            ):
                dispatcher._stop(run, "sandbox has not confirmed execution termination")
        else:
            driver.lose(loss)
            with pytest.raises(SandboxUnavailable):
                dispatcher._stop(run, "sandbox has not confirmed execution termination")


def test_a_stop_the_guest_never_answered_about_the_run_names_its_own_cause(
    tmp_path, monkeypatch
):
    """A refusal the host met on the way, or the guest controller's own fault, is not
    this run's unconfirmed termination: it reaches the tick as itself, naming the fix
    or the fault."""
    from firm_runtime.sandbox_dispatcher import HostStepFailed

    with simulated_sandbox(tmp_path, monkeypatch) as (box, guest):
        dispatcher = SandboxDispatcher(make_runtime(tmp_path), box, {}, mcp_url="http://x/mcp")
        run = _Real(box, guest, monkeypatch).start("r-alpha")
        runtime = box.linux.paths.runtime
        runtime.chmod(0o755)
        try:
            with pytest.raises(RequestRefused) as refused:
                dispatcher._stop(run, "sandbox has not confirmed execution termination")
        finally:
            runtime.chmod(0o700)
        assert f"chmod 700 {runtime}" in str(HostStepFailed.of(refused.value))
        monkeypatch.setattr(guest_controller, "stop_run", lambda run_id: {}["a bug"])
        with pytest.raises(SandboxUnavailable) as fault:
            dispatcher._stop(run, "sandbox has not confirmed execution termination")
        assert "KeyError: 'a bug'" in str(HostStepFailed.of(fault.value))


def test_a_forced_stop_with_an_unsafe_lock_directory_powers_off_and_names_the_fix(
    tmp_path, monkeypatch
):
    """Powering off takes no lock, so the VMs go down whatever locks/ has become. The
    file server and the tunnels it then stops are coordinated in locks/, and are not
    stopped behind a directory others can read: the stop is refused as unconfirmed,
    saying what to run, and the same stop finishes once the directory is fixed."""
    with simulated_sandbox(tmp_path, monkeypatch) as (box, guest):
        _Real(box, guest, monkeypatch).start("r-alpha")
        powered_off = []
        monkeypatch.setattr(box.linux, "force_down", lambda: powered_off.append("linux"))
        box.config.locks.chmod(0o755)
        try:
            with pytest.raises(SandboxUnavailable) as refused:
                box.down(force=True)
        finally:
            box.config.locks.chmod(0o700)
        assert powered_off == ["linux"]
        assert f"chmod 700 {box.config.locks}" in str(refused.value)
        assert box.down(force=True) == {"running": False}


def test_every_failure_above_is_one_sandbox_error(sandbox):
    """The runtime may catch the base alike; it never needs a builtin for a run operation."""
    assert all(issubclass(error, SandboxError)
               for error in (RunUnsettled, SandboxUnavailable, RequestRefused))
