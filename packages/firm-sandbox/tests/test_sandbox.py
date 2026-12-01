"""Runtime facade contracts without booting a VM or touching native accounts.

The sandbox here is the real one over both stand-ins, its file server included: its
guest steps run in the Linux stand-in's guest, and its host forwards are the simulated
tunnels (``tunnels``), whose log says which forwards opened and closed.
"""

import base64
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from firm_sandbox import (
    Config,
    Layout,
    Organization,
    RequestRefused,
    Run,
    RunSpec,
    RunUnsettled,
    Sandbox,
    SandboxError,
    SandboxUnavailable,
    sandbox,
)
from firm_sandbox.commands import VMStateError
from firm_sandbox.errors import (
    DISCARDED_GENERATION,
    LEASE_NOT_HELD,
    NEEDS_RECOVERY,
    NOT_ENROLLED,
    STATION_BUSY,
)
from firm_sandbox.firm_paths import FirmDirectory, config_file
from firm_sandbox.guest_control import RequestNotSent, read_record
from firm_sandbox.tunnel import Tunnel
from tools.test_support.linux_stand_in import (
    SimulatedLinuxVM,
    SimulatedTunnel,
    booted_guest,
    simulated_tunnels,
)
from tools.test_support.mac_stand_in import LOST, SimulatedMacVM, booted_mac, mac_image

# A Mac guest call whose connection dropped before the controller served it.
UNREACHABLE = f"Guest control connection failed: {LOST.decode()}"


@pytest.fixture
def guest(tmp_path, monkeypatch):
    """The Linux VM's guest, run by its real controller; leaving the test ends its runs."""
    with booted_guest(tmp_path / "guest", monkeypatch) as machine:
        yield machine


@pytest.fixture
def mac(tmp_path, monkeypatch):
    """The Mac's guest, its two station accounts enrolled, run by its real controller."""
    with booted_mac(tmp_path / "mac-guest", monkeypatch, stations=2) as machine:
        yield machine


@pytest.fixture
def tunnels(monkeypatch):
    """The host's SSH forwards, simulated: every start and close in ``tunnels.log``."""
    return simulated_tunnels(monkeypatch)


def image(tmp_path, stations=1):
    """The sealed Mac image a firm's [mac] names, with ``stations`` enrolled accounts."""
    return str(mac_image(tmp_path / "image", stations))


def simulated(config, guest, mac=None):
    """A Sandbox over ``config``: the shared Linux VM stand-in over ``guest``, and the Mac
    stand-in over ``mac``."""
    return Sandbox(
        config,
        linux_vm_factory=lambda settings: SimulatedLinuxVM(settings, guest),
        mac_vm_factory=lambda settings, image: SimulatedMacVM(settings, image, mac),
    )


# The file server's forwards as ``tunnels`` logs them: up opens both, a stop closes both.
FILES_OPENED = [("start", "files-owner"), ("start", "files-mac")]
FILES_CLOSED = [("close", "files-owner"), ("close", "files-mac")]


@pytest.fixture
def box(tmp_path, guest, mac, tunnels):
    return simulated(Config(tmp_path, mac_image=image(tmp_path)), guest, mac)


def file_requests(box):
    """The file server's guest calls, each as the actions of its steps."""
    return [[step["action"] for step in payload["steps"]] for payload in requests(box, "files")]


def drop_forward(box, name):
    """The file server's host forward ``name`` is gone, as a dead ssh leaves it."""
    port = read_record(box.file_server.record)["port"]
    (forward,) = [tunnel for tunnel in box.file_server.forwards(port) if tunnel.name == name]
    forward.socket.unlink()


@pytest.fixture
def booted(box):
    """``box`` once it is up, what was asked of its VMs on the way forgotten."""
    box.up()
    box.linux.calls.clear()
    box.linux.guest.requests.clear()
    return box


def requests(box, operation=None):
    """What the Linux guest controller was sent, as (operation, payload), or the payloads
    of one ``operation``."""
    sent = box.linux.guest.requests
    if operation is None:
        return sent
    return [payload for name, payload in sent if name == operation]


def started(box, role, **options):
    """A run of ``role`` whose process keeps running until it is stopped or ``finish``ed."""
    run = box.start(RunSpec(role, ("work",), **options))
    box.linux.guest.role_process(run.run_id)
    return run


def channel_bounds(monkeypatch):
    """Each guest call's (operation, reply deadline), as the guest-control channel gets them."""
    from firm_sandbox import guest_control

    bounds = []
    channel = guest_control.control_request

    def bounded(vm, controller_argv, operation, /, *, timeout=120, **options):
        bounds.append((operation, timeout))
        return channel(vm, controller_argv, operation, timeout=timeout, **options)

    monkeypatch.setattr(guest_control, "control_request", bounded)
    return bounds


def finish(box, run, output=b"", code=0):
    """The run's process writes ``output`` and exits with ``code``; its supervisor settles it."""
    guest = box.linux.guest
    guest.role_process(run.run_id).exit(output, code)
    guest.supervisors[run.run_id].join(10)


@pytest.fixture
def two_stations(tmp_path, guest, mac, tunnels):
    """A firm whose one Mac holds two station accounts."""
    return simulated(Config(tmp_path, mac_image=image(tmp_path, 2)), guest, mac)


def test_facade_uses_the_linux_layout_without_creating_host_data(box):
    assert box.linux.root == box.config.durable / "linux"
    assert box.mac.root == box.config.durable / "mac"
    assert box.root == box.linux.root
    assert box.layout("analyst") == Layout.for_role("analyst")
    assert box.layout("analyst").private.startswith("/home/firmrole-")
    assert box.layout("analyst").python == "/usr/bin/python3"
    assert box.layout("analyst").tools == "/usr/local/bin"
    assert box.layout("analyst").credentials == "/run/firm/analyst/credentials"
    assert box.host_address() == "127.0.0.1"
    assert not (box.config.root / "data").exists()
    assert (box.linux.settings.cpus, box.mac.settings.cpus) == (8, 8)
    assert box.linux.firm_locks == box.mac.firm_locks == box.config.locks


# ---- a firm without [mac] ------------------------------------------------------------


def test_config_without_mac_has_no_station_image(tmp_path):
    path = config_file(tmp_path)
    path.write_text('[firm]\nid = "demo"\n')
    assert Config.load(FirmDirectory(tmp_path)).mac_image is None
    path.write_text('[firm]\nid = "demo"\n[mac]\ncpus = 4\n')
    with pytest.raises(ValueError, match="\\[mac\\] must name the station image"):
        Config.load(FirmDirectory(tmp_path))


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "60"])
def test_linux_disk_size_must_be_a_positive_integer(tmp_path, value):
    with pytest.raises(ValueError, match="VM resource"):
        Config(tmp_path, disk_gib=value)


def test_linux_disk_cannot_be_smaller_than_the_base_image(tmp_path):
    with pytest.raises(ValueError, match="at least 20"):
        Config(tmp_path, disk_gib=19)
    assert Config(tmp_path, disk_gib=20).disk_gib == 20


def test_linux_disk_size_is_configured_and_passed_to_the_vm(tmp_path):
    path = config_file(tmp_path)
    path.write_text("[firm]\ndisk_gib = 120\n")
    box = Sandbox(Config.load(FirmDirectory(tmp_path)))
    assert box.config.disk_gib == box.linux.settings.disk_gib == 120
    path.write_text("[firm]\n")
    assert Config.load(FirmDirectory(tmp_path)).disk_gib == 60


def test_config_reads_the_egress_mode_and_allowed_hosts(tmp_path):
    path = config_file(tmp_path)
    path.write_text('[network]\negress = "observe"\nallow_hosts = ["b.example", "*.a.example"]\n')
    config = Config.load(FirmDirectory(tmp_path))
    assert (config.egress_mode, config.allow_hosts) == ("observe", ("*.a.example", "b.example"))
    box = Sandbox(config)
    assert box.linux.settings.allow_hosts == config.allow_hosts
    assert box.linux.settings.egress_mode == "observe"
    path.write_text("")
    config = Config.load(FirmDirectory(tmp_path))
    assert (config.egress_mode, config.allow_hosts) == ("observe", ())


@pytest.mark.parametrize(("setting", "message"), [
    ('allow_hosts = ["example.com:443"]', "Allowed hosts must be"),
    ('allow_hosts = ["1.2.3.4"]', "Allowed hosts must be"),
    ('allow_hosts = ["*.com"]', "Allowed hosts must be"),
    ('allow_hosts = ["Example.com"]', "Allowed hosts must be"),
    ('allow_hosts = "example.com"', "must be a list"),
    ('egress = "open"', "enforce, observe"),
    ('allow_tcp = ["1.2.3.4:443"]', "Unknown network setting: allow_tcp"),
])
def test_config_explains_malformed_network_settings(tmp_path, setting, message):
    path = config_file(tmp_path)
    path.write_text(f"[network]\n{setting}\n")
    with pytest.raises(ValueError, match=message):
        Config.load(FirmDirectory(tmp_path))


def test_config_uses_shared_mac_resources_and_rejects_station_count(tmp_path):
    path = config_file(tmp_path)
    path.write_text('[mac]\nimage = "/private/base"\n')
    config = Config.load(FirmDirectory(tmp_path))
    assert (config.mac_cpus, config.mac_memory_gib) == (8, 24)
    assert config.memory_gib == 16
    path.write_text('[mac]\nimage = "/private/base"\nstations = 1\n')
    with pytest.raises(ValueError, match="Unknown mac setting: stations"):
        Config.load(FirmDirectory(tmp_path))


@pytest.fixture
def linux_only(tmp_path, guest):
    """A firm whose sandbox.toml has no [mac]: one VM and no station."""
    return simulated(Config(tmp_path), guest)


def test_linux_only_firm_boots_one_vm_and_forwards_the_share_to_the_host_only(
    linux_only, tunnels
):
    box = linux_only
    assert box.mac is None
    assert [tunnel.name for tunnel in box.file_server.forwards(4450)] == ["files-owner"]
    box.up()
    assert box.linux.calls == ["up"] and file_requests(box)[0][0] == "setup"
    assert tunnels.log == [("start", "files-owner")]
    status = box.infrastructure_status()
    assert (status["state"], status["running"], status["errors"]) == ("running", True, {})
    assert list(box.network_status()["vms"]) == ["linux"]
    assert box.data_status()["storage"] == "linux-vm"
    box.down()
    assert box.infrastructure_status()["state"] == "stopped"
    assert [call for call in box.linux.calls if isinstance(call, str)] == ["up", "down"]
    assert tunnels.log == [("start", "files-owner"), ("close", "files-owner")]
    box.linux.running = True
    assert box.force_down() == {"running": False}
    assert box.linux.calls[-1] == "force-down" and not box.linux.running
    kinds = [event["kind"] for event in box.events()]
    assert kinds == ["firm.started", "firm.stopped", "firm.stopped"]


def test_linux_only_firm_has_no_mac_to_lease(linux_only, tunnels):
    box = linux_only
    box.up()
    assert box.mac_status() == {"configured": False, "enrolled": False, "stations": []}
    assert box.mac_acquire("r-e1", "activation-1") == {
        "status": "unavailable", "reason": "no_mac",
    }
    assert tunnels.log == [("start", "files-owner")]  # the owner's forward, and no lease's
    assert requests(box, "write-credential") == []
    for call in (lambda: box.mac_release("0" * 32), lambda: box.mac_connect("0" * 32)):
        with pytest.raises(RuntimeError, match="add \\[mac\\] to sandbox.toml"):
            call()
    assert [event["kind"] for event in box.events()] == ["firm.started"]


def test_linux_only_network_control_and_replace_touch_only_the_linux_vm(
    linux_only, monkeypatch, tunnels
):
    box = linux_only
    assert box.set_network_enabled(False) == {"linux": {"egress": False, "live": False}}
    assert box.set_allowed_hosts(["pkg.example"]) == {"hosts": ["pkg.example"]}
    assert box.granted_hosts() == ["pkg.example"]
    assert not (box.config.durable / "mac").exists()
    box.up()  # The file server's ledger now names the accounts of this guest.
    box.down()
    box.linux.calls.clear()
    assert box.file_server.record.exists()
    calls = []
    monkeypatch.setattr(box, "down", lambda: calls.append("down"))
    monkeypatch.setattr(box, "up", lambda: calls.append("up") or {"replaced": True})
    assert box.replace() == {"replaced": True}
    assert calls == ["down", "up"]
    # The guest's disk and the file server's ledger of it are discarded together.
    assert box.linux.calls == ["remove"] and not box.file_server.record.exists()


def test_resources_sample_running_vms_and_leave_out_the_rest(box, monkeypatch):
    monkeypatch.setattr(sandbox, "host_sample", lambda: {"boot": "host", "cpus": 10})
    monkeypatch.setattr(sandbox, "vm_process", lambda vm: {"host_footprint_bytes": 1 << 30})
    assert box.resources() == {
        "host": {"boot": "host", "cpus": 10}, "linux": None, "mac": None,
    }
    box.up()
    box.mac.guest.lost = True
    bounds = channel_bounds(monkeypatch)
    observed = box.resources()
    assert observed["mac"] is None
    # The guest's own counters, read without its global lock, and the host's for its VM.
    assert observed["linux"]["boot"] == "boot-1"
    assert observed["linux"]["host_footprint_bytes"] == 1 << 30
    assert [operation for operation, _ in bounds] == ["sample", "sample"]
    assert all(0 < timeout <= sandbox.SAMPLE_TIMEOUT for _, timeout in bounds)


@pytest.mark.parametrize("answer", [[1, 2, 3], "sample", {"cpus": "four"}, {"cpus": -1}])
def test_a_sample_that_is_not_one_is_unavailable_where_it_enters(booted, monkeypatch, answer):
    """A guest's sample of another shape is the guest not answering, named as it enters;
    the resource sample then reports that VM as unknown, never a builtin."""
    from firm_sandbox import linux_vm_guest

    monkeypatch.setattr(sandbox, "vm_process", lambda vm: {"host_footprint_bytes": 1 << 30})
    monkeypatch.setattr(linux_vm_guest, "sample", lambda: answer)
    with pytest.raises(SandboxUnavailable, match="sample result"):
        booted.linux.rpc("sample")
    observed = booted.resources()
    assert observed["linux"] is None and observed["mac"]["host_footprint_bytes"] == 1 << 30


def test_up_boots_both_vms_before_the_file_server(box, monkeypatch, tunnels):
    events = []
    mac_up = box.mac.up
    monkeypatch.setattr(box.mac, "up", lambda **kw: events.append("mac") or mac_up(**kw))
    start = box.file_server.start
    monkeypatch.setattr(box.file_server, "start", lambda: events.append("files") or start())
    box.up()
    assert box.linux.calls == ["up"] and events == ["mac", "files"]
    assert box.infrastructure_status()["state"] == "running"
    box.down()
    assert tunnels.log == FILES_OPENED + FILES_CLOSED
    assert [call for call in box.linux.calls if isinstance(call, str)] == ["up", "down"]
    assert not box.mac.running
    assert box.infrastructure_status()["state"] == "stopped"


def test_file_forwards_start_only_after_both_vm_generations_exist(box, monkeypatch):
    # The real forwards, not the simulated ones.
    monkeypatch.setattr("firm_sandbox.tunnel.Tunnel", Tunnel)
    seen = []

    def start_files():
        for tunnel in box.file_server.forwards(4450):
            assert isinstance(tunnel, Tunnel)
            seen.append((tunnel.name, tunnel._identity()["generation"]))

    monkeypatch.setattr(box.file_server, "start", start_files)
    # A new VM has no record and no generation until its first boot clones it.
    assert box.linux._state() == box.mac._state() == {"ready": False}
    box.up()
    assert seen == [
        ("files-owner", box.linux._state()["generation"]),
        ("files-mac", box.mac._state()["generation"]),
    ]


def test_linux_failure_during_up_powers_off_partial_boot(box, tunnels):
    def broken(**_):
        box.linux.running = True
        raise RuntimeError("guest initialization failed")

    box.linux.up = broken
    with pytest.raises(RuntimeError, match="guest initialization"):
        box.up()
    assert box.linux.calls == ["force-down"]
    assert not box.linux.running and not box.mac.running
    # The file server never started, so no forward of it opened or is left open.
    assert file_requests(box) == [] and tunnels.log == []
    assert box._pending_boots == 0


def test_mac_failure_during_up_powers_everything_off(box, tunnels):
    def broken(**_):
        box.mac.running = True
        raise RuntimeError("station image is missing")

    box.mac.up = broken
    with pytest.raises(RuntimeError, match="station image"):
        box.up()
    assert box.linux.calls == ["up", "force-down"]
    assert file_requests(box) == [] and tunnels.log == []
    assert not box.linux.running and not box.mac.running


def test_file_server_failure_during_up_stops_both_vms_and_reports_cleanup_errors(box):
    def broken():
        assert box.linux.running and box.mac.running
        raise RuntimeError("files-mac connection failed")

    def failed_close():
        raise SandboxUnavailable("forward cleanup failed")

    box.file_server.start = broken
    box.file_server.stop = failed_close
    with pytest.raises(RuntimeError, match="files-mac") as failure:
        box.up()
    assert not box.linux.running and not box.mac.running
    assert failure.value.__notes__ == ["Startup cleanup failed: forward cleanup failed"]
    assert box._pending_boots == 0


def test_a_defect_in_a_failed_starts_cleanup_surfaces_as_itself_after_every_step(box):
    def broken():
        raise SandboxUnavailable("files-mac connection failed")

    def defective_close():
        raise TypeError("a bug in the forward cleanup")

    box.file_server.start = broken
    box.file_server.stop = defective_close
    with pytest.raises(TypeError, match="a bug") as failure:
        box.up()
    # Every power-off step still ran, and the failed start is what the bug interrupted.
    assert not box.linux.running and not box.mac.running
    assert isinstance(failure.value.__context__, SandboxUnavailable)
    assert box._pending_boots == 0


def test_runtime_tunnel_binds_to_the_linux_vm_and_its_failure_powers_off(
    box, monkeypatch, tunnels
):
    box.configure_runtime(8765)
    seen = []

    def broken(vm, port):
        seen.append((vm, port))
        raise RuntimeError("port is bound elsewhere")

    monkeypatch.setattr("firm_sandbox.tunnel.runtime_tunnel", broken)
    with pytest.raises(RuntimeError, match="bound elsewhere"):
        box.up()
    assert seen == [(box.linux, 8765)]
    assert box.linux.calls == ["up", "force-down"]
    assert tunnels.log == FILES_OPENED + FILES_CLOSED


@pytest.mark.parametrize("flushed", [True, False])
def test_down_with_unavailable_network_flushes_then_powers_off_both_vms(box, monkeypatch, flushed):
    # Losing the boundary forfeits a graceful guest shutdown. The roles' writes
    # are committed first so a stop cannot truncate their work, and the event
    # says whether that succeeded.
    calls = []
    box.linux.running = True
    if not flushed:
        box.linux.guest.replies[("/bin/sync",)] = (1, "")
    monkeypatch.setattr(box.linux.network, "ready", lambda: False)
    monkeypatch.setattr(box.linux, "force_down", lambda: calls.append("linux"))
    monkeypatch.setattr(box.mac, "force_down", lambda: calls.append("mac"))
    assert box.down() == {"running": False}
    assert calls == ["mac", "linux"]
    assert box.linux.guest.commands == [["/bin/sync"]] and box.linux.calls == []
    stopped = [json.loads(line) for line in
               (box.config.durable / "events.jsonl").read_text().splitlines()]
    assert stopped[-1]["kind"] == "firm.stopped"
    assert stopped[-1]["forced"] is True and stopped[-1]["flushed"] is flushed


def test_down_cannot_verify_expected_runs_without_network(box, monkeypatch):
    box.linux.running = True
    monkeypatch.setattr(box.linux.network, "ready", lambda: False)
    with pytest.raises(RuntimeError, match="Cannot verify active execution"):
        box.down(expected_runs=set())
    assert box.linux.running
    assert box.linux.calls == []


def test_disconnected_down_cancels_queued_launch_without_waiting_under_lock(box, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from firm_sandbox import guest_control

    checking_network, launch_queued = Event(), Event()
    box.linux.running = True
    lifecycle_locked = guest_control.lifecycle_locked

    def disconnected():
        checking_network.set()
        assert launch_queued.wait(2)
        return False

    def queued(root, *, exclusive=False, **options):
        # The launch asks for the shared lock that the shutdown holds exclusively.
        if not exclusive:
            launch_queued.set()
        return lifecycle_locked(root, exclusive=exclusive, **options)

    monkeypatch.setattr(box.linux.network, "ready", disconnected)
    monkeypatch.setattr(guest_control, "lifecycle_locked", queued)
    with ThreadPoolExecutor(max_workers=2) as pool:
        shutdown = pool.submit(box.down)
        assert checking_network.wait(2)
        launch = pool.submit(box.start, RunSpec("analyst", ("true",)))
        assert shutdown.result(timeout=2) == {"running": False}
        with pytest.raises(RuntimeError, match="force-stopped"):
            launch.result(timeout=2)
    assert box._pending_launches == 0
    assert box.linux.guest.commands == [["/bin/sync"]] and box.linux.calls == ["force-down"]


def test_cutoff_covers_the_mac_even_when_linux_acknowledgement_fails(box):
    class Network:
        def __init__(self, fail=False):
            self.fail, self.calls = fail, []

        def set_egress(self, enabled):
            self.calls.append(("live", enabled))
            if self.fail:
                raise SandboxUnavailable("no acknowledgement")
            return {"egress": enabled}

        def prepare_egress(self, enabled):
            self.calls.append(("saved", enabled))
            return {"egress": enabled, "live": False}

    box.linux.network = Network(fail=True)
    box.linux.running = True
    box.mac.network = Network()
    box.mac.running = True
    with pytest.raises(RuntimeError, match="linux: no acknowledgement"):
        box.set_network_enabled(False)
    assert box.mac.network.calls == [("live", False)]
    box.linux.running = box.mac.running = False
    assert box.set_network_enabled(False) == {
        "linux": {"egress": False, "live": False},
        "mac": {"egress": False, "live": False},
    }


def test_allowed_hosts_reach_every_vm_file_and_every_running_proxy(box):
    box.linux.running = box.mac.running = True
    assert box.set_allowed_hosts(["b.example", "*.a.example", "b.example"]) == {
        "hosts": ["*.a.example", "b.example"],
    }
    for vm in (box.linux, box.mac):
        assert json.loads((vm.root / "hosts.json").read_text()) == {
            "hosts": ["*.a.example", "b.example"],
        }
        assert vm.network.calls == ["hosts"]
    (event,) = [event for event in box.events() if event["kind"] == "network.hosts_changed"]
    assert (event["hosts"], event["failures"], event["applied"]) == (
        ["*.a.example", "b.example"], [], True,
    )
    # A VM without a running filter is only written; its proxy reads the file when it starts.
    box.mac.network.live = False
    box.set_allowed_hosts([])
    assert box.mac.network.calls == ["hosts"] and box.linux.network.calls == ["hosts", "hosts"]
    assert json.loads((box.mac.root / "hosts.json").read_text()) == {"hosts": []}
    # Every confirmation is asked within what is left of the call's bound.
    assert all(0 < timeout <= sandbox.HOSTS_TIMEOUT for timeout in box.linux.network.timeouts)


def test_allowed_hosts_take_the_shared_lifecycle_lock_and_never_wait_long_for_it(box):
    import fcntl
    import time

    from firm_sandbox.locking import LIFECYCLE, LockBusy

    box.config.locks.mkdir(mode=0o700, exist_ok=True)
    with (box.config.locks / LIFECYCLE).open("a") as other:
        # Beside a run or an observation, which hold the lock shared, it goes ahead.
        fcntl.flock(other, fcntl.LOCK_SH)
        assert box.set_allowed_hosts(["pkg.example"]) == {"hosts": ["pkg.example"]}
        fcntl.flock(other, fcntl.LOCK_UN)
        # Behind up, down, replace or discard, which hold it exclusively, it is refused
        # within its short wait and changes nothing.
        fcntl.flock(other, fcntl.LOCK_EX)
        started = time.monotonic()
        with pytest.raises(LockBusy, match="busy with a lifecycle operation"):
            box.set_allowed_hosts(["other.example"])
        assert time.monotonic() - started < sandbox.HOSTS_LOCK_WAIT + 1
        fcntl.flock(other, fcntl.LOCK_UN)
    assert box.granted_hosts() == ["pkg.example"]
    assert box.events()[-1]["hosts"] == ["pkg.example"]


def test_a_filter_that_does_not_answer_fails_the_call_within_its_bound(box, tmp_path):
    """The Mac's filter accepts the command and never replies; the call still ends soon."""
    import socket
    import time
    from uuid import uuid4

    from firm_sandbox.host_network import HostNetwork
    from firm_sandbox.models import VMSettings

    box.linux.running = True
    runtime = Path("/tmp").resolve() / f"sb-{uuid4().hex[:8]}"
    runtime.mkdir(mode=0o700)
    try:
        network = HostNetwork(
            VMSettings(box.mac.root, firm_locks=box.config.locks, firm_id="firm", cpus=1,
                       memory_gib=1),
            SimpleNamespace(env={}), socket_root=runtime, proxy_role="mac",
        )
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as silent:
            silent.bind(str(network.paths["control"]))
            silent.listen()
            box.mac.network = network
            started = time.monotonic()
            with pytest.raises(RuntimeError, match="mac: Allowed hosts change was not confirmed"):
                box.set_allowed_hosts(["new.example"])
            elapsed = time.monotonic() - started
    finally:
        shutil.rmtree(runtime)
    assert elapsed < sandbox.HOSTS_TIMEOUT + sandbox.HOSTS_RESTORE_TIMEOUT * 2 + 1
    # The restore put both VMs back: there was no list before.
    assert not (box.linux.root / "hosts.json").exists()
    assert not (box.mac.root / "hosts.json").exists()
    assert box.linux.network.calls == ["hosts", "hosts"]
    assert box.events()[-1]["applied"] is False


def test_a_vm_that_cannot_take_the_hosts_puts_every_vm_back_on_the_previous_list(box):
    box.linux.running = box.mac.running = True
    box.set_allowed_hosts(["old.example"])
    for vm in (box.linux, box.mac):
        vm.network.calls.clear()
    # Linux takes the new list, then the Mac's proxy does not confirm it.
    box.mac.network.fail = "Allowed hosts change was not confirmed"
    # The Mac's restore reload fails too; the files are what count, and they are back.
    with pytest.raises(RuntimeError, match="mac: Allowed hosts change was not confirmed; "
                                           "the previous hosts files were restored"):
        box.set_allowed_hosts(["new.example"])
    for vm in (box.linux, box.mac):
        assert json.loads((vm.root / "hosts.json").read_text()) == {"hosts": ["old.example"]}
        assert oct((vm.root / "hosts.json").stat().st_mode & 0o777) == "0o600"
    # Each proxy was asked again after the restore (the Mac's still fails, best effort).
    assert box.linux.network.calls == ["hosts", "hosts"]
    assert box.mac.network.calls == ["hosts", "hosts"]
    event = box.events()[-1]
    assert event["kind"] == "network.hosts_changed"
    assert (event["hosts"], event["applied"]) == (["new.example"], False)
    assert event["failures"] == ["mac: Allowed hosts change was not confirmed"]
    assert box.granted_hosts() == ["old.example"]


def test_a_restore_that_cannot_write_its_file_is_named_in_the_failure(box, monkeypatch):
    from firm_sandbox.host_network import hosts_file

    box.set_allowed_hosts(["old.example"])
    mac_hosts = hosts_file(box.mac.root)

    def refuse(timeout):
        # The proxy refuses, and the Mac's file can no longer be written back.
        mac_hosts.unlink()
        mac_hosts.mkdir()
        raise SandboxUnavailable("Allowed hosts change was not confirmed")

    monkeypatch.setattr(box.mac.network, "reload_hosts", refuse)
    with pytest.raises(RuntimeError, match="could not be put back on mac"):
        box.set_allowed_hosts(["new.example"])


def unwritable_log(box):
    """Make every append to ``box``'s event log fail, as a full volume or a replaced file do."""
    events = box.config.durable / "events.jsonl"
    events.unlink(missing_ok=True)
    events.mkdir()


def test_an_event_log_that_cannot_be_written_never_undoes_an_applied_change(box):
    box.mac.running = True
    unwritable_log(box)
    assert box.set_allowed_hosts(["pkg.example"]) == {"hosts": ["pkg.example"]}
    for vm in (box.linux, box.mac):
        assert json.loads((vm.root / "hosts.json").read_text()) == {"hosts": ["pkg.example"]}
    box.mac.network.fail = "Allowed hosts change was not confirmed"
    with pytest.raises(RuntimeError, match="Allowed hosts change was not confirmed"):
        box.set_allowed_hosts(["other.example"])
    assert box.granted_hosts() == ["pkg.example"]


def test_a_firm_that_booted_stays_up_when_its_start_cannot_be_recorded(box, tunnels):
    unwritable_log(box)
    box.up()
    assert box.linux.calls == ["up"] and box.linux.running and box.mac.running
    assert tunnels.log == FILES_OPENED
    assert box.infrastructure_status()["state"] == "running"


@pytest.mark.parametrize("disconnected", [False, True])
def test_a_forced_stop_finishes_when_the_event_log_cannot_be_written(
    box, monkeypatch, disconnected, tunnels
):
    box.up()
    unwritable_log(box)
    if disconnected:
        # The ordinary stop that finds the boundary gone powers off the same way.
        monkeypatch.setattr(box.linux.network, "ready", lambda: False)
        assert box.down() == {"running": False}
    else:
        assert box.down(force=True) == {"running": False}
    assert box.linux.calls[-1] == "force-down" and not box.mac.running
    assert tunnels.log == FILES_OPENED + FILES_CLOSED


def test_a_run_the_guest_started_or_stopped_is_reported_when_the_log_is_unwritable(booted):
    box = booted
    unwritable_log(box)
    run = box.start(RunSpec("analyst", ("true",), run_id="run-unrecorded"))
    assert run.run_id == "run-unrecorded" and box.status(run)["running"] is True
    assert box.stop(run)["running"] is False


def test_an_egress_switch_every_vm_took_is_complete_when_the_log_is_unwritable(box):
    class Network:
        def prepare_egress(self, enabled):
            return {"egress": enabled, "live": False}

    box.linux.network = box.mac.network = Network()
    unwritable_log(box)
    assert box.set_network_enabled(False) == {
        "linux": {"egress": False, "live": False}, "mac": {"egress": False, "live": False},
    }


def test_a_first_grant_that_fails_leaves_no_hosts_file_behind(box):
    box.linux.running = True
    box.linux.network.fail = "Allowed hosts change was not confirmed"
    with pytest.raises(RuntimeError, match="linux: Allowed hosts change was not confirmed"):
        box.set_allowed_hosts(["pkg.example"])
    assert not (box.linux.root / "hosts.json").exists()
    assert not (box.mac.root / "hosts.json").exists()
    assert box.granted_hosts() == []


@pytest.mark.parametrize("hosts", [["1.2.3.4"], ["Pkg.example"], ["*.com"], "pkg.example"])
def test_invalid_allowed_hosts_change_nothing(box, hosts):
    with pytest.raises(ValueError):
        box.set_allowed_hosts(hosts)
    assert not (box.linux.root / "hosts.json").exists() and box.events() == []


def test_network_status_reports_the_firm_and_each_vm(box):
    box.linux.root.mkdir(parents=True)
    (box.linux.root / "hosts.json").write_text(json.dumps({"hosts": ["pkg.example"]}))
    linux, mac = box.linux.network, box.mac.network
    entry = {"role": "analyst", "host": "pypi.org", "requests": 2, "denied": 1,
             "bytes_up": 10, "bytes_down": 20, "last_seen": 1.0}
    linux.traffic = lambda: {"live": True, "egress": True, "destinations": []}
    linux.egress_summary = lambda: {"live": True, "entries": [entry], "overflow": 3}
    mac.traffic = lambda: {"live": True, "egress": True, "destinations": []}
    mac.egress_summary = lambda: {"live": True, "entries": [{**entry, "role": "mac"}],
                                  "overflow": 1}
    status = box.network_status()
    assert set(status) == {"enabled", "mode", "tooling_hosts", "allowed_hosts", "egress", "vms"}
    assert (status["enabled"], status["mode"], status["tooling_hosts"]) == (True, "observe", True)
    assert status["egress"] == {
        "live": True, "overflow": 4,
        "entries": [{**entry, "vm": "linux"}, {**entry, "role": "mac", "vm": "mac"}],
    }
    sources = {row["host"]: row["source"] for row in status["allowed_hosts"]}
    assert sources["*.anthropic.com"] == "baseline" and sources["pkg.example"] == "granted"
    assert status["vms"]["linux"]["traffic"]["destinations"] == []

    # A stopped Mac answers from its saved switch; its tallies are unavailable.
    def unavailable():
        raise SandboxUnavailable("Network observation is unavailable")

    linux.traffic = lambda: {"live": True, "egress": False, "destinations": []}
    mac.traffic = mac.egress_summary = unavailable
    mac.saved_egress = lambda: True
    status = box.network_status()
    assert status["enabled"] is False
    assert (status["vms"]["linux"]["enabled"], status["vms"]["mac"]["enabled"]) == (False, True)
    assert status["vms"]["mac"]["egress"] == status["vms"]["mac"]["traffic"] == {
        "live": False, "available": False,
    }
    assert status["egress"]["live"] is False
    assert status["egress"]["entries"] == [{**entry, "vm": "linux"}]

    # A running filter reports its boot-time network.json policy even after sandbox.toml changes.
    scratch = box.linux.root / "scratch"
    scratch.mkdir(parents=True)
    (scratch / "network.json").write_text(
        json.dumps({"mode": "enforce", "allow_hosts": ["boot.example"]})
    )
    live_status = box.network_status()
    assert live_status["mode"] == "enforce"
    assert any(
        row["host"] == "boot.example" and row["source"] == "config"
        for row in live_status["allowed_hosts"]
    )
    # The live filter's tooling tranche, not the edited configuration's, is reported.
    (scratch / "network.json").write_text(
        json.dumps({"mode": "enforce", "allow_hosts": [], "tooling_hosts": False})
    )
    live_status = box.network_status()
    baseline = {row["host"] for row in live_status["allowed_hosts"] if row["source"] == "baseline"}
    assert live_status["tooling_hosts"] is False
    assert baseline == set(sandbox.PROVIDER_BASELINE_HOSTS)
    (scratch / "network.json").write_text("{corrupt")
    with pytest.raises(RuntimeError, match="unreadable"):
        box.network_status()


def test_configured_hosts_are_reported_once_by_their_first_source(tmp_path, guest):
    box = simulated(Config(tmp_path, allow_hosts=("github.com", "docs.example")), guest)
    box.set_allowed_hosts(["docs.example", "granted.example"])
    rows = box.allowed_hosts()
    assert not any(row["host"] == "storage.googleapis.com" for row in rows)
    assert [row for row in rows if row["host"] in {"github.com", "docs.example",
                                                   "granted.example"}] == [
        {"host": "github.com", "source": "baseline"},
        {"host": "docs.example", "source": "config"},
        {"host": "granted.example", "source": "granted"},
    ]
    assert len(rows) == len({row["host"] for row in rows})


def test_organizational_launch_carries_the_drive_and_a_plain_run_does_not(booted):
    box = booted
    box.file_server.provision("founder", Organization("founder"))
    spec = RunSpec("founder", ("true",), run_id="run-a", organization=Organization("founder"))
    box.start(spec)
    prepared = requests(box, "start")
    # The role mounts with the login the file server provisioned for it.
    login = box.file_server.credentials("founder")
    assert prepared[0]["drive"] == {
        "user": login.user, "password": login.password, "port": login.port, "share": "firm",
    }
    assert login.user.startswith("firmfile-") and len(login.password) > 16
    assert prepared[0]["organization"] == "founder"
    assert prepared[0]["secrets"] == {}
    drop_forward(box, "files-mac")
    with pytest.raises(RuntimeError, match="files-mac"):
        box.start(RunSpec("other", ("true",), run_id="run-b", organization=Organization("other")))
    box.start(RunSpec("summary", ("true",), run_id="run-c"))
    operation, payload = requests(box)[-1]
    assert operation == "start" and payload["drive"] is None


def test_runtime_grants_and_secrets_use_the_control_channel(booted):
    box = booted
    box.file_server.provision("analyst", Organization("team/analyst"))
    spec = RunSpec(
        "analyst", ("true",), run_id="run-runtime", organization=Organization("team/analyst"),
        secrets={"token": b"private-value"}, secret_env={"TOKEN": "token"},
    )
    run = box.start(spec)
    operation, payload = requests(box)[-1]
    assert operation == "start"
    assert payload["organization"] == "team/analyst"
    url = box.linux.network.proxy_url("analyst")
    assert payload["secrets"] == {"token": "cHJpdmF0ZS12YWx1ZQ=="}
    assert payload["secret_env"] == {"TOKEN": "token"}
    assert payload["argv"] == ["true"]
    assert payload["env"] == {
        "HTTPS_PROXY": url, "HTTP_PROXY": url, "https_proxy": url, "http_proxy": url,
        "NO_PROXY": "localhost,127.0.0.1,::1", "no_proxy": "localhost,127.0.0.1,::1",
    }
    assert run.role_id == "analyst" and run.run_id == "run-runtime"


def test_a_run_carries_its_roles_proxy_url_with_no_password(
    booted, tmp_path, monkeypatch
):
    from firm_sandbox.host_network import HostNetwork
    from firm_sandbox.models import VMSettings

    box = booted
    root = tmp_path / "vm"
    network = HostNetwork(
        VMSettings(root, firm_locks=tmp_path / "locks", firm_id="firm", cpus=1, memory_gib=1),
        SimpleNamespace(env={}), socket_root=tmp_path / "runtime",
    )
    monkeypatch.setattr(box.linux.network, "proxy_url", network.proxy_url)
    box.start(RunSpec(
        "e11", ("true",), run_id="run-a",
        env={"HTTPS_PROXY": "http://elsewhere.example:1"},
        secrets={"override": b"http://other.example:2"},
        secret_env={"http_proxy": "override"},
    ))
    _, payload = requests(box)[-1]
    expected = f"http://e11@{network.gateway}:{network.proxy_port}"
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        assert payload["env"][key] == expected
    assert "http_proxy" not in payload["secret_env"]
    assert not (root / "proxy.key").exists()

@pytest.mark.parametrize("clean_up", [False, True])
def test_lost_start_reply_retries_the_same_run_identity(booted, clean_up):
    box, guest = booted, booted.linux.guest
    # The guest launches the run, and its reply is lost on the way back.
    guest.lose_reply("start")
    run = box.start(RunSpec("analyst", ("true",), clean_up=clean_up))
    calls = list(requests(box))
    # The same request, but each send carries the host's clock as of that send.
    times = [payload.pop("host_time") for _, payload in calls]
    assert times[0] <= times[1] <= time.time()
    assert len(calls) == 2 and calls[0] == calls[1]
    assert calls[0][1]["run_id"] == run.run_id
    assert calls[0][1]["clean_up"] is clean_up
    # The guest reconciled the retry with the run it had launched: one run, running.
    assert [entry.run_id for entry in box.runs()] == [run.run_id]
    assert box.status(run)["running"] is True

    guest.lost = True
    with pytest.raises(SandboxUnavailable, match="run-known.*ps/stop or down"):
        box.start(RunSpec("analyst", ("true",), run_id="run-known"))
    guest.lost = False

    # A refusal is an answer: the guest did not launch, and nothing is retried.
    guest.requests.clear()
    with pytest.raises(RequestRefused, match="active or unresolved"):
        box.start(RunSpec("analyst", ("true",), run_id="run-refused"))
    assert [operation for operation, _ in requests(box)] == ["start"]


def test_a_launch_that_never_reached_the_guest_says_it_was_not_launched(booted):
    box, guest = booted, booted.linux.guest
    box.linux.network.enforced = False
    with pytest.raises(SandboxUnavailable, match="run-unsent was not launched") as raised:
        box.start(RunSpec("analyst", ("true",), run_id="run-unsent"))
    assert "outcome unknown" not in str(raised.value)
    assert requests(box) == []
    box.linux.network.enforced = True

    # Once one attempt may have reached the guest, the outcome is unknown: here the
    # connection drops, and the boundary is gone before the retry.
    controller = box.linux.popen_factory

    def lost_with_the_boundary(argv, **options):
        box.linux.network.enforced = False
        return controller(argv, **options)

    guest.lost = True
    box.linux.popen_factory = lost_with_the_boundary
    with pytest.raises(SandboxUnavailable, match="Launch outcome unknown for run-lost") as raised:
        box.start(RunSpec("analyst", ("true",), run_id="run-lost"))
    assert isinstance(raised.value.__cause__, RequestNotSent)
    # The retry's own failure says why, as the not-launched report does.
    assert str(raised.value).endswith(f"ps/stop or down: {raised.value.__cause__}")
    assert [operation for operation, _ in requests(box)] == ["start"]


@pytest.mark.parametrize(("failure", "kind"), [
    (OSError("volume full"), SandboxUnavailable),
    (KeyError("generation"), KeyError),
])
def test_up_reports_a_host_failure_as_an_outage_and_a_bug_as_itself(box, failure, kind):
    def broken(*, checkpoint=lambda: None):
        raise failure

    box.linux.up = broken
    with pytest.raises(kind) as raised:
        box.up()
    assert (raised.value is failure) is (kind is not SandboxUnavailable)


def test_retirement_revokes_the_guest_account_and_the_file_server_login(booted):
    box = booted
    box.file_server.provision("analyst", Organization("founder/analyst"))
    assert box.file_server.credentials("analyst")
    box.retire("analyst")
    assert requests(box, "retire") == [{"role_id": "analyst"}]
    assert box.file_server.retired_roles() == {"analyst"}
    with pytest.raises(RequestRefused, match="no file server login"):
        box.file_server.credentials("analyst")
    box.start(RunSpec("active", ("true",), run_id="run-a"))
    with pytest.raises(RequestRefused, match="Stop and resolve"):
        box.retire("active")
    assert requests(box, "retire") == [{"role_id": "analyst"}]


@pytest.mark.parametrize("flag", ["running", "unresolved"])
def test_purge_refuses_running_or_unresolved_runs_and_delegates_scopes(booted, monkeypatch, flag):
    box = booted
    box.file_server.provision("analyst", Organization("founder/analyst"))
    run = started(box, "analyst")
    finish(box, run)
    tree = box.linux.guest.tree / "srv/firm"
    home = next((box.linux.guest.tree / "home").iterdir())
    (tree / "org/founder/analyst/work/note.txt").write_text("hi")
    (home / "work/private.txt").write_text("secret")
    box.retire("analyst")

    with pytest.raises(ValueError, match="Select at least one of"):
        box.purge("analyst", home=False, workspace=False)

    monkeypatch.setattr(box, "states", lambda: [{"role_id": "analyst", flag: True}])
    with pytest.raises(RequestRefused, match="Stop and resolve.*purging"):
        box.purge("analyst")

    monkeypatch.setattr(box, "states", lambda: [])
    ws_only = box.purge("analyst", home=False, workspace=True)
    assert ws_only == {
        "role_id": "analyst",
        "workspace": {"role_id": "analyst", "purged": True, "path": "org/founder/analyst/work"},
    }
    assert not (tree / "org/founder/analyst").exists()
    assert (home / "work/private.txt").exists()

    home_only = box.purge("analyst", home=True, workspace=False)
    assert home_only["role_id"] == "analyst"
    assert set(home_only) == {"role_id", "home"}
    assert home_only["home"]["purged"] == "analyst"
    assert not (home / "work").exists()

    both = box.purge("analyst")
    assert both["workspace"] == {"role_id": "analyst", "purged": False, "path": None}
    assert both["home"]["purged"] == "analyst"


def test_data_status_names_the_owner_mount(booted):
    box = booted
    status = box.data_status()
    port = read_record(box.file_server.record)["port"]
    assert status["storage"] == "linux-vm"
    assert status["url"] == f"smb://firmowner@firm-{port}.localhost:{port}/firm"
    layout = box.layout("analyst")
    assert layout.organization == layout.drive + "/org"
    assert layout.workspace("a/b") == layout.drive + "/org/a/b/work"


def test_emergency_shutdown_attempts_linux_even_if_the_mac_stop_fails(box):
    calls = []

    def fail():
        calls.append("mac")
        raise SandboxUnavailable("macOS did not stop")

    box.mac.force_down = fail
    box.linux.force_down = lambda: calls.append("linux")
    box._runtime_tunnel = SimpleNamespace(close=lambda: calls.append("runtime-tunnel"))
    with pytest.raises(SandboxUnavailable, match="macOS did not stop"):
        box.down(force=True)
    assert calls == ["mac", "linux", "runtime-tunnel"]


def test_a_forced_stop_reports_every_failed_step_as_one_outage(box):
    """Named failures and host failures are collected from every step, not the first."""
    calls = []

    def mac_fails():
        calls.append("mac")
        raise SandboxUnavailable("macOS did not stop")

    def files_fail():
        calls.append("files")
        raise OSError("the forward's socket is gone")

    box.mac.force_down = mac_fails
    box.linux.force_down = lambda: calls.append("linux")
    box.file_server.stop = files_fail
    box._runtime_tunnel = SimpleNamespace(close=lambda: calls.append("runtime-tunnel"))
    with pytest.raises(SandboxUnavailable) as failure:
        box.force_down()
    assert calls == ["mac", "linux", "files", "runtime-tunnel"]
    message = str(failure.value)
    assert message.startswith("Firm emergency shutdown requires attention: ")
    assert "macOS did not stop" in message and "the forward's socket is gone" in message
    assert isinstance(failure.value.__cause__, SandboxUnavailable)
    assert not any(event["kind"] == "firm.stopped" for event in box.events())


def test_a_forced_stops_programming_error_surfaces_as_itself_after_every_step(box):
    """A bug is never reported as an outage, nor does it skip the steps after it."""
    calls = []

    def defective():
        calls.append("linux")
        raise KeyError("a bug in the Linux power-off")

    def files_fail():
        calls.append("files")
        raise SandboxUnavailable("the forward did not close")

    box.mac.force_down = lambda: calls.append("mac")
    box.linux.force_down = defective
    box.file_server.stop = files_fail
    box._runtime_tunnel = SimpleNamespace(close=lambda: calls.append("runtime-tunnel"))
    with pytest.raises(KeyError, match="a bug") as failure:
        box.down(force=True)
    assert calls == ["mac", "linux", "files", "runtime-tunnel"]
    assert not isinstance(failure.value, SandboxUnavailable)
    assert any("the forward did not close" in note for note in failure.value.__notes__)


def test_a_graceful_stop_attempts_every_step_whatever_an_earlier_one_raised(booted):
    """A forward that would not close never leaves a VM running."""
    box, calls = booted, []

    def files_fail():
        calls.append("files")
        raise SandboxUnavailable("the forward did not close")

    def recorded(name, down):
        def call():
            calls.append(name)
            return down()
        return call

    box.file_server.stop = files_fail
    box.mac.down = recorded("mac", box.mac.down)
    box.linux.down = recorded("linux", box.linux.down)
    with pytest.raises(SandboxUnavailable) as failure:
        box.down()
    assert calls == ["files", "mac", "linux"]
    assert not box.linux.running and not box.mac.running
    assert str(failure.value) == (
        "The firm's VMs did not stop: file server: the forward did not close"
    )
    assert not any(event["kind"] == "firm.stopped" for event in box.events())


def test_shutdown_refuses_foreign_active_run_but_independent_stop_works(box):
    box.up()
    first = box.start(RunSpec("first", ("true",), run_id="run-a"))
    second = box.start(RunSpec("second", ("true",), run_id="run-b"))
    with pytest.raises(RuntimeError, match="unrecognized"):
        box.down(expected_runs=(first,))
    assert box.infrastructure_status()["running"]
    box.stop(first)
    assert box.status(second)["running"]
    box.down(expected_runs=(first, second))
    assert not box.infrastructure_status()["running"]
    assert all(box.linux.guest.role_process(run.run_id).exited for run in (first, second))
    assert requests(box, "stop") == [{"run_id": first.run_id}, {"run_id": second.run_id}]


def test_vm_generation_and_run_ids_are_preserved_in_inventory(box):
    box.up()
    run = box.start(RunSpec("analyst", ("true",), run_id="run-fixed"))
    assert box.runs() == [run]
    assert box.current("analyst") == run
    assert box.identity() == Sandbox(box.config).identity()
    with pytest.raises(RequestRefused, match="discarded VM generation") as refusal:
        box.status(Run("analyst", "run-old", "generation-old"))
    assert refusal.value.code == DISCARDED_GENERATION


def test_inventory_carries_each_runs_status_from_one_runs_call(box):
    box.up()
    first = box.start(RunSpec("analyst", ("true",), run_id="run-a"))
    second = box.start(RunSpec("writer", ("true",), run_id="run-b"))
    box.linux.guest.requests.clear()
    inventory = box.inventory()
    assert [operation for operation, _ in requests(box)] == ["runs"]
    assert set(inventory) == {"run-a", "run-b"}
    run, info = inventory["run-a"]
    assert run == first and info["running"] is True
    assert info["observation"] == "guest-controller"
    assert inventory["run-b"][0] == second


def test_logs_reads_the_whole_log_without_an_offset(booted):
    run = started(booted, "analyst")
    finish(booted, run, b"line one\nline two\n")
    assert booted.logs(run) == b"line one\nline two\n"


def test_logs_with_an_offset_reads_only_the_remaining_tail(booted):
    run = started(booted, "analyst")
    finish(booted, run, b"0123456789")
    booted.linux.guest.requests.clear()
    assert booted.logs(run, offset=4) == b"456789"
    reads = requests(booted, "logs")
    assert reads[0]["offset"] == 4
    assert len(reads) == 2  # the tail, then the empty page that says it ended


def test_logs_bounded_by_a_known_size_never_asks_for_the_empty_page(booted):
    run = started(booted, "analyst")
    finish(booted, run, b"0123456789")
    booted.linux.guest.requests.clear()
    assert booted.logs(run, offset=4, until=10) == b"456789"
    assert [op for op, _ in requests(booted)] == ["logs"]


def test_logs_excludes_growth_past_a_known_size(booted):
    # The log grows past ``until`` after the caller's stat but before this read;
    # the bound must still hold even though the guest now has more to offer.
    run = started(booted, "analyst")
    finish(booted, run, b"0123456789" + b"grown after the stat was taken")
    booted.linux.guest.requests.clear()
    assert booted.logs(run, offset=4, until=10) == b"456789"
    assert [op for op, _ in requests(booted)] == ["logs"]


def test_current_selects_latest_completed_run_by_timestamp(booted):
    # Run IDs order as the runs do, so a tie on the clock picks the same run.
    old = started(booted, "analyst", run_id="run-a")
    finish(booted, old)
    new = started(booted, "analyst", run_id="run-b")
    finish(booted, new)
    ended = {run.run_id: booted.status(run)["ended"] for run in (old, new)}
    assert ended[old.run_id] <= ended[new.run_id]
    assert booted.current("analyst").run_id == new.run_id


def test_private_layout_rejects_role_path_traversal(box):
    with pytest.raises(ValueError):
        box.layout("../other")


def test_stop_retains_guest_data(box):
    disk = box.config.durable / "project-sentinel"
    disk.write_text("keep")
    box.up()
    box.down()
    assert box.state() == "stopped"
    assert disk.read_text() == "keep"


def test_state_reports_partial_when_only_one_vm_is_up(box):
    box.linux.running = True
    assert box.state() == "partial"
    assert box.infrastructure_status()["running"] is None


def test_state_is_changing_while_another_callers_lifecycle_operation_holds_the_vms(box):
    from firm_sandbox import locking

    def mid_boot():
        # Lima calls a VM part-way through its boot broken; a listing must not repeat it.
        raise VMStateError("Broken")

    box.linux._running = mid_boot
    with locking.hold(box.firm_locks, locking.LIFECYCLE):
        assert box.state() == "changing"
    assert box.state() == "recovery_required"
    # The operation's own reading is of the VMs it holds, never of itself changing them.
    with locking.lifecycle_locked(box.firm_locks, exclusive=True):
        assert box.state() == "recovery_required"


@pytest.mark.parametrize("failure", [
    VMStateError("Broken"),
    # Lima's listing that does not finish in time is a VM that cannot say, too.
    subprocess.TimeoutExpired(["limactl", "list", "--json", "linux"], 120),
    PermissionError("the VM's record cannot be read"),
])
def test_state_reports_unobservable_vm_without_claiming_stopped(box, failure):
    def broken():
        raise failure

    box.linux._running = broken
    result = box.infrastructure_status()
    assert result["state"] == "recovery_required" and result["running"] is None
    assert result["errors"]["linux"] == str(failure)
    box.mac.running = True
    assert box.infrastructure_status()["running"] is None


def test_a_bug_reading_a_vms_state_is_raised_never_its_recovery(box):
    def broken():
        raise RuntimeError("a bug in the state read")

    box.linux._running = broken
    with pytest.raises(RuntimeError, match="a bug in the state read") as raised:
        box.infrastructure_status()
    assert not isinstance(raised.value, SandboxError)


def test_a_bug_in_a_resource_sample_is_raised_never_an_unknown_vm(booted, monkeypatch):
    def broken(vm):
        raise RuntimeError("a bug in the host's footprint read")

    monkeypatch.setattr(sandbox, "vm_process", broken)
    with pytest.raises(RuntimeError, match="footprint read") as raised:
        booted.resources()
    assert not isinstance(raised.value, SandboxError)


def test_the_stand_ins_forced_stop_reads_its_runtime_check_as_the_driver_does(
    box, monkeypatch
):
    def runtime_check(failure):
        def verify():
            raise failure

        monkeypatch.setattr(box.linux.paths, "verify_runtime", verify)

    runtime_check(RequestRefused("the runtime may be another firm's"))
    with pytest.raises(SandboxUnavailable, match="requires attention"):
        box.linux.force_down()
    runtime_check(RuntimeError("a bug in the runtime check"))
    with pytest.raises(RuntimeError, match="a bug in the runtime check") as raised:
        box.linux.force_down()
    assert not isinstance(raised.value, SandboxError)


def test_a_firm_whose_records_cannot_be_read_is_unavailable_as_its_sandbox_is_built(
    tmp_path, guest
):
    """The runtime lists such a firm's sandbox as unknown, catching only the named kinds."""
    config = Config(tmp_path)
    simulated(config, guest).linux.up()
    record = config.durable / "linux" / "vm.json"
    record.chmod(0o000)
    try:
        with pytest.raises(SandboxUnavailable, match="records cannot be read") as raised:
            simulated(config, guest)
    finally:
        record.chmod(0o600)
    assert isinstance(raised.value.__cause__, PermissionError)


def test_stop_bounds_its_guest_call_by_its_timeout_and_refuses_unresolved_cleanup(
    booted, monkeypatch
):
    from firm_sandbox import linux_vm_guest

    box, guest = booted, booted.linux.guest
    bounds = channel_bounds(monkeypatch)
    run = started(box, "analyst")
    # The guest's settlement budget is shortened too: a stop is bounded at least by it.
    monkeypatch.setattr(linux_vm_guest, "SETTLE_TIMEOUT", 0.2)
    assert box.stop(run, timeout=0.5)["running"] is False
    assert ("stop", 0.5) in bounds
    # The guest settles the slice, but the run's own cleanup then fails: here its run
    # state was swapped for a link, which root never follows.
    second = started(box, "analyst")
    state = guest.tree / "run" / "analyst"
    shutil.rmtree(state)
    state.symlink_to(guest.tree / "etc")
    with pytest.raises(RunUnsettled, match="cleanup remains unresolved"):
        box.stop(second)


def test_a_stop_is_unsettled_only_when_the_guest_answered(booted, monkeypatch):
    """The guest's answer decides: still running, or a settlement it refused, holds this
    run; a channel that did not answer says nothing about the run and is not unsettled."""
    from firm_sandbox import linux_vm_guest

    box, guest = booted, booted.linux.guest
    run = started(box, "analyst")
    # A process that outlives its slice stop leaves the slice populated, which the guest
    # will not call settled once its own settlement budget is spent; the host's stop
    # waits longer than that budget, so it hears the refusal.
    monkeypatch.setattr(linux_vm_guest, "SETTLE_TIMEOUT", 0.2)
    guest.unkillable.add(run.run_id)
    with pytest.raises(RunUnsettled, match="slice emptiness could not be confirmed"):
        box.stop(run, timeout=5)
    assert box.status(run)["running"] is True
    guest.slice_stop_fails = True
    with pytest.raises(RunUnsettled, match="did not settle the run"):
        box.stop(run)
    guest.slice_stop_fails = False

    def lose_connection():
        guest.lost = True

    def lose_boundary():
        box.linux.network.enforced = False

    def go_silent():
        guest.silent = True

    for lose in (lose_connection, lose_boundary, go_silent):
        lose()
        with pytest.raises(SandboxUnavailable) as raised:
            box.stop(run, timeout=0.5)
        assert type(raised.value) in {SandboxUnavailable, RequestNotSent}
        guest.lost = guest.silent = False
        box.linux.network.enforced = True
    # The stop is answered (the run is ending, its supervisor not yet done), and the
    # status the host then asks for is lost.
    guest.unkillable.clear()
    guest.lose_reply("status")
    with pytest.raises(SandboxUnavailable) as raised:
        box.stop(run, timeout=1)
    assert type(raised.value) is SandboxUnavailable


def test_a_bug_in_the_guest_controller_is_no_answer_about_any_run(booted, monkeypatch):
    """The controller's own fault ends its process with its traceback: the host hears no
    answer, never a run that did not settle nor a refusal of the request."""
    from firm_sandbox import linux_vm_guest

    box = booted
    run = started(box, "analyst")
    monkeypatch.setattr(linux_vm_guest, "stop_run", lambda run_id: {}["a key a bug reads"])
    with pytest.raises(SandboxUnavailable, match="KeyError: 'a key a bug reads'") as raised:
        box.stop(run, timeout=30)
    assert type(raised.value) is SandboxUnavailable
    monkeypatch.setattr(linux_vm_guest, "runs", lambda: [].no_such_attribute)
    with pytest.raises(SandboxUnavailable, match="AttributeError") as raised:
        box.inventory()
    assert type(raised.value) is SandboxUnavailable


def test_a_run_the_host_built_wrongly_is_its_own_error_and_never_sent(booted):
    box = booted
    run = started(box, "analyst")
    stranger = Run(run.role_id, "Not An Identifier", run.vm_generation)
    box.linux.guest.requests.clear()
    for call in (lambda: box.stop(stranger, timeout=30), lambda: box.status(stranger)):
        with pytest.raises(ValueError):
            call()
    assert requests(box) == []


def test_a_run_the_guest_does_not_know_is_refused_not_unsettled(booted):
    box = booted
    run = started(box, "analyst")
    unknown = Run(run.role_id, "run-never-launched", run.vm_generation)
    with pytest.raises(RequestRefused, match="No run run-never-launched") as raised:
        box.stop(unknown, timeout=30)
    assert type(raised.value) is not RunUnsettled and raised.value.code is None


def test_a_host_refusal_on_the_way_to_the_guest_is_not_the_runs_answer(booted):
    """Only what the guest itself refused says the run did not settle: the host's own
    refusal of an unsafe runtime directory stands as itself, with nothing sent."""
    from firm_sandbox.host_paths import UnsafeDirectory

    box = booted
    run = started(box, "analyst")
    runtime = box.linux.paths.runtime
    box.linux.guest.requests.clear()
    runtime.chmod(0o755)
    try:
        with pytest.raises(UnsafeDirectory) as raised:
            box.stop(run, timeout=30)
        assert not isinstance(raised.value, RunUnsettled)
        assert requests(box) == []
    finally:
        runtime.chmod(0o700)
    assert box.stop(run, timeout=30)["running"] is False


@pytest.mark.parametrize("code", ["disk_full", "station_busy", "needs_recovery", "busy"])
def test_a_guest_naming_a_code_it_does_not_define_is_unavailable(booted, monkeypatch, code):
    """A guest's refusal carries only the codes its controller defines: one of the host's
    own (or the Mac's) from the Linux guest is no reply the host may act on."""
    from firm_sandbox import linux_vm_guest

    box = booted
    run = started(box, "analyst")

    def forged(run_id):
        raise linux_vm_guest.Refused("Mac station 1 has 0 bytes free", code=code)

    monkeypatch.setattr(linux_vm_guest, "status", forged)
    with pytest.raises(SandboxUnavailable, match="does not define") as raised:
        box.status(run)
    assert type(raised.value) is SandboxUnavailable


def test_a_stop_bounded_below_the_guests_settlement_is_refused_before_it_is_sent(
    booted, monkeypatch
):
    """The guest answers a stop only once its settlement budget allows, so a bound below
    that budget could never be answered: the caller's error, with nothing sent. The
    budget is the guest's own constant, so shortening it moves the floor with it."""
    from firm_sandbox import linux_vm_guest

    box = booted
    run = started(box, "analyst")
    box.linux.guest.requests.clear()
    for timeout in (0, 0.2, linux_vm_guest.SETTLE_TIMEOUT - 0.5, float("inf"), "30"):
        with pytest.raises(ValueError, match="at least the guest's"):
            box.stop(run, timeout=timeout)
    assert requests(box) == []
    monkeypatch.setattr(linux_vm_guest, "SETTLE_TIMEOUT", 0.1)
    assert box.stop(run, timeout=0.2)["running"] is False


def test_emergency_stop_powers_off_before_tunnel_cleanup(box):
    events = []
    box.mac.force_down = lambda: events.append("power-off")
    box.linux.force_down = lambda: events.append("linux-off")
    box._runtime_tunnel = type(
        "Tunnel", (), {"close": lambda self: events.append("tunnel-close")}
    )()
    box.down(force=True)
    assert events == ["power-off", "linux-off", "tunnel-close"]
    assert box._runtime_tunnel is None


def test_emergency_stop_powers_off_linux_before_waiting_on_the_file_server(box):
    # A wedged guest call holds the file server's lock until the guest is gone.
    events = []
    box.mac.force_down = lambda: events.append("mac-off")
    box.linux.force_down = lambda: events.append("linux-off")
    box.file_server.stop = lambda: events.append("files-stop")
    box.down(force=True)
    assert events[:3] == ["mac-off", "linux-off", "files-stop"]


def test_stopped_vm_still_cleans_runtime_tunnel(box):
    closed = []
    box._runtime_tunnel = type("Tunnel", (), {"close": lambda self: closed.append(True)})()
    box.down()
    assert closed == [True]


def test_lifecycle_and_transport_acquire_one_shared_lock(booted, monkeypatch):
    from contextlib import contextmanager

    from firm_sandbox import locking

    box = booted
    acquired = []

    @contextmanager
    def lock(directory, name, **options):
        acquired.append((directory, name, options))
        yield

    monkeypatch.setattr(locking, "locked", lock)
    box.runs()
    assert acquired == [(box.config.locks, "lifecycle", {"shared": True})]
    assert [operation for operation, _ in requests(box)] == ["runs"]


def lifecycle_lock_held(config):
    """Whether another holder has the firm's lifecycle lock file, probed without waiting."""
    import fcntl

    with (config.locks / "lifecycle").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False


def test_sandbox_and_station_share_one_firm_lifecycle_lock(box):
    held = []
    station = box.mac_station(1)
    station.probe = lambda: (
        held.append(("station", lifecycle_lock_held(box.config)))
        or SimpleNamespace(request=lambda op: {}, close=lambda: None)
    )
    linux_up = box.linux.up

    def up(**_):
        held.append(("sandbox", lifecycle_lock_held(box.config)))
        station.helper_status()
        return linux_up()

    box.linux.up = up
    box.up()
    station.helper_status()
    assert not lifecycle_lock_held(box.config)
    assert held == [("sandbox", True), ("station", True), ("station", True)]
    assert box.firm_locks == box.mac.firm_locks == station.firm_locks == box.config.locks


def test_up_checks_admission_between_mac_boot_phases(box, tunnels):
    phases = []

    def boot(*, checkpoint):
        checkpoint()
        phases.append("started")
        # An emergency stop that lands while Lima boots the Mac.
        box._force_stopped.set()
        checkpoint()
        phases.append("initialized")
        box.mac.running = True

    box.mac.up = boot
    with pytest.raises(RuntimeError, match="force-stopped"):
        box.up()
    assert phases == ["started"]
    assert file_requests(box) == [] and tunnels.log == []
    assert not box.mac.running and box.linux.calls == ["up", "force-down"]


def test_up_is_rejected_until_emergency_shutdown_finishes(box):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    stopping, release = Event(), Event()

    def power_off():
        stopping.set()
        assert release.wait(2)
        box.mac.running = False

    box.mac.force_down = power_off
    with ThreadPoolExecutor(max_workers=1) as pool:
        shutdown = pool.submit(box.force_down)
        try:
            assert stopping.wait(2)
            with pytest.raises(RuntimeError, match="Emergency shutdown"):
                box.up()
            assert box._force_stopped.is_set()
        finally:
            release.set()
        assert shutdown.result(2) == {"running": False}
    assert not box.mac.running
    box.up()
    assert box.mac.running and box.linux.running


def test_emergency_shutdown_drains_boot_and_stops_a_late_start(box):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    booting, release, first_stop = Event(), Event(), Event()
    events = []

    def boot(**_):
        booting.set()
        assert release.wait(2)
        events.append("boot")
        return {}

    def power_off():
        events.append("stop")
        first_stop.set()

    box.linux.up = boot
    box.mac.force_down = power_off
    with ThreadPoolExecutor(max_workers=2) as pool:
        startup = pool.submit(box.up)
        assert booting.wait(2)
        shutdown = pool.submit(box.force_down)
        try:
            assert first_stop.wait(2)
            assert not shutdown.done()
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="force-stopped"):
            startup.result(2)
        assert shutdown.result(2) == {"running": False}
    assert events == ["stop", "boot", "stop", "stop"]
    assert box._pending_boots == 0
    assert box._force_stopped.is_set()


def test_replace_discards_both_guests_and_the_file_server_ledger(box, monkeypatch):
    from firm_sandbox.mac_station import DIRTY_MARKER

    box.up()
    box.down()
    box.linux.calls.clear()
    assert box.file_server.record.exists()
    box.mac_station(1).root.mkdir(parents=True, exist_ok=True, mode=0o700)
    (box.mac_station(1).root / DIRTY_MARKER).write_text("unverified")
    calls = []
    monkeypatch.setattr(box, "down", lambda: calls.append("down"))
    monkeypatch.setattr(box, "up", lambda: calls.append("up") or {"replaced": True})
    box.mac._image_base = lambda image: calls.append(("image", image))
    box.mac.remove = lambda: calls.append(
        ("remove", (box.mac_station(1).root / DIRTY_MARKER).exists())
    )
    assert box.replace() == {"replaced": True}
    configured = Path(box.config.mac_image).resolve()
    assert calls == [("image", configured), "down", ("remove", True), "up"]
    assert box.linux.calls == ["remove"] and not box.file_server.record.exists()
    assert not (box.mac_station(1).root / DIRTY_MARKER).exists()
    assert box.mac.image == Path(box.config.mac_image).resolve()


def test_mac_replace_refuses_a_running_firm(box):
    box.up()
    with pytest.raises(RuntimeError, match="Stop the firm"):
        box.mac_replace()


def test_mac_replace_refuses_under_a_held_station_lock(box):
    from firm_sandbox.mac_station import station_lock

    held = station_lock(box.firm_locks, 1)
    try:
        with pytest.raises(RequestRefused, match="already leased"):
            box.mac_replace()
    finally:
        held.release()


def test_mac_replace_leaves_the_linux_record_and_disk_untouched(box, tunnels):
    box.up()
    box.down()
    box.linux.calls.clear()
    tunnels.log.clear()
    ledger = box.file_server.record.read_bytes()
    assert box.mac_replace() == {"replaced": True}
    assert box.linux.calls == []
    # The file server's ledger of the Linux guest's accounts is kept, its forwards shut.
    assert box.file_server.record.read_bytes() == ledger and tunnels.log == []


def test_mac_replace_discards_lease_records_and_markers(box, tunnels):
    from firm_sandbox.mac_station import DIRTY_MARKER

    box.mac_station(1).root.mkdir(parents=True, mode=0o700)
    (box.mac_station(1).root / DIRTY_MARKER).write_text("unverified")
    (box.mac_station(1).root / "leases").mkdir()
    lease_id = "a" * 32
    (box.mac_station(1).root / "leases" / f"{lease_id}.json").write_text(
        json.dumps({"lease_id": lease_id, "role_id": "analyst"})
    )
    # The tunnel's own record, which a crash leaves behind with the lease's.
    forward = ["-R", "127.0.0.1:2222:127.0.0.1:60022"]
    box.linux.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    tunnel_record = box.linux.root / f"mac-lease-{lease_id}.json"
    tunnel_record.write_text(json.dumps({"generation": "a" * 32, "forward": forward}))
    tunnel_record.chmod(0o600)
    # The Mac's own ssh.config went with an earlier, interrupted attempt.
    box.mac.ssh_port = lambda: (_ for _ in ()).throw(FileNotFoundError("ssh.config"))
    assert box.mac_replace() == {"replaced": True}
    assert not (box.mac_station(1).root / DIRTY_MARKER).exists()
    assert not (box.mac_station(1).root / "leases" / f"{lease_id}.json").exists()
    # A lease left over from a crash is closed by the binding its tunnel recorded.
    assert ("close", "mac-lease-" + lease_id) in tunnels.log
    assert not tunnel_record.exists()
    # Every step repeats, so an interrupted call is finished by calling it again.
    assert box.mac_replace() == {"replaced": True}


def test_mac_replace_validates_the_configured_image_before_removing_the_mac(box):
    calls = []
    box.mac._image_base = lambda image: calls.append(("image", image))
    box.mac._clone = lambda image: calls.append(("clone", image))
    box.mac.remove = lambda: calls.append("remove")
    assert box.mac_replace() == {"replaced": True}
    # No clone here: the next up() clones the configured image, as a first up() does.
    assert calls == [("image", Path(box.config.mac_image).resolve()), "remove"]
    assert box.mac.image == Path(box.config.mac_image).resolve()
    assert box.mac.running is False


def test_mac_replace_keeps_the_mac_when_the_configured_image_is_refused(box):
    calls = []

    def refuse(image):
        raise ValueError("Base image must be stopped before cloning")

    box.mac._image_base = refuse
    box.mac.remove = lambda: calls.append("remove")
    with pytest.raises(ValueError, match="must be stopped"):
        box.mac_replace()
    assert calls == []


def test_mac_restart_cycles_the_machine_and_refuses_either_lease(
    two_stations, monkeypatch, tunnels
):
    from firm_sandbox.mac_station import station_lock

    box, calls = two_stations, []
    box.up()
    box.linux.calls.clear()
    box.linux.guest.requests.clear()
    tunnels.log.clear()
    monkeypatch.setattr(box.mac, "down", lambda: calls.append("down"))
    monkeypatch.setattr(box.mac, "up", lambda: calls.append("up") or setattr(
        box.mac, "running", True) or {"ready": True})
    assert box.mac_restart()["ready"] is True
    assert calls == ["down", "up"]
    # The forwards are opened again without rewriting the Linux guest's grants.
    assert box.linux.calls == [] and file_requests(box) == []
    assert tunnels.log == FILES_OPENED
    for number in box.mac.stations:
        held = station_lock(box.firm_locks, number)
        try:
            with pytest.raises(RequestRefused, match="already leased"):
                box.mac_restart()
        finally:
            held.release()
    assert calls == ["down", "up"]


@pytest.mark.parametrize(("running", "boots"), [(False, True), (True, False)])
def test_export_boots_only_a_stopped_linux_vm_and_stops_it_again(box, running, boots, tunnels):
    box.linux.up()  # A VM that has booted before, so its guest has data to export.
    box.linux.calls.clear()
    box.linux.running = running
    box.linux.export = lambda destination, *, root, homes: box.linux.calls.append(
        ("export", destination, root, homes, box.linux.running)
    ) or ["drive/escape"]
    assert box.export(Path("/export"), homes=True, boot=True) == ["drive/escape"]
    export = ("export", Path("/export"), "/srv/firm", True, True)
    assert box.linux.calls == (["up", export, "down"] if boots else [export])
    assert box.linux.running is running and box.mac.running is False
    # Without the file server: no grants rewritten, no forward opened.
    assert file_requests(box) == [] and tunnels.log == []


def test_export_without_boot_uses_only_the_running_linux_vm(box):
    box.linux.export = lambda destination, *, root, homes: box.linux.calls.append("export") or []
    with pytest.raises(RuntimeError, match="may not boot it"):
        box.export(Path("/export"))
    box.linux.running = True
    assert box.export(Path("/export")) == []
    assert box.linux.calls == ["export"]


def test_never_ready_vm_exports_empty_drive_without_boot(box, tmp_path):
    box.linux._state = lambda: {"ready": False}
    assert box.export(tmp_path, homes=True, boot=True) == []
    assert (tmp_path / "drive").is_dir()
    assert box.linux.calls == []


def test_discard_removes_both_guests_for_good_and_keeps_host_records(box, monkeypatch):
    from firm_sandbox.mac_station import DIRTY_MARKER

    box.up()
    box.down()
    box.linux.calls.clear()
    box.mac.calls.clear()
    assert box.file_server.record.exists()
    box.mac_station(1).root.mkdir(parents=True, exist_ok=True, mode=0o700)
    (box.mac_station(1).root / DIRTY_MARKER).write_text("unverified")
    (box.mac_station(1).root / "leases").mkdir()
    (box.mac_station(1).root / "leases" / "lease.json").write_text("{}")
    box.mac.remove = lambda: box.mac.calls.append(
        ("remove", (box.config.durable / sandbox.DISCARDED).exists())
    )
    box.linux.running = True
    with pytest.raises(RuntimeError, match="Stop the firm's VMs"):
        box.discard()
    box.linux.running = False
    assert box.state() == "stopped"
    assert box.discard() == {"discarded": True}
    assert box.mac.calls == [("remove", True)]
    assert box.linux.calls == ["remove"] and not box.file_server.record.exists()
    assert (box.mac_station(1).root / "leases" / "lease.json").exists()
    assert box.state() == "discarded"
    assert box.discard() == {"discarded": True}  # finishes an interrupted discard
    for operation in (box.up, box.replace, lambda: box.export(Path("/export"), boot=True)):
        with pytest.raises(RuntimeError, match="were discarded"):
            operation()
    assert box.linux.calls == ["remove", "remove"]


def test_remove_runtimes_clears_both_vms_places_whatever_is_configured(box):
    """What a firm's VMs keep outside its directory goes before the directory does. A Mac
    the firm no longer configures left its runtime there as well."""
    from firm_sandbox import lima_paths as paths_module

    runtimes = []
    for instance in ("linux", "mac"):
        paths = paths_module.lima_paths(box.config.durable / instance, instance=instance)
        paths.prepare()
        assert paths.projected and paths.runtime.is_dir()
        runtimes.append(paths.runtime)
    box.mac = None
    box.remove_runtimes()
    assert not any(runtime.exists() for runtime in runtimes)
    box.remove_runtimes()  # nothing left is not a failure


# ---- the Mac lease facade ---------------------------------------------------------------

GIB = 1 << 30
LEASING_ROLES = ("r-e1", "r-e2", "r-e3")


def leasable(box, monkeypatch, tunnels):
    """A booted firm whose every station is ready to lease, its guest run by the real
    controller, and what was asked of the Mac and of the host's forwards on the way
    forgotten.

    Each role that leases here has its drive and a run, as a lease is held for a
    running activation: the station mounts the role's drive with its own login, and its
    key goes into that run's credentials.
    """
    box.up()
    running = {run.role_id for run, info in box.inventory().values() if info["running"]}
    for role in LEASING_ROLES:
        box.file_server.provision(role, Organization(f"founder/{role}"))
        if role not in running:
            started(box, role)
    monkeypatch.setattr(
        "firm_sandbox.mac_station.generate_key_pair",
        lambda: (b"PRIVATE KEY MATERIAL", "ssh-ed25519 AAAAC3 firm-mac-lease"),
    )
    for number in box.mac.stations:
        box.mac_station(number).root.mkdir(parents=True, exist_ok=True, mode=0o700)
    box.mac.guest.requests.clear()
    tunnels.log.clear()
    return box


def mac_operations(box):
    """What the Mac's guest controller was sent, by operation."""
    return [operation for operation, _ in box.mac.guest.requests]


@pytest.fixture
def leased(box, tunnels, monkeypatch):
    return leasable(box, monkeypatch, tunnels)


@pytest.fixture
def leased_pair(two_stations, tunnels, monkeypatch):
    return leasable(two_stations, monkeypatch, tunnels)


def test_mac_acquire_opens_the_lease_tunnel_and_hands_the_key_to_the_role(leased, tunnels):
    box = leased
    lease = box.mac_acquire("r-e1", "activation-1")
    assert set(lease) == {
        "lease_id", "station", "ssh_host", "ssh_port", "user", "drive", "project_dir",
        "scratch", "key_path", "disk", "disk_reclaimed", "disk_refusals",
    }
    assert lease["disk_refusals"] == []
    assert lease["disk"] == {"free_bytes": 60 * GIB, "total_bytes": 100 * GIB}
    assert lease["disk_reclaimed"] == 0
    assert lease["scratch"] == "/Users/firmstation1/scratch"
    assert "PRIVATE" not in json.dumps(lease)
    assert lease["station"] == 1
    assert lease["ssh_host"] == "127.0.0.1" and lease["ssh_port"] == 2222
    assert lease["project_dir"] == "/Users/firmstation1/drive/org/founder/r-e1/work"
    # The key is a credential of the role's running activation, as the guest wrote it.
    credentials = box.linux.guest.tree / "run" / "r-e1" / "credentials"
    assert lease["key_path"] == f"{credentials}/mac-{lease['lease_id']}"
    assert (credentials / f"mac-{lease['lease_id']}").read_bytes() == b"PRIVATE KEY MATERIAL"
    name = "mac-lease-" + lease["lease_id"]
    assert tunnels.log == [("start", name)]
    tunnel = tunnels.log and box._lease_tunnel(lease["lease_id"], 1)
    assert tunnel.options["host"] == "lima-linux"
    assert tunnel.options["forward"] == ("-R", "127.0.0.1:2222:127.0.0.1:60022")
    assert tunnel.options["root"] == box.linux.root
    assert tunnel.options["generation"]() == box.linux._state()["generation"]
    (written,) = requests(box, "write-credential")
    assert written == {
        "role_id": "r-e1",
        "name": "mac-" + lease["lease_id"],
        "data": base64.b64encode(b"PRIVATE KEY MATERIAL").decode(),
    }
    mounted = next(
        payload for operation, payload in box.mac.guest.requests if operation == "station-mount"
    )
    # The station mounts the role's drive with the role's own file server login.
    assert mounted["drive"] == box.file_server.credentials("r-e1").request()
    status = box.mac_status()
    assert status["configured"] is True and len(status["stations"]) == 1
    assert status["stations"][0]["held"] is True
    assert status["stations"][0]["holder"] == "r-e1"
    # The firm's only station is taken, so the next caller waits for it.
    with pytest.raises(RequestRefused, match="already leased") as busy:
        box.mac_acquire("r-e2", "activation-2")
    assert busy.value.code == STATION_BUSY
    result = box.mac_release(lease["lease_id"])
    assert result["clean"] is True
    assert result["disk"] == {"free_bytes": 60 * GIB, "total_bytes": 100 * GIB}
    assert result["disk_reclaimed"] == 0
    assert result["checks"]["access_revoked"]["tunnel_closed"] is True
    assert tunnels.log[-1] == ("close", name)
    assert not (box.linux.root / f"{name}.json").exists()
    assert box.mac_release(lease["lease_id"]) == {
        "status": "ok", "lease_id": lease["lease_id"], "gone": True,
    }
    assert box.mac_status()["stations"][0]["held"] is False
    events = box.events()
    assert [event["kind"] for event in events[-2:]] == ["mac.acquired", "mac.released"]
    assert [event["station"] for event in events[-2:]] == [1, 1]


def test_a_tunnel_that_survives_release_fails_access_revoked(leased, monkeypatch, tunnels):
    box = leased
    lease = box.mac_acquire("r-e1", "activation-1")
    tunnels.stuck.add("mac-lease-" + lease["lease_id"])
    result = box.mac_release(lease["lease_id"])
    assert result["clean"] is False
    assert result["checks"]["access_revoked"] == {
        "ok": False, "key_present": False, "sessions": [], "tunnel_closed": False,
    }
    assert box.mac_status()["stations"][0]["dirty"] is True


def test_mac_recover_cli_revokes_the_stale_lease_tunnel(leased, monkeypatch, capsys, tunnels):
    import sys

    from firm_sandbox import cli

    box = leased
    lease = box.mac_acquire("r-e1", "activation-1")
    tunnels.stuck.add("mac-lease-" + lease["lease_id"])
    assert box.mac_release(lease["lease_id"])["clean"] is False
    tunnels.stuck.clear()
    monkeypatch.setattr(cli.Config, "load", lambda firm, path=None: box.config)
    monkeypatch.setattr(cli, "Sandbox", lambda config: box)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "firm-sandbox",
            "--config",
            str(config_file(box.config.root)),
            "mac-recover",
            "--station",
            "1",
            "--confirm-cleanup",
        ],
    )
    cli.main()
    result = json.loads(capsys.readouterr().out)
    assert result["recovered"] is True
    assert result["checks"]["access_revoked"]["tunnel_closed"] is True
    assert tunnels.log[-1] == ("close", "mac-lease-" + lease["lease_id"])
    assert box.mac_status()["stations"][0]["dirty"] is False


def test_mac_acquire_releases_the_lease_when_the_key_cannot_reach_the_role(leased, tunnels):
    box = leased
    # The role's run ended as the lease was being made: the guest has nowhere to put it.
    finish(box, box.current("r-e1"))
    with pytest.raises(RequestRefused, match="no active run"):
        box.mac_acquire("r-e1", "activation-1")
    assert [kind for kind, _ in tunnels.log] == ["start", "close"]
    assert box.mac_status() == {
        "configured": True,
        "enrolled": True,
        "stations": [{
            "configured": True, "station": 1, "enrolled": True, "held": False,
            "lease_id": None, "holder": None, "since": None, "dirty": False,
        }],
    }


class Refused(Exception):
    """A failure the lease's own undo could never raise."""


GRANT_STEPS = ["station-mount", "station-key-install", "tunnel", "write-credential", "commit"]


@pytest.mark.parametrize("failing", GRANT_STEPS)
def test_an_acquire_that_fails_after_the_station_record_ends_with_a_clean_station(
    leased, monkeypatch, failing, tunnels,
):
    box = leased
    start, rpc = SimulatedTunnel.start, box.linux._rpc
    failure = Refused(f"{failing} failed")

    def refuse(*_args, **_kwargs):
        raise failure

    with monkeypatch.context() as patch:
        if failing == "tunnel":
            patch.setattr(SimulatedTunnel, "start", lambda self: start(self) or refuse())
        elif failing == "write-credential":
            patch.setattr(box.linux, "_rpc", lambda operation, **payload: (
                refuse() if operation == failing else rpc(operation, **payload)
            ))
        elif failing != "commit":
            box.mac.guest.unreachable.add(failing)
        commit = refuse if failing == "commit" else (lambda granted: None)
        said = UNREACHABLE if failing.startswith("station-") else f"{failing} failed"
        with pytest.raises(Exception, match=re.escape(said)) as raised:
            box.mac_acquire("r-e1", "activation-1", commit=commit)
    if not failing.startswith("station-"):
        # The step's own failure, not something an undo raised in its place.
        assert raised.value is failure
    assert getattr(raised.value, "__notes__", []) == []
    station = box.mac_status()["stations"][0]
    assert station["held"] is False and station["dirty"] is False
    assert box.mac_station(1)._lease is None
    released = [operation for operation, _ in box.mac.guest.requests]
    released = released[released.index("station-mount"):]
    assert {"station-key-remove", "station-unmount", "station-verify"} <= set(released)
    # A tunnel that was started was closed again, its socket and record with it; the
    # release revokes the lease's tunnel whether or not one was started.
    started = [name for kind, name in tunnels.log if kind == "start"]
    assert started == ([] if failing.startswith("station-") else started[:1])
    assert tunnels.log[-1][0] == "close"
    assert list(box.linux.socket_root.glob("mac-lease-*.sock")) == []
    assert list(box.linux.root.glob("mac-lease-*.json")) == []
    # An unwound lease was never announced, so the event log has no acquisition
    # without its release.
    assert "mac.acquired" not in [event["kind"] for event in box.events()]
    box.mac.guest.unreachable.clear()
    assert box.mac_acquire("r-e1", "activation-1")["station"] == 1


def test_the_callers_commit_runs_under_the_station_lock_before_the_grant_is_announced(
    leased, tunnels
):
    from firm_sandbox.mac_station import station_lock

    box = leased
    seen = {}

    def commit(granted):
        seen["granted"] = dict(granted)
        seen["tunnel"] = list(tunnels.log)
        seen["events"] = [event["kind"] for event in box.events()]
        with pytest.raises(RequestRefused, match="already leased"):
            station_lock(box.firm_locks, 1)

    lease = box.mac_acquire("r-e1", "activation-1", commit=commit)
    assert seen["granted"] == lease
    assert seen["tunnel"] == [("start", "mac-lease-" + lease["lease_id"])]
    assert "mac.acquired" not in seen["events"]
    assert [event["kind"] for event in box.events()][-1] == "mac.acquired"
    assert box.mac_status()["stations"][0]["held"] is True


def test_a_grant_the_event_log_cannot_record_is_still_granted(leased, tunnels):
    """The event records a committed lease; a log that cannot take it never unwinds it."""
    box = leased
    committed = []
    unwritable_log(box)
    lease = box.mac_acquire("r-e1", "activation-1", commit=committed.append)
    assert committed == [lease]
    station = box.mac_status()["stations"][0]
    assert station["held"] is True and station["lease_id"] == lease["lease_id"]
    assert tunnels.log == [("start", "mac-lease-" + lease["lease_id"])]
    assert "station-key-remove" not in [operation for operation, _ in box.mac.guest.requests]
    assert box.mac_release(lease["lease_id"])["clean"] is True


def test_a_failed_acquire_cleans_its_station_before_anyone_else_can_take_it(
    leased, monkeypatch
):
    from firm_sandbox import mac_station
    from firm_sandbox.mac_station import DIRTY_MARKER

    box = leased
    box.mac.guest.unreachable.add("station-mount")
    real = mac_station.MacStation.acquire
    taken = []

    def acquire(self, *args, **kwargs):
        try:
            return real(self, *args, **kwargs)
        except BaseException:
            # Another holder, such as mac-status, takes the station the moment it is free.
            taken.append(mac_station.station_lock(self.firm_locks, self.station))
            raise

    monkeypatch.setattr(mac_station.MacStation, "acquire", acquire)
    with pytest.raises(RuntimeError, match=re.escape(UNREACHABLE)):
        box.mac_acquire("r-e1", "activation-1")
    root = box.mac_station(1).root
    assert not (root / DIRTY_MARKER).exists()
    assert list((root / "leases").iterdir()) == []
    taken[0].release()


@pytest.mark.parametrize("failing", ["station-key-install", "write-credential"])
def test_a_failed_release_never_hides_why_the_acquire_failed(leased, monkeypatch, failing):
    from firm_sandbox import mac_station
    from firm_sandbox.mac_station import DIRTY_MARKER

    box = leased
    original = box.linux._rpc

    def rpc(operation, **payload):
        if operation == failing:
            raise RuntimeError(f"{failing} failed")
        return original(operation, **payload)

    def broken(self, record, **options):
        raise OSError("station unreachable")

    monkeypatch.setattr(box.linux, "_rpc", rpc)
    box.mac.guest.unreachable.add(failing)
    monkeypatch.setattr(mac_station.MacStation, "_cleanup", broken)
    said = UNREACHABLE if failing.startswith("station-") else f"{failing} failed"
    with pytest.raises(RuntimeError, match=re.escape(said)) as raised:
        box.mac_acquire("r-e1", "activation-1")
    assert any("station unreachable" in note for note in raised.value.__notes__)
    # The cleanup never ran, so the record and marker stay for a verified release.
    assert (box.mac_station(1).root / DIRTY_MARKER).exists()


def test_mac_status_on_a_stopped_mac_reports_stopped_desktops_without_probing(
    leased, monkeypatch, capsys
):
    import sys

    from firm_sandbox import cli

    box = leased
    box.mac.running = False
    monkeypatch.setattr(box.mac_station(1), "probe", lambda: pytest.fail("relayed to a stopped VM"))
    monkeypatch.setattr(
        box.mac, "popen_factory", lambda *args, **kwargs: pytest.fail("stopped guest RPC")
    )
    monkeypatch.setattr(cli.Config, "load", lambda firm, path=None: box.config)
    monkeypatch.setattr(cli, "Sandbox", lambda config: box)
    monkeypatch.setattr(
        sys,
        "argv",
        ["firm-sandbox", "--config", str(config_file(box.config.root)), "mac-status"],
    )
    cli.main()
    row = json.loads(capsys.readouterr().out)["stations"][0]
    assert row["helper"] == {"status": "stopped"} and row["awake"] == {"status": "stopped"}
    assert row["station"] == 1


def test_mac_acquire_on_a_mac_without_the_station_account_refuses_before_any_lease(
    leased, monkeypatch, tunnels,
):
    box = leased
    del box.mac.guest.accounts["firmstation1"]
    with pytest.raises(RequestRefused) as refused:
        box.mac_acquire("r-e1", "activation-1")
    assert refused.value.code == NOT_ENROLLED
    assert [operation for operation, _ in box.mac.guest.requests] == ["station-account"]
    assert tunnels.log == []
    assert requests(box, "write-credential") == []
    assert box.mac_status()["stations"][0]["dirty"] is False


def test_mac_connect_requires_the_held_lease(leased):
    with pytest.raises(RequestRefused, match="not held") as refused:
        leased.mac_connect("0" * 32)
    assert refused.value.code == LEASE_NOT_HELD


# ---- two stations ------------------------------------------------------------------------


def test_a_second_acquire_lands_on_the_next_station_and_a_third_waits(leased_pair):
    box = leased_pair
    first = box.mac_acquire("r-e1", "activation-1")
    second = box.mac_acquire("r-e2", "activation-2")
    assert (first["station"], second["station"]) == (1, 2)
    assert (first["ssh_port"], second["ssh_port"]) == (2222, 2223)
    assert box._lease_tunnel(second["lease_id"], 2).options["forward"] == (
        "-R", "127.0.0.1:2223:127.0.0.1:60022",
    )
    assert [row["holder"] for row in box.mac_status()["stations"]] == ["r-e1", "r-e2"]
    with pytest.raises(RequestRefused, match="already leased"):
        box.mac_acquire("r-e3", "activation-3")
    # Each release reaches its own station, and frees it for the next caller.
    assert box.mac_release(second["lease_id"])["clean"] is True
    assert box.mac_acquire("r-e3", "activation-3")["station"] == 2


def test_an_acquire_for_one_station_tries_that_station_alone(leased_pair):
    """The owner's checks address a station by number; a busy one is not passed over."""
    box = leased_pair
    second = box.mac_acquire("r-e2", "activation-2", station=2)
    assert second["station"] == 2
    assert not any(payload.get("station") == 1 for _, payload in box.mac.guest.requests)
    with pytest.raises(RequestRefused) as busy:
        box.mac_acquire("r-e3", "activation-3", station=2)
    assert busy.value.code == STATION_BUSY
    assert box.mac_acquire("r-e1", "activation-1", station=1)["station"] == 1
    with pytest.raises(ValueError, match="not station 3"):
        box.mac_acquire("r-e4", "activation-4", station=3)


def test_a_station_needing_recovery_does_not_hide_the_other(leased_pair):
    from firm_sandbox.mac_station import DIRTY_MARKER

    box = leased_pair
    (box.mac_station(1).root / DIRTY_MARKER).write_text("unverified")
    lease = box.mac_acquire("r-e1", "activation-1")
    assert lease["station"] == 2
    assert not any(payload.get("station") == 1 for _, payload in box.mac.guest.requests)
    # A busy station may free itself, so that is what the caller hears about first.
    with pytest.raises(RequestRefused) as refused:
        box.mac_acquire("r-e2", "activation-2")
    assert refused.value.code == STATION_BUSY
    # With nothing leased and both stations dirty, the owner has to look at them.
    box.mac_release(lease["lease_id"])
    (box.mac_station(2).root / DIRTY_MARKER).write_text("unverified")
    with pytest.raises(RequestRefused) as refused:
        box.mac_acquire("r-e2", "activation-2")
    assert refused.value.code == NEEDS_RECOVERY


def low_disk(box, monkeypatch, *stations):
    """Have the Mac's shared free space remain low after these accounts' reclaims."""
    from firm_sandbox import mac_vm_guest

    mac, reclaim = box.mac.guest, mac_vm_guest.station_reclaim

    def reclaimed(info):
        report = reclaim(info)
        mac.disk["used_bytes"] = (99 if info["station"] in stations else 40) * GIB
        return report

    monkeypatch.setattr(mac_vm_guest, "station_reclaim", reclaimed)


def test_a_full_station_moves_to_the_next_and_refuses_with_evidence(leased_pair, monkeypatch):
    from firm_sandbox.mac_station import StationDiskFull

    box = leased_pair
    low_disk(box, monkeypatch, 1)
    lease = box.mac_acquire("r-e1", "activation-1")
    assert lease["station"] == 2
    # Station 1's refusal is not lost to the grant that followed it.
    assert [refusal["station"] for refusal in lease["disk_refusals"]] == [1]
    assert lease["disk_refusals"][0]["disk"] == {"free_bytes": 1 * GIB, "total_bytes": 100 * GIB}
    assert box.mac_station(1).status()["dirty"] is False
    assert box.mac_release(lease["lease_id"])["clean"] is True
    # Now both stations are full.
    low_disk(box, monkeypatch, 1, 2)
    with pytest.raises(StationDiskFull) as excinfo:
        box.mac_acquire("r-e2", "activation-2")
    assert excinfo.value.station == 2
    assert excinfo.value.disk == {"free_bytes": 1 * GIB, "total_bytes": 100 * GIB}
    assert excinfo.value.disk_reclaimed == 0
    # Both, not only the last one tried.
    assert [refusal["station"] for refusal in excinfo.value.disk_refusals] == [1, 2]
    refused = [event for event in box._events.read() if event["kind"] == "mac.refused"]
    assert [event["station"] for event in refused] == [1, 1, 2]


def test_busy_is_preferred_over_a_full_station_which_may_lease_elsewhere(
    leased_pair, monkeypatch
):
    box = leased_pair
    low_disk(box, monkeypatch, 1)
    box.mac_acquire("r-e1", "activation-1")  # lands on station 2; station 1 stays full
    with pytest.raises(RequestRefused) as excinfo:
        box.mac_acquire("r-e2", "activation-2")
    assert excinfo.value.code == STATION_BUSY
    # Busy outranks it as the answer; the full station's evidence still travels.
    assert [refusal["station"] for refusal in excinfo.value.disk_refusals] == [1]


def test_a_full_stations_refusal_survives_a_later_station_losing_its_connection(
    leased_pair, monkeypatch
):
    """Not only the three refusals: whatever ends the acquire carries what was found."""
    box = leased_pair
    from firm_sandbox import mac_vm_guest

    low_disk(box, monkeypatch, 1)
    baseline = mac_vm_guest.station_baseline

    def lost(info):
        if info["station"] == 2:
            raise ConnectionResetError("the Mac's sshd went away")
        return baseline(info)

    # Station 2's controller call ends without a reply.
    monkeypatch.setattr(mac_vm_guest, "station_baseline", lost)
    with pytest.raises(SandboxUnavailable, match="connection failed") as excinfo:
        box.mac_acquire("r-e1", "activation-1")
    assert [refusal["station"] for refusal in excinfo.value.disk_refusals] == [1]


def test_needing_recovery_is_preferred_over_a_full_station(leased_pair, monkeypatch):
    from firm_sandbox.mac_station import DIRTY_MARKER

    box = leased_pair
    low_disk(box, monkeypatch, 1)
    (box.mac_station(2).root / DIRTY_MARKER).write_text("unverified")
    with pytest.raises(RequestRefused) as excinfo:
        box.mac_acquire("r-e1", "activation-1")
    assert excinfo.value.code == NEEDS_RECOVERY
    assert [refusal["station"] for refusal in excinfo.value.disk_refusals] == [1]


def test_release_after_a_restart_routes_by_the_station_holding_the_record(
    leased_pair, monkeypatch, tunnels
):
    box = leased_pair
    box.mac_acquire("r-e1", "activation-1")
    lease = box.mac_acquire("r-e2", "activation-2")
    assert lease["station"] == 2
    # The runtime died holding the lease: its lock is gone with the process, and the
    # station's record and dirty marker are what is left.
    box.mac_station(2).abandon()
    box.mac_release(box.mac_station(1)._lease.lease_id)
    # A fresh Sandbox over the same firm remembers no lease; the records answer.
    reopened = simulated(box.config, box.linux.guest, box.mac.guest)
    leasable(reopened, monkeypatch, tunnels)
    assert reopened._lease_station(lease["lease_id"]) == 2
    assert reopened.mac_release(lease["lease_id"])["clean"] is True
    assert reopened.mac_release(lease["lease_id"])["gone"] is True


def test_replace_refuses_while_either_station_is_leased(leased_pair, monkeypatch):
    box = leased_pair
    first = box.mac_acquire("r-e1", "activation-1")
    second = box.mac_acquire("r-e2", "activation-2")
    monkeypatch.setattr(box, "down", lambda: None)
    monkeypatch.setattr(box, "up", lambda: {"replaced": True})
    with pytest.raises(RequestRefused, match="already leased"):
        box.replace()
    # Replacement takes every station's lock, so one held lease is enough to refuse.
    assert box.mac_release(first["lease_id"])["clean"] is True
    with pytest.raises(RequestRefused, match="already leased"):
        box.replace()
    assert "remove" not in box.linux.calls
    assert "remove" not in box.mac.calls
    assert box.mac_release(second["lease_id"])["clean"] is True
    assert box.replace() == {"replaced": True}
    assert "remove" in box.mac.calls
    assert box.linux.calls[-1] == "remove"


def test_up_reports_unready_account_and_restates_awake_for_every_account(two_stations):
    box = two_stations
    # Station 1's account no longer takes the password the Mac recorded for it.
    box.mac.guest.passwords["firmstation1"] = "changed by hand"
    result = box.up()
    assert [row["ready"] for row in result["mac"]["stations"]] == [False, True]
    assert box.linux.running and box.mac.running
    assert ("keep-awake", {}) in box.mac.guest.requests
    assert {payload["station"] for operation, payload in box.mac.guest.requests
            if operation == "station-keep-awake"} == {1, 2}
    assert result["mac"]["stations"][0]["failure"] == "login_failed"


def test_every_start_gives_the_mac_the_hosts_time_before_its_stations_log_in(two_stations):
    box = two_stations
    before = time.time()
    box.up()
    operations = [operation for operation, _ in box.mac.guest.requests]
    assert operations.index("step-clock") < operations.index("station-session-ensure")
    (sent,) = [payload["host_time"] for operation, payload in box.mac.guest.requests
               if operation == "step-clock"]
    assert before <= sent <= time.time()
    # The stand-in's clock is this process's own, so nothing was stepped.
    assert box.mac.guest.clock_steps == []
    box.up()
    assert operations.count("step-clock") == 1
    assert [operation for operation, _ in box.mac.guest.requests].count("step-clock") == 2


def test_acquire_passes_an_unready_session_without_creating_a_lease(leased_pair, monkeypatch):
    box = leased_pair
    # Station 1's desktop is gone, and its account no longer takes its recorded password.
    box.mac.guest.desktops.pop(1)
    box.mac.guest.passwords["firmstation1"] = "changed by hand"
    lease = box.mac_acquire("r-e1", "activation-1")
    assert lease["station"] == 2 and lease["user"] == "firmstation2"
    assert lease["drive"] == "/Users/firmstation2/drive"
    assert lease["scratch"] == "/Users/firmstation2/scratch"
    assert lease["project_dir"] == "/Users/firmstation2/drive/org/founder/r-e1/work"
    assert not box.mac_station(1)._records()
    assert box.mac_station(1).status()["dirty"] is False


@pytest.mark.parametrize("operation", ["down", "mac_restart"])
def test_machine_operations_refuse_before_touching_either_vm_under_any_lease(
    leased_pair, operation
):
    box = leased_pair
    first = box.mac_acquire("r-e1", "activation-1")
    second = box.mac_acquire("r-e2", "activation-2")
    box.mac_release(first["lease_id"])
    before = (list(box.linux.calls), list(box.mac.calls), list(box.mac.guest.requests))
    with pytest.raises(RequestRefused, match="already leased") as refused:
        getattr(box, operation)()
    assert refused.value.code == STATION_BUSY
    assert (box.linux.calls, box.mac.calls, box.mac.guest.requests) == before
    assert box.mac_status()["stations"][1]["lease_id"] == second["lease_id"]


def test_a_busy_station_is_one_refusal_to_a_lease_and_to_the_machine(leased):
    """Whoever meets a held station, a role's acquire or the owner's restart, hears one thing."""
    box = leased
    box.mac_acquire("r-e1", "activation-1")
    refusals = []
    for operation in (
        lambda: box.mac_acquire("r-e2", "activation-2"),
        box.mac_restart,
        box.down,
        box.replace,
    ):
        with pytest.raises(RequestRefused) as refused:
            operation()
        refusals.append((type(refused.value), refused.value.code))
    assert refusals == [(RequestRefused, STATION_BUSY)] * 4


def test_up_on_a_running_firm_restates_only_the_stations_it_can_lock(leased_pair):
    box = leased_pair
    lease = box.mac_acquire("r-e1", "activation-1")
    box.mac.guest.requests.clear()
    result = box.up()["mac"]
    assert [row["station"] for row in result["stations"]] == [2]
    assert result["stations_skipped"] == [{"station": 1, "skipped": "leased"}]
    # Nothing was asked of the leased station; the machine's own awake policy still is.
    assert {payload["station"] for operation, payload in box.mac.guest.requests
            if "station" in payload} == {2}
    assert ("keep-awake", {}) in box.mac.guest.requests
    assert box.mac_status()["stations"][0]["lease_id"] == lease["lease_id"]


def test_up_keeps_the_whole_machine_lock_when_a_boot_or_an_install_would_write(
    leased_pair, monkeypatch
):
    box = leased_pair
    box.mac_acquire("r-e1", "activation-1")
    before = (list(box.linux.calls), list(box.mac.calls), list(box.mac.guest.requests))
    # A controller install writes the whole Mac, whether or not it is already booted.
    installed = dict(box.mac.guest.installed)
    box.mac.guest.installed.clear()
    with pytest.raises(RequestRefused, match="already leased"):
        box.up()
    box.mac.guest.installed.update(installed)
    with monkeypatch.context() as patch:
        patch.setattr(box.mac, "boot_script_installed", lambda: False)
        with pytest.raises(RequestRefused, match="already leased"):
            box.up()
    box.linux.running = False
    with pytest.raises(RequestRefused, match="already leased"):
        box.up()
    assert (box.linux.calls, box.mac.calls, box.mac.guest.requests) == before


def test_up_after_a_force_stop_under_a_lease_drops_the_stale_station_lock(leased_pair):
    from firm_sandbox.mac_station import station_lock

    box = leased_pair
    first = box.mac_acquire("r-e1", "activation-1")
    second = box.mac_acquire("r-e2", "activation-2")
    box.force_down()
    assert box.mac.running is False and box.mac_station(1).status()["held"] is True
    # A lease another process holds is still refused: only this process's own goes.
    box.mac_station(2).abandon()
    other = station_lock(box.firm_locks, 2)
    try:
        with pytest.raises(RequestRefused, match="already leased"):
            box.up()
    finally:
        other.release()
    box.up()
    assert box.mac.running is True
    rows = box.mac_status()["stations"]
    assert [(row["held"], row["dirty"]) for row in rows] == [(False, True), (False, True)]
    # The first tick releases each lease from its record, as a new host would.
    for lease in (first, second):
        assert box.mac_release(lease["lease_id"])["clean"] is True
    assert not any(row["dirty"] for row in box.mac_status()["stations"])
    started(box, "r-e3")  # The power-off ended every run; a new activation leases.
    assert box.mac_acquire("r-e3", "activation-3")["station"] == 1


def test_one_file_forward_and_one_machine_for_all_accounts(two_stations):
    box = two_stations
    assert [forward.name for forward in box.file_server.forwards(4450)] == [
        "files-owner", "files-mac",
    ]
    assert box._vms() == {"linux": box.linux, "mac": box.mac}
    assert box.mac_station(1).vm is box.mac_station(2).vm is box.mac
    for number in box.mac.stations:
        assert box.mac_station(number).root == box.config.durable / "mac" / "stations" / str(number)


def test_unprepared_mac_refuses_acquire_without_a_station_or_lease(tmp_path, guest, mac):
    firm = tmp_path / "unprepared"
    box = simulated(Config(firm, mac_image=image(firm, stations=0)), guest, mac)
    with pytest.raises(RequestRefused, match="mac-prepare") as refused:
        box.mac_acquire("r-e1", "activation-1")
    assert refused.value.code == NOT_ENROLLED
    assert mac.requests == []
    assert box._mac_stations == {}


def test_disposal_calls_guest_control_without_retiring_files(booted):
    box, guest = booted, booted.linux.guest
    box.file_server.provision("analyst", Organization("founder/analyst"))
    guest.requests.clear()
    assert box.dispose("analyst")["disposed"] == "analyst"
    assert requests(box, "dispose") == [{"role_id": "analyst"}]
    # The role's file server login and drive are untouched.
    assert file_requests(box) == [] and box.file_server.retired_roles() == set()
    assert box.file_server.credentials("analyst")
    run = started(box, "active")
    with pytest.raises(RequestRefused, match="Stop and resolve"):
        box.dispose("active")
    # The run exits, and the guest's settlement of it fails: it is unresolved.
    guest.slice_stop_fails = True
    finish(box, run)
    assert box.status(run)["unresolved"] is True
    with pytest.raises(RequestRefused, match="Stop and resolve"):
        box.dispose("active")
    assert requests(box, "dispose") == [{"role_id": "analyst"}]


@pytest.mark.parametrize("role", [None, "analyst"])
def test_storage_rpc_and_sandbox_shape_without_run_checks(booted, role, monkeypatch):
    box = booted
    # Even a live run does not block read-only attribution or require inventory.
    started(box, "analyst")
    box.linux.guest.requests.clear()
    bounds = channel_bounds(monkeypatch)
    assert list(box.storage(role)["roles"]) == ["analyst"]
    assert requests(box) == [("storage", {"role_id": role} if role is not None else {})]
    assert bounds == [("storage", 90)]


def test_tooling_hosts_opt_out_reaches_both_vms_and_the_reported_baseline(
    tmp_path, guest, mac
):
    path = config_file(tmp_path)
    path.write_text('[firm]\nid = "demo"\n')
    assert Config.load(FirmDirectory(tmp_path)).tooling_hosts is True
    path.write_text('[firm]\nid = "demo"\n[mac]\nimage = "/private/base"\n'
                    "[network]\ntooling_hosts = false\n")
    config = Config.load(FirmDirectory(tmp_path))
    assert config.tooling_hosts is False
    box = simulated(config, guest, mac)
    assert box.linux.settings.tooling_hosts is False and box.mac.settings.tooling_hosts is False
    baseline = {row["host"] for row in box.allowed_hosts() if row["source"] == "baseline"}
    assert baseline == set(sandbox.PROVIDER_BASELINE_HOSTS) != set(sandbox.BASELINE_HOSTS)
    for value in ('"no"', "0"):
        path.write_text(f'[firm]\nid = "demo"\n[network]\ntooling_hosts = {value}\n')
        with pytest.raises(ValueError, match="tooling_hosts must be true or false"):
            Config.load(FirmDirectory(tmp_path))


def test_the_linux_network_is_built_with_the_firms_tooling_choice(tmp_path):
    from firm_sandbox import linux_vm
    from firm_sandbox.host_network import policy_id
    from firm_sandbox.models import VMSettings

    def network(tooling):
        root = tmp_path / str(tooling) / "durable" / "linux"
        root.parent.mkdir(parents=True)
        vm = linux_vm.LinuxVM(
            VMSettings(root, firm_locks=tmp_path / "locks", firm_id="demo", cpus=2,
                       memory_gib=4, tooling_hosts=tooling),
            limactl="/usr/local/bin/limactl",
        )
        return vm.network

    on, off = network(True), network(False)
    assert (on.tooling_hosts, off.tooling_hosts) == (True, False)
    assert off.policy == policy_id(off.gateway, off.proxy_port, "observe", tooling_hosts=False)
    assert off.policy != policy_id(off.gateway, off.proxy_port, "observe")


def test_the_mac_boots_with_the_linux_vms_grants_and_cutoff(box):
    from firm_sandbox.host_network import read_egress, write_egress

    box.linux.root.mkdir(mode=0o700, parents=True)
    (box.linux.root / "hosts.json").write_text(json.dumps({"hosts": ["pkg.example"]}))
    write_egress(box.linux.root / "egress.json", False)
    seen = []
    mac_up = box.mac.up
    box.mac.up = lambda **options: seen.append((
        json.loads((box.mac.root / "hosts.json").read_text()),
        read_egress(box.mac.root / "egress.json"),
    )) or mac_up(**options)
    box.up()
    assert seen == [({"hosts": ["pkg.example"]}, False)]
    for name in ("hosts.json", "egress.json"):
        assert (box.mac.root / name).stat().st_mode & 0o777 == 0o600


def test_mac_replacement_needs_the_configured_image(tmp_path, guest, mac):
    (tmp_path / "durable").mkdir(mode=0o700)
    (tmp_path / "durable" / "mac").mkdir(mode=0o700)
    (tmp_path / "durable" / "mac" / "vm.json").write_text('{"stations": 1, "enrolled": true}')
    box = simulated(Config(tmp_path), guest, mac)  # The retained Mac outlived its [mac] table.
    assert box.mac is not None and box.config.mac_image is None
    for operation in (box.replace, box.mac_replace):
        with pytest.raises(RequestRefused, match=r"\[mac\] image"):
            operation()
    assert mac.requests == [] and box.mac.calls == [] and "remove" not in box.linux.calls


@pytest.mark.parametrize("field", ["stations", "enrolled"])
def test_a_retained_mac_record_without_its_inventory_is_refused_by_name(box, mac, field):
    """Every clone writes the station count and enrollment; a record without them was
    not written by this release, and is refused as such, not read as a bug."""
    box.up()
    box.down()
    record = json.loads(box.mac.record.read_text())
    del record[field]
    box.mac.record.write_text(json.dumps(record))
    with pytest.raises(RequestRefused, match=f"no valid '{field}'"):
        box.mac_status()
    if field == "stations":
        for operation in (box.replace, box.mac_replace):
            with pytest.raises(RequestRefused, match="not written by this release"):
                operation()


def test_an_export_without_boot_holds_the_lifecycle_lock(box, monkeypatch):
    from firm_sandbox import locking

    held = []
    box.linux.running = True
    box.linux.export = lambda destination, **_: held.append(locking._held.get()) or []
    box.export(box.config.root / "export")
    assert held and held[0]  # Shared: a stop cannot land between the check and the copy.
    assert all(not exclusive for _, exclusive in held[0])


def test_closing_the_runtime_tunnel_forgets_its_record(box):
    box.linux.root.mkdir(parents=True, exist_ok=True)
    record = box.linux.root / "runtime-mcp.json"
    record.write_text(json.dumps({"generation": "a" * 32, "forward": ["-R", "x:1:y:1"]}))
    closed = []
    box._runtime_tunnel = type("Tunnel", (), {"close": lambda self: closed.append(True)})()
    box.down()
    assert closed == [True] and not record.exists()
    box.down()  # Nothing is rebuilt from a stale record.
    assert closed == [True]


def test_a_restored_hosts_file_is_owner_only_and_leaves_no_staging(box):
    box.mac.running = True
    box.set_allowed_hosts(["old.example"])
    box.mac.network.fail = "Allowed hosts change was not confirmed"
    with pytest.raises(RuntimeError, match="restored"):
        box.set_allowed_hosts(["new.example"])
    for vm in (box.linux, box.mac):
        path = vm.root / "hosts.json"
        assert json.loads(path.read_text()) == {"hosts": ["old.example"]}
        assert path.stat().st_mode & 0o777 == 0o600
        assert sorted(p.name for p in vm.root.iterdir() if "hosts" in p.name) == ["hosts.json"]


def test_sandbox_refuses_durable_symlink_before_identity_creation(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    (tmp_path / "durable").symlink_to(external)
    with pytest.raises(RequestRefused, match="owner-only"):
        Sandbox(
            Config(tmp_path),
            linux_vm_factory=lambda *_a, **_kw: pytest.fail("VM constructed"),
        )
    assert not list(external.iterdir())


def test_follow_drains_output_written_between_empty_read_and_exit(booted):
    # The guest writes the final result line and publishes exit while the host is
    # between an empty log read and its status request.
    box, guest = booted, booted.linux.guest
    log = (b'{"type":"system","subtype":"init"}\n'
           + b'{"duration_api_ms":1,"result":"' + b"x" * 2048 + b'","type":"result"}\n')
    run = started(box, "s-1")
    controller = box.linux.popen_factory

    def exiting_before_status(argv, *, stdin, **options):
        request = json.loads(stdin.read())
        stdin.seek(0)
        if request["operation"] == "status" and not guest.role_process(run.run_id).exited:
            finish(box, run, log)
        return controller(argv, stdin=stdin, **options)

    box.linux.popen_factory = exiting_before_status
    assert b"".join(box.follow(run)) == log
