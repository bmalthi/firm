import array
import base64
import errno
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from firm_sandbox import host_network
from firm_sandbox.egress_proxy import (
    DESCRIPTORS_PER_CONNECTION,
    PROXY_DESCRIPTORS,
    EgressProxy,
    RequestLog,
    token,
)
from firm_sandbox.errors import RequestRefused, SandboxError, SandboxUnavailable
from firm_sandbox.host_network import (
    FILTER_DESCRIPTORS,
    Boundary,
    Control,
    HandshakeRefused,
    HostNetwork,
    NoReply,
    _attach_nic,
    _handle_control,
    _Link,
    _persist,
    ask,
    create_proxy_key,
    forward,
    listener,
    locations,
    policy_id,
    proxy_port,
    read_egress,
    read_hosts,
    receive_fd,
    serve,
    write_egress,
    write_hosts,
)
from firm_sandbox.host_paths import UnsafePrivateFile
from firm_sandbox.models import VMSettings
from firm_sandbox.network_observation import Traffic
from firm_sandbox.resources import LSOF


class FakeCommands:
    def __init__(self, env=None):
        self.env = dict(env or {})


@pytest.mark.parametrize("direction", ["outbound", "inbound"])
@pytest.mark.parametrize("reason", ["would_block", "enobufs", "truncated", "denied", "sent"])
def test_forward_counts_transport_drops_separately_from_policy(direction, reason, monkeypatch):
    stop = threading.Event()
    traffic = Traffic()
    observed = []
    monkeypatch.setattr(traffic, "observe", lambda frame, allowed: observed.append(allowed))

    class Endpoint:
        def __init__(self):
            self.sent = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def recvmsg(self, size):
            return b"frame", [], socket.MSG_TRUNC if reason == "truncated" else 0, None

        def send(self, frame):
            if reason == "would_block":
                raise BlockingIOError(errno.EAGAIN, "full")
            if reason == "enobufs":
                raise OSError(errno.ENOBUFS, "full")
            self.sent.append(frame)

    class Policy:
        def outbound(self, frame):
            assert reason != "truncated"  # Incomplete frames must never reach policy or send.
            return reason != "denied"

        inbound = outbound

    guest, upstream, retained = Endpoint(), Endpoint(), Endpoint()
    source, target = (guest, upstream) if direction == "outbound" else (upstream, guest)

    def ready(*args):
        stop.set()  # One readable frame, then leave the forwarder's loop.
        return [source], [], []

    monkeypatch.setattr("firm_sandbox.host_network.select.select", ready)
    forward(guest, upstream, retained, Policy(), stop, traffic)
    counts = traffic.snapshot()["dropped_frames"]
    assert sum(sum(row.values()) for row in counts.values()) == (
        1 if reason in {"would_block", "enobufs", "truncated"} else 0
    )
    if reason in counts[direction]:
        assert counts[direction][reason] == 1
    assert target.sent == ([b"frame"] if reason == "sent" else [])
    assert observed == (
        [reason != "denied"] if direction == "outbound" and reason != "truncated" else []
    )
    counts[direction]["truncated"] = 100
    assert traffic.snapshot()["dropped_frames"][direction]["truncated"] != 100


@pytest.mark.parametrize("direction", ["upstream", "guest"])
def test_a_send_that_fails_ends_the_link_as_the_networks_outage(direction, monkeypatch):
    class Endpoint:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def recvmsg(self, size):
            return b"frame", [], 0, None

        def send(self, frame):
            raise OSError(errno.EPIPE, "Broken pipe")

    class Policy:
        def outbound(self, frame):
            return True

        inbound = outbound

    guest, upstream = Endpoint(), Endpoint()
    source = guest if direction == "upstream" else upstream
    monkeypatch.setattr(
        "firm_sandbox.host_network.select.select", lambda *args: ([source], [], [])
    )
    with pytest.raises(SandboxUnavailable, match=f"send to {direction} failed") as failed:
        forward(guest, upstream, Endpoint(), Policy(), threading.Event(), None)
    assert failed.value.__cause__.errno == errno.EPIPE


def test_forward_outlives_a_wakeup_with_nothing_to_read_and_counts_no_drop(monkeypatch):
    stop = threading.Event()
    traffic = Traffic()
    turns = []

    class Empty:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def recvmsg(self, size):
            raise BlockingIOError(errno.EAGAIN, "nothing to read")

    guest = Empty()

    def ready(*args):
        turns.append(1)
        if len(turns) == 2:
            stop.set()
        return [guest], [], []

    monkeypatch.setattr("firm_sandbox.host_network.select.select", ready)
    forward(guest, Empty(), Empty(), None, stop, traffic)
    assert len(turns) == 2  # The first empty read did not end the link.
    counts = traffic.snapshot()["dropped_frames"]
    assert sum(sum(row.values()) for row in counts.values()) == 0


def open_descriptors():
    return set(os.listdir("/dev/fd"))


def send_descriptor(connection, descriptor):
    rights = array.array("i", [descriptor])
    connection.sendmsg([b"\0"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)])


@pytest.mark.parametrize("kind", ["pipe", "stream"])
def test_a_descriptor_that_is_not_a_datagram_socket_is_refused_and_closed(kind):
    before = open_descriptors()
    lima, filter_side = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    if kind == "pipe":
        first, second = os.pipe()
    else:
        first, second = (end.detach() for end in socket.socketpair())
    send_descriptor(lima, first)
    with pytest.raises(HandshakeRefused, match="Unix datagram socket"):
        receive_fd(filter_side)
    for descriptor in (first, second):
        os.close(descriptor)
    lima.close()
    filter_side.close()
    assert open_descriptors() == before


def test_a_nic_whose_upstream_fails_closes_every_descriptor_it_held(tmp_path):
    link = _Link(True)
    before = open_descriptors()
    lima, filter_side = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    vm, nic = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    send_descriptor(lima, nic.fileno())
    with pytest.raises(OSError):
        _attach_nic(
            filter_side, link=link, upstream=tmp_path / "missing.sock", port=8765,
            subnet="192.168.5.0/24", stop=threading.Event(), traffic=None,
        )
    for endpoint in (lima, filter_side, vm, nic):
        endpoint.close()
    assert open_descriptors() == before
    assert link.worker is None and link.policy is None
    link.worker = threading.Thread(target=lambda: None)
    with pytest.raises(HandshakeRefused, match="second VM NIC"):
        _attach_nic(
            None, link=link, upstream=tmp_path / "missing.sock", port=8765,
            subnet="192.168.5.0/24", stop=threading.Event(), traffic=None,
        )


class Caller:
    """One control-socket client: sends ``command``, perhaps hangs up before the reply."""

    def __init__(self, command, hang_up=False):
        self.command, self.hang_up, self.reply = command, hang_up, None

    def settimeout(self, timeout):
        pass

    def recv(self, size):
        return self.command

    def sendall(self, data):
        if self.hang_up:
            raise BrokenPipeError(errno.EPIPE, "caller went away")
        self.reply = json.loads(data)


class Proxy:
    def __init__(self):
        self.closed = 0

    def close_relays(self):
        self.closed += 1


def control(caller, tmp_path, *, link=None, egress_path=None, stop=None):
    _handle_control(
        caller, link=link or _Link(True), proxy=Proxy(), traffic=None,
        paths={"egress": egress_path or tmp_path / "egress.json"},
        status={"policy": "p"}, persist=lambda: None, stop=stop or threading.Event(),
    )
    return caller.reply


def test_stop_stops_the_filter_even_when_its_caller_hung_up(tmp_path):
    stop = threading.Event()
    assert control(Caller(b"stop", hang_up=True), tmp_path, stop=stop) is None
    assert stop.is_set()
    # Any other caller that hangs up costs only its own answer.
    stop = threading.Event()
    control(Caller(b"status", hang_up=True), tmp_path, stop=stop)
    assert not stop.is_set()


def test_egress_on_that_cannot_be_saved_is_refused_but_egress_off_always_applies(tmp_path):
    (tmp_path / "file").write_text("")
    unsaved = tmp_path / "file" / "egress.json"
    link = _Link(False)
    reply = control(Caller(b"egress-on"), tmp_path, link=link, egress_path=unsaved)
    assert reply["egress"] is False and reply["saved"] is False and link.egress is False
    link = _Link(True)
    proxy = Proxy()
    caller = Caller(b"egress-off")
    _handle_control(
        caller, link=link, proxy=proxy, traffic=None, paths={"egress": unsaved},
        status={"policy": "p"}, persist=lambda: None, stop=threading.Event(),
    )
    assert caller.reply["egress"] is False and caller.reply["saved"] is False
    assert link.egress is False and proxy.closed == 1
    reply = control(Caller(b"egress-off"), tmp_path, link=link)
    assert reply == {
        "policy": "p", "attached": False, "failed": False, "egress": False, "saved": True,
    }
    assert read_egress(tmp_path / "egress.json") is False


def test_a_cutoff_whose_directory_is_refused_still_applies_and_says_it_was_not_saved(tmp_path):
    """The owner's cutoff holds in the running filter; the filter goes on serving."""
    vm = tmp_path / "linux"
    vm.mkdir(mode=0o700)
    vm.chmod(0o755)  # Open to others: the private-directory policy refuses it.
    link, proxy, caller = _Link(True), Proxy(), Caller(b"egress-off")
    policy = SimpleNamespace(egress=True)
    link.policy = policy
    _handle_control(
        caller, link=link, proxy=proxy, traffic=None, paths={"egress": vm / "egress.json"},
        status={"policy": "p"}, persist=lambda: None, stop=threading.Event(),
    )
    assert link.egress is False and policy.egress is False and proxy.closed == 1
    assert caller.reply["egress"] is False and caller.reply["saved"] is False
    assert not (vm / "egress.json").exists()


def test_set_egress_reports_a_cutoff_the_next_boot_will_not_have(tmp_path, monkeypatch):
    network = HostNetwork(settings(tmp_path), FakeCommands(), socket_root=tmp_path / "runtime")
    answer(monkeypatch, {"egress": False, "saved": False})
    with pytest.raises(RuntimeError, match="off in the running filter but could not be saved"):
        network.set_egress(False)


def test_persisted_observations_are_owner_only_and_leave_nothing_behind(tmp_path):
    path = tmp_path / "traffic.json"
    _persist(path, {"allowed_bytes": 1})
    _persist(path, {"allowed_bytes": 2})
    assert json.loads(path.read_text()) == {"allowed_bytes": 2}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [entry.name for entry in tmp_path.iterdir()] == ["traffic.json"]
    _persist(tmp_path / "missing" / "traffic.json", {})  # Best effort: never raises.


def test_the_network_and_vm_settings_refuse_to_run_as_root(tmp_path, monkeypatch):
    monkeypatch.setattr("os.getuid", lambda: 0)
    with pytest.raises(ValueError, match="ordinary host user"):
        serve(tmp_path / "network.json")
    with pytest.raises(ValueError, match="ordinary host user"):
        VMSettings(tmp_path, tmp_path / "locks", "firm", 1, 1)


def test_locations_are_bounded_and_instance_local(tmp_path):
    paths = locations(tmp_path, socket_root=tmp_path / "runtime")
    assert paths["config"] == paths["scratch"] / "network.json"
    assert paths["scratch"] == tmp_path / "scratch"
    # Removing reconstructible scratch state must not re-enable egress, drop the owner's
    # grants or change every role's proxy credential.
    assert paths["egress"] == tmp_path / "egress.json"
    assert paths["hosts"] == tmp_path / "hosts.json"
    assert paths["key"] == tmp_path / "proxy.key"
    for name in ("egress", "hosts", "key"):
        assert not paths[name].is_relative_to(paths["scratch"])
    for name in ("requests", "summary", "traffic"):
        assert paths[name].parent == paths["scratch"]
    assert paths["pid"].parent == tmp_path / "runtime" / "lima" / "_networks" / "user-v2"
    assert all(path.is_relative_to(tmp_path) for path in paths.values())


def test_policy_id_covers_the_proxy_exception_and_the_mode():
    reference = policy_id("192.168.5.2", 23456, "enforce")
    assert reference == policy_id("192.168.5.2", 23456, "enforce")
    assert reference != policy_id("192.168.6.2", 23456, "enforce")
    assert reference != policy_id("192.168.5.2", 23457, "enforce")
    assert reference != policy_id("192.168.5.2", 23456, "observe")


def test_a_grant_or_a_configured_host_never_unsettles_the_boundary(tmp_path):
    plain = HostNetwork(settings(tmp_path), FakeCommands(), socket_root=tmp_path / "runtime")
    configured = HostNetwork(
        settings(tmp_path, allow_hosts=("example.com",)), FakeCommands(),
        socket_root=tmp_path / "runtime",
    )
    write_hosts(tmp_path / "hosts.json", ["granted.example"])
    assert plain.policy == configured.policy
    observing = HostNetwork(
        settings(tmp_path, egress_mode="observe"), FakeCommands(),
        socket_root=tmp_path / "runtime",
    )
    assert observing.policy != plain.policy


def test_each_vm_directory_has_its_own_stable_proxy_port(tmp_path):
    linux, mac = proxy_port(tmp_path / "linux"), proxy_port(tmp_path / "mac")
    assert linux == proxy_port(tmp_path / "linux") and linux != mac
    assert all(20000 <= port < 40000 for port in (linux, mac))


def test_egress_state_is_bounded_and_validated(tmp_path):
    path = tmp_path / "egress.json"
    assert read_egress(path) is True
    write_egress(path, False)
    assert read_egress(path) is False
    assert json.loads(path.read_text()) == {"egress": False}
    path.write_text(json.dumps({"egress": "yes"}))
    with pytest.raises(SandboxUnavailable, match="Invalid persisted"):
        read_egress(path)
    with pytest.raises(ValueError, match="boolean"):
        write_egress(path, 1)


def test_granted_hosts_are_validated_sorted_and_private(tmp_path):
    path = tmp_path / "hosts.json"
    assert read_hosts(path) == ()
    assert write_hosts(path, ["b.example", "*.a.example", "b.example"]) == (
        "*.a.example", "b.example",
    )
    assert read_hosts(path) == ("*.a.example", "b.example")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for bad in (["1.2.3.4"], ["Example.com"], ["*.com"], ["com"], "example.com"):
        with pytest.raises(ValueError):
            write_hosts(path, bad)
    # The sandbox's own file, read back corrupt, is a named failure saying what to do,
    # never a builtin that leaves the operation reading it.
    for corrupt in (json.dumps({"hosts": ["localhost"]}), "{", "[]", '{"hosts": "a.example"}',
                    b"\xff"):
        if isinstance(corrupt, bytes):
            path.write_bytes(corrupt)
        else:
            path.write_text(corrupt)
        with pytest.raises(SandboxUnavailable, match="grant or revoke a host") as error:
            read_hosts(path)
        assert str(path) in str(error.value)


def test_proxy_key_is_created_once_owner_only_and_never_changes(tmp_path):
    path = tmp_path / "vm" / "proxy.key"
    key = create_proxy_key(path)
    assert len(key) == 32 and create_proxy_key(path) == key
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [entry.name for entry in path.parent.iterdir()] == ["proxy.key"]
    path.write_bytes(b"short")
    with pytest.raises(SandboxUnavailable, match="Invalid proxy key"):
        create_proxy_key(path)


def test_a_concurrent_creators_proxy_key_wins(tmp_path, monkeypatch):
    path = tmp_path / "vm" / "proxy.key"
    theirs = b"k" * 32
    create = host_network.create_if_absent

    def racing(target, data):
        target.write_bytes(theirs)  # Another start publishes its key first.
        return create(target, data)

    monkeypatch.setattr(host_network, "create_if_absent", racing)
    assert create_proxy_key(path) == theirs
    assert [entry.name for entry in path.parent.iterdir()] == ["proxy.key"]


def settings(tmp_path, egress_mode="enforce", allow_hosts=()):
    return VMSettings(
        tmp_path, firm_locks=tmp_path / "locks", firm_id="firm", cpus=8, memory_gib=24,
        egress_mode=egress_mode, allow_hosts=allow_hosts,
    )


def test_proxy_url_names_the_role_and_its_token_but_never_the_key(tmp_path):
    network = HostNetwork(
        settings(tmp_path), FakeCommands(), socket_root=tmp_path / "runtime",
        subnet="192.168.94.0/24",
    )
    network.create_key()
    url = network.proxy_url("analyst")
    key = (tmp_path / "proxy.key").read_bytes()
    assert url == (
        f"http://analyst:{token(key, 'analyst')}@192.168.94.2:{network.proxy_port}"
    )
    assert key.hex() not in url and base64.b64encode(key).decode() not in url
    for invalid in ("Analyst", "_internal", "role:x", "", "unknown@x"):
        with pytest.raises(ValueError):
            network.proxy_url(invalid)
    mac = HostNetwork(
        settings(tmp_path / "mac"), FakeCommands(), socket_root=tmp_path / "runtime",
        proxy_role="mac",
    )
    # Asking the Mac's proxy for credentials is a bug, never one of the sandbox's failures.
    with pytest.raises(RuntimeError, match="no credentials") as asked:
        mac.proxy_url("analyst")
    assert not isinstance(asked.value, SandboxError)
    mac.create_key()
    assert not (tmp_path / "mac" / "proxy.key").exists()


def test_a_run_never_mints_a_key_the_running_proxy_would_reject(tmp_path, monkeypatch):
    network = HostNetwork(settings(tmp_path), FakeCommands(), socket_root=tmp_path / "runtime")
    with pytest.raises(RuntimeError, match="proxy key missing; stop and start the VM"):
        network.proxy_url("analyst")
    assert not network.paths["key"].exists()
    # Only a filter's start makes it, before launching the process that reads it.
    launched = []

    def popen(*args, **kwargs):
        launched.append(network.paths["key"].exists())
        raise OSError("stop here")

    answer(monkeypatch, ConnectionRefusedError("no filter"))
    monkeypatch.setattr("firm_sandbox.host_network.subprocess.Popen", popen)
    network.paths["scratch"].mkdir()
    with pytest.raises(OSError, match="stop here"):
        network.start()
    assert launched == [True]
    assert network.proxy_url("analyst").startswith("http://analyst:")
    # A key lost while the proxy runs is not replaced behind its back.
    network.paths["key"].unlink()
    with pytest.raises(RuntimeError, match="proxy key missing"):
        network.proxy_url("analyst")
    assert not network.paths["key"].exists()


def test_network_configuration_carries_mode_exception_and_configured_hosts(tmp_path):
    network = HostNetwork(
        settings(tmp_path, "observe", ("example.com",)), FakeCommands(),
        socket_root=tmp_path / "runtime", subnet="192.168.94.0/24", proxy_role="mac",
    )
    network.write_configuration()
    assert json.loads(network.paths["config"].read_text()) == {
        "scratch": str(tmp_path / "scratch"),
        "socket_root": str(tmp_path / "runtime"),
        "subnet": "192.168.94.0/24",
        "proxy_port": network.proxy_port,
        "proxy_role": "mac",
        "mode": "observe",
        "tooling_hosts": True,
        "allow_hosts": ["example.com"],
    }
    assert network.policy == policy_id("192.168.94.2", network.proxy_port, "observe")


def test_dropping_the_tooling_tranche_is_a_different_policy(tmp_path):
    reference = policy_id("192.168.5.2", 23456, "enforce")
    assert policy_id("192.168.5.2", 23456, "enforce", tooling_hosts=True) == reference
    assert policy_id("192.168.5.2", 23456, "enforce", tooling_hosts=False) != reference
    providers = HostNetwork(
        settings(tmp_path), FakeCommands(), socket_root=tmp_path / "runtime",
        tooling_hosts=False,
    )
    assert providers.policy == policy_id(
        providers.gateway, providers.proxy_port, "enforce", tooling_hosts=False,
    )
    with pytest.raises(ValueError, match="boolean"):
        HostNetwork(settings(tmp_path), FakeCommands(), socket_root=tmp_path / "runtime",
                    tooling_hosts="no")


def test_network_rejects_non_private_or_non_slash24_subnet(tmp_path):
    with pytest.raises(ValueError, match="private IPv4 /24"):
        HostNetwork(
            settings(tmp_path), FakeCommands(), socket_root=tmp_path / "runtime",
            subnet="8.8.8.0/24",
        )


def answer(monkeypatch, reply):
    def ask(path, command, timeout=1.0):
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("firm_sandbox.host_network.ask", ask)


def test_network_ready_requires_matching_policy_and_attachment(tmp_path, monkeypatch):
    vm = settings(tmp_path)
    network = HostNetwork(vm, FakeCommands(), socket_root=tmp_path / "runtime")
    answer(monkeypatch, {"policy": network.policy, "attached": True})
    assert network.ready()
    assert network.ready(attached=False)
    assert network.boundary() is Boundary.ENFORCED
    answer(monkeypatch, {"policy": "wrong", "attached": True})
    assert not network.ready()
    assert network.boundary() is Boundary.UNENFORCED


def test_boundary_separates_an_unanswerable_probe_from_a_negative_answer(tmp_path, monkeypatch):
    vm = settings(tmp_path)
    network = HostNetwork(vm, FakeCommands(), socket_root=tmp_path / "runtime")
    answer(monkeypatch, ConnectionRefusedError("busy accept queue"))
    # A refused connection is a transport fact, not a detached filter...
    assert network.boundary() is Boundary.UNREACHABLE
    # ...but every caller that only asks ready() still reads it conservatively.
    assert not network.ready()
    answer(monkeypatch, {"policy": network.policy, "attached": False})
    assert network.boundary() is Boundary.UNENFORCED
    assert network.boundary(attached=False) is Boundary.ENFORCED


def test_hosts_reload_is_confirmed_only_by_the_list_the_proxy_now_holds(tmp_path, monkeypatch):
    network = HostNetwork(settings(tmp_path), FakeCommands(), socket_root=tmp_path / "runtime")
    write_hosts(network.paths["hosts"], ["granted.example"])
    sent = []

    def ask(path, command, timeout=1.0):
        sent.append((command, timeout))
        return {"policy": network.policy, "granted_hosts": ["granted.example"]}

    monkeypatch.setattr("firm_sandbox.host_network.ask", ask)
    assert network.reload_hosts(timeout=0.5)["granted_hosts"] == ["granted.example"]
    assert sent == [(b"hosts", 0.5)]
    answer(monkeypatch, {"policy": network.policy, "granted_hosts": [],
                         "hosts_error": "Invalid granted hosts"})
    with pytest.raises(RuntimeError, match="not confirmed"):
        network.reload_hosts()
    # No filter runs: nothing to confirm, and its proxy reads the file when it starts.
    for absent in (FileNotFoundError(), ConnectionRefusedError("a killed filter's socket")):
        answer(monkeypatch, absent)
        assert network.reload_hosts() is None


def short_root() -> Path:
    """A directory short enough for Unix socket paths."""
    root = Path("/tmp").resolve() / f"hn-{uuid4().hex[:8]}"
    root.mkdir(mode=0o700)
    return root


class Answering:
    """A filter stand-in that answers every command with ``reply``, as raw bytes or JSON."""

    def __init__(self, path: Path, reply):
        self.reply = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.bind(str(path))
        self.socket.listen()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                connection = self.socket.accept()[0]
            except OSError:
                return
            with connection:
                connection.recv(16)
                connection.sendall(self.reply)

    def close(self):
        self.socket.close()


def occupy(kind: str, path: Path, root: Path, held: list, policy: str):
    """Put ``kind`` at ``path``; whatever must stay open is added to ``held``."""
    if kind == "file":
        path.touch()
    elif kind == "directory":
        path.mkdir()
    elif kind == "stale socket":  # A killed filter's: bound, nobody listening.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(str(path))
    elif kind == "dangling link":
        path.symlink_to(root / "nothing")
    elif kind == "link to a file":
        (root / "file").touch()
        path.symlink_to(root / "file")
    elif kind in ("silent", "link to silent"):
        silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        target = path if kind == "silent" else root / "silent.sock"
        silent.bind(str(target))
        silent.listen()
        held.append(silent)
        if target != path:
            path.symlink_to(target)
    elif kind == "garbage":
        held.append(Answering(path, b"not json"))
    elif kind in ("answering", "link to answering"):
        target = path if kind == "answering" else root / "filter.sock"
        held.append(Answering(target, {"policy": policy, "granted_hosts": []}))
        if target != path:
            path.symlink_to(target)


@pytest.mark.parametrize(("kind", "state"), [
    ("nothing", Control.ABSENT),
    ("file", Control.ABSENT),
    ("directory", Control.ABSENT),
    ("stale socket", Control.ABSENT),
    ("dangling link", Control.ABSENT),
    ("link to a file", Control.SILENT),
    ("silent", Control.SILENT),
    ("link to silent", Control.SILENT),
    ("garbage", Control.SILENT),
    ("answering", Control.ANSWERED),
    ("link to answering", Control.ANSWERED),
])
def test_start_stop_reload_and_the_listener_agree_on_what_the_control_path_holds(
    monkeypatch, kind, state
):
    """One reading of the control path, and every site acts on it the same way."""
    root = short_root()
    held = []
    real_ask = host_network.ask
    # Silence costs each caller its whole timeout; a fifth of a second is enough here.
    monkeypatch.setattr(
        host_network, "ask", lambda path, command, timeout=1.0: real_ask(path, command, 0.2)
    )
    try:
        network = HostNetwork(settings(root), FakeCommands(), socket_root=root / "runtime")
        path = network.paths["control"]
        path.parent.mkdir()
        occupy(kind, path, root, held, policy="another policy")
        assert host_network.control(path, b"status")[0] is state

        no_wait(monkeypatch)
        network._filter = process = Exited()
        if state is Control.ABSENT:
            assert network.reload_hosts() is None
            network.stop()
            assert process.waited
            monkeypatch.setattr(network, "create_key", no_launch)
            with pytest.raises(Launched):
                network.start()
            with listener(path):
                assert stat.S_ISSOCK(path.lstat().st_mode)
            return
        if state is Control.ANSWERED:
            assert network.reload_hosts()["granted_hosts"] == []
        else:
            with pytest.raises(RuntimeError, match="not confirmed"):
                network.reload_hosts()
        with pytest.raises(RuntimeError, match="did not stop"):
            network.stop()
        assert not process.waited
        with pytest.raises(RuntimeError, match="Stop the VM"):
            network.start()
        with pytest.raises(RequestRefused, match="may be listening"):
            listener(path)
        assert os.path.lexists(path)  # Left in place for its owner.
    finally:
        for thing in held:
            thing.close()
        shutil.rmtree(root)


def test_a_control_reply_that_is_not_an_object_is_refused(monkeypatch):
    root = short_root()
    try:
        server = Answering(root / "net.sock", ["not", "an", "object"])
        try:
            with pytest.raises(NoReply, match="not an object"):
                ask(root / "net.sock", b"status")
            assert host_network.control(root / "net.sock", b"status") == (Control.SILENT, None)
        finally:
            server.close()
    finally:
        shutil.rmtree(root)


def test_a_control_reply_is_bounded_by_its_whole_timeout(tmp_path):
    """A filter that accepts and never answers costs the caller its timeout, no more."""
    import time

    root = Path("/tmp").resolve() / f"hn-{uuid4().hex[:8]}"
    root.mkdir(mode=0o700)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as silent:
            silent.bind(str(root / "net.sock"))
            silent.listen()
            started = time.monotonic()
            with pytest.raises(TimeoutError):
                ask(root / "net.sock", b"hosts", 0.3)
            assert time.monotonic() - started < 1
    finally:
        shutil.rmtree(root)


class Exited:
    """A filter process this object started, already exited."""

    def __init__(self):
        self.waited = False

    def wait(self, timeout=None):
        self.waited = True
        return 0


def no_wait(monkeypatch):
    """``stop()``'s five-second wait for the control path to go, without the seconds:
    each pause moves the clock past the wait."""
    skipped = [0.0]

    def sleep(seconds):
        skipped[0] += 5

    monkeypatch.setattr(
        "firm_sandbox.host_network.time",
        SimpleNamespace(monotonic=lambda: time.monotonic() + skipped[0], sleep=sleep),
    )


def answers(monkeypatch, *replies):
    """Like ``answer``, one reply per command; the last one is kept."""
    queue = list(replies)

    def ask(path, command, timeout=1.0):
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("firm_sandbox.host_network.ask", ask)


@pytest.mark.parametrize("absent", [FileNotFoundError(), ConnectionRefusedError()])
def test_stop_reaps_and_returns_when_no_filter_listens(tmp_path, monkeypatch, absent):
    network = HostNetwork(settings(tmp_path), FakeCommands(), socket_root=tmp_path / "runtime")
    network._filter = process = Exited()
    answer(monkeypatch, absent)
    network.stop()
    assert process.waited and network._filter is None


@pytest.mark.parametrize("silence", [
    TimeoutError("busy"), NoReply("empty reply"), OSError(errno.EMFILE, "Too many open files"),
])
def test_stop_never_takes_an_unanswering_filter_for_a_stopped_one(monkeypatch, silence):
    root = Path("/tmp").resolve() / f"hn-{uuid4().hex[:8]}"  # short enough for a socket path
    root.mkdir(mode=0o700)
    try:
        network = HostNetwork(settings(root), FakeCommands(), socket_root=root)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as still_there:
            still_there.bind(str(network.paths["control"]))  # The filter's socket is there.
            network._filter = process = Exited()
            answer(monkeypatch, silence)
            no_wait(monkeypatch)
            with pytest.raises(RuntimeError, match="did not stop"):
                network.stop()
            assert not process.waited and network._filter is process
        # A filter that answers and then removes its socket has stopped.
        network.paths["control"].unlink()
        answers(monkeypatch, {"stopping": True}, FileNotFoundError())
        network.stop()
        assert process.waited
    finally:
        shutil.rmtree(root)


def test_a_bug_asking_the_filter_is_never_read_as_its_silence(tmp_path, monkeypatch):
    network = HostNetwork(settings(tmp_path), FakeCommands(), socket_root=tmp_path / "runtime")
    answer(monkeypatch, ValueError("a bug in the client"))
    with pytest.raises(ValueError, match="a bug in the client"):
        network.boundary()


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_a_non_socket_at_the_control_path_means_no_filter_runs(monkeypatch, kind):
    root = Path("/tmp").resolve() / f"hn-{uuid4().hex[:8]}"  # short enough for a socket path
    root.mkdir(mode=0o700)
    try:
        network = HostNetwork(settings(root), FakeCommands(), socket_root=root / "runtime")
        control = network.paths["control"]
        control.parent.mkdir(parents=True)
        if kind == "file":
            control.touch()
        else:
            control.mkdir()
        network._filter = process = Exited()
        answer(monkeypatch, OSError(errno.ENOTSOCK, "Socket operation on non-socket"))
        no_wait(monkeypatch)
        network.stop()
        assert process.waited and network._filter is None
        monkeypatch.setattr(network, "create_key", no_launch)
        with pytest.raises(Launched):
            network.start()
        # The filter that start() launches binds its control socket in that place.
        with listener(control):
            assert stat.S_ISSOCK(control.lstat().st_mode)
    finally:
        shutil.rmtree(root)


def test_a_link_at_the_control_path_is_never_taken_for_no_filter(monkeypatch):
    root = Path("/tmp").resolve() / f"hn-{uuid4().hex[:8]}"  # short enough for a socket path
    root.mkdir(mode=0o700)
    try:
        network = HostNetwork(settings(root), FakeCommands(), socket_root=root / "runtime")
        control = network.paths["control"]
        control.parent.mkdir(parents=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as live:
            live.bind(str(root / "live.sock"))
            control.symlink_to(root / "live.sock")
            network._filter = process = Exited()
            answer(monkeypatch, TimeoutError("busy"))
            no_wait(monkeypatch)
            with pytest.raises(RuntimeError, match="did not stop"):
                network.stop()
            assert not process.waited
            with pytest.raises(RuntimeError, match="Stop the VM"):
                network.start()
    finally:
        shutil.rmtree(root)


def test_stop_and_start_refuse_a_runtime_that_may_be_another_firms(tmp_path, monkeypatch):
    def refuse():
        raise RuntimeError("runtime belongs to another firm")

    network = HostNetwork(
        settings(tmp_path), FakeCommands(), socket_root=tmp_path / "runtime", verify=refuse,
    )
    answer(monkeypatch, FileNotFoundError())
    for operation in (network.stop, network.start):
        with pytest.raises(RuntimeError, match="another firm"):
            operation()


class Launched(Exception):
    """``start()`` went on to launch a filter."""


def no_launch():
    raise Launched


@pytest.mark.parametrize("reply", [
    TimeoutError("busy"), NoReply("empty reply"), OSError(errno.EMFILE, "Too many open files"),
    {"policy": "another policy"}, {},
])
def test_start_never_takes_a_busy_or_different_filter_for_an_absent_one(monkeypatch, reply):
    root = short_root()
    try:
        network = HostNetwork(settings(root), FakeCommands(), socket_root=root)
        monkeypatch.setattr(network, "create_key", no_launch)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as busy:
            busy.bind(str(network.paths["control"]))  # The filter's socket is there.
            answer(monkeypatch, reply)
            with pytest.raises(
                RuntimeError, match="Stop the VM before changing its host network policy"
            ):
                network.start()
            for absent in (FileNotFoundError(), ConnectionRefusedError()):
                answer(monkeypatch, absent)
                with pytest.raises(Launched):
                    network.start()
    finally:
        shutil.rmtree(root)


def test_a_filter_that_accepts_and_never_answers_is_neither_stopped_nor_replaced(monkeypatch):
    """The real silence 06-3 describes: a filter alive on its socket but not answering."""
    root = Path("/tmp").resolve() / f"hn-{uuid4().hex[:8]}"
    root.mkdir(mode=0o700)
    try:
        network = HostNetwork(settings(root), FakeCommands(), socket_root=root)
        assert network.paths["control"] == root / "net.sock"
        monkeypatch.setattr(network, "create_key", no_launch)
        no_wait(monkeypatch)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as silent:
            silent.bind(str(network.paths["control"]))
            silent.listen()
            network._filter = process = Exited()
            with pytest.raises(RuntimeError, match="did not stop"):
                network.stop()
            assert not process.waited
            with pytest.raises(RuntimeError, match="Stop the VM before changing"):
                network.start()
    finally:
        shutil.rmtree(root)


@pytest.mark.parametrize(("soft", "hard", "chosen"), [
    (256, 2**63 - 1, 4096),  # launchd's default under an unlimited hard limit
    (256, 1024, 1024),  # never above the hard limit
    # A shell's limit past what the kernel lets one process open: a cap taken from it
    # would never bind, so it is lowered.
    (1048576, 2**63 - 1, 4096),
    (4096, 2**63 - 1, 4096),
])
def test_the_filter_sets_its_own_descriptor_limit_before_anything_else(
    tmp_path, monkeypatch, soft, hard, chosen
):
    import resource

    calls = []
    monkeypatch.setattr(resource, "getrlimit", lambda kind: (soft, hard))
    monkeypatch.setattr(resource, "setrlimit", lambda kind, limits: calls.append((kind, limits)))
    configuration = tmp_path / "network.json"
    configuration.write_text("not json")
    with pytest.raises(SandboxUnavailable, match="Unreadable network record"):
        serve(configuration)
    assert calls == [(resource.RLIMIT_NOFILE, (chosen, hard))]


MISSING = object()


def filter_record(tmp_path, **changes):
    """A network.json as ``HostNetwork.write_configuration`` writes it, with ``changes``
    (``MISSING`` leaves a member out)."""
    record = {
        "scratch": str(tmp_path / "scratch"), "socket_root": str(tmp_path / "runtime"),
        "subnet": "192.168.105.0/24", "proxy_port": 18080, "proxy_role": "analyst",
        "mode": "observe", "tooling_hosts": False, "allow_hosts": ["example.com"],
        **changes,
    }
    return {key: value for key, value in record.items() if value is not MISSING}


@pytest.mark.parametrize(
    "written",
    [
        b"not json",
        b"\xff\xfe",
        b"[]",
        json.dumps(filter_record(Path("/x"), subnet=MISSING)).encode(),
        json.dumps(filter_record(Path("/x"), subnet="10.0.0.0/8")).encode(),
        json.dumps(filter_record(Path("/x"), subnet="192.168.105.1/24")).encode(),
        json.dumps(filter_record(Path("/x"), subnet=24)).encode(),
        json.dumps(filter_record(Path("/x"), proxy_port="18080")).encode(),
        json.dumps(filter_record(Path("/x"), proxy_port=0)).encode(),
        json.dumps(filter_record(Path("/x"), mode="open")).encode(),
        json.dumps(filter_record(Path("/x"), mode=["observe"])).encode(),
        json.dumps(filter_record(Path("/x"), tooling_hosts=1)).encode(),
        json.dumps(filter_record(Path("/x"), proxy_role="Not A Role")).encode(),
        json.dumps(filter_record(Path("/x"), allow_hosts="example.com")).encode(),
        json.dumps(filter_record(Path("/x"), allow_hosts=["1.2.3.4"])).encode(),
        json.dumps(filter_record(Path("/x"), scratch=None)).encode(),
        json.dumps(filter_record(Path("/x"), socket_root=MISSING)).encode(),
    ],
)
def test_a_network_record_that_is_not_one_is_the_filters_outage(tmp_path, monkeypatch, written):
    """The host's own record: never read as a malformed argument of the owner's."""
    import resource

    monkeypatch.setattr(resource, "setrlimit", lambda kind, limits: None)
    configuration = tmp_path / "network.json"
    configuration.write_bytes(written)
    configuration.chmod(0o600)
    with pytest.raises(SandboxUnavailable, match="Unreadable network record") as failed:
        serve(configuration)
    assert not isinstance(failed.value, RequestRefused)


def test_a_network_record_is_read_as_written_and_refused_when_not_the_owners(tmp_path):
    configuration = tmp_path / "network.json"
    configuration.write_text(json.dumps(filter_record(tmp_path, allow_hosts=["b.com", "a.com"])))
    configuration.chmod(0o600)
    settings = host_network.read_configuration(configuration)
    assert settings["allow_hosts"] == ("a.com", "b.com")
    assert settings["scratch"] == tmp_path / "scratch"
    assert settings["socket_root"] == tmp_path / "runtime"
    assert settings["proxy_role"] == "analyst" and settings["proxy_port"] == 18080
    configuration.chmod(0o666)
    with pytest.raises(UnsafePrivateFile):
        host_network.read_configuration(configuration)


def test_a_descriptor_limit_that_cannot_be_set_stops_the_filter(tmp_path, monkeypatch):
    import resource

    def refuse(kind, limits):
        raise OSError(errno.EINVAL, "Invalid argument")

    monkeypatch.setattr(resource, "getrlimit", lambda kind: (1048576, 2**63 - 1))
    monkeypatch.setattr(resource, "setrlimit", refuse)
    configuration = tmp_path / "network.json"
    configuration.write_text("not json")
    with pytest.raises(SandboxUnavailable, match="descriptor limit to 4096"):
        serve(configuration)  # Before it reads its settings.


def test_the_filter_waits_out_descriptor_exhaustion_instead_of_spinning(tmp_path, monkeypatch):
    import resource

    paths = locations(tmp_path, socket_root=tmp_path / "runtime")
    paths["upstream"].parent.mkdir(parents=True, exist_ok=True)
    paths["upstream"].touch()  # the usernet child is up
    configuration = tmp_path / "network.json"
    configuration.write_text(json.dumps({
        "subnet": "192.168.105.0/24", "proxy_port": 18080, "mode": "observe",
        "proxy_role": "analyst", "tooling_hosts": False, "allow_hosts": [],
        "scratch": str(paths["scratch"]), "socket_root": str(tmp_path / "runtime"),
    }))
    turns, sleeps = [], []

    class Proxy:
        alive = True
        summary = SimpleNamespace(snapshot=dict)

        def __init__(self, **options):
            pass

        def refresh(self):
            pass

        start = stop = refresh

    class Backend:
        stdin = SimpleNamespace(close=lambda: None)

        def poll(self):
            return 0 if len(turns) >= 3 else None

        def wait(self, timeout=None):
            return 0

    class Exhausted:
        def accept(self):
            raise OSError(errno.EMFILE, "Too many open files")

        def close(self):
            pass

    def ready(readable, *args):
        turns.append(1)
        return [readable[1]], [], []  # the control socket has a caller queued

    monkeypatch.setattr(resource, "setrlimit", lambda kind, limits: None)
    monkeypatch.setattr("firm_sandbox.host_network.signal.signal", lambda *args: None)
    monkeypatch.setattr(host_network, "EgressProxy", Proxy)
    monkeypatch.setattr(host_network.subprocess, "Popen", lambda *args, **kwargs: Backend())
    monkeypatch.setattr(host_network, "listener", lambda path: Exhausted())
    monkeypatch.setattr("firm_sandbox.host_network.select.select", ready)
    monkeypatch.setattr(
        host_network, "time", SimpleNamespace(monotonic=time.monotonic, sleep=sleeps.append)
    )
    serve(configuration)
    assert len(turns) == 3 and sleeps == [host_network.TURN] * 3


def stubbed_filter(tmp_path, monkeypatch, *, usernet_up=True, proxy_error=None):
    """A filter's configuration with its usernet child, proxy and sockets stubbed out.

    The proxy reports itself stopped by ``proxy_error`` (``None``: its thread ended)."""
    paths = locations(tmp_path, socket_root=tmp_path / "runtime")
    paths["upstream"].parent.mkdir(parents=True, exist_ok=True)
    if usernet_up:
        paths["upstream"].touch()
    configuration = tmp_path / "network.json"
    configuration.write_text(json.dumps({
        "subnet": "192.168.105.0/24", "proxy_port": 18080, "mode": "observe",
        "proxy_role": "analyst", "tooling_hosts": False, "allow_hosts": [],
        "scratch": str(paths["scratch"]), "socket_root": str(tmp_path / "runtime"),
    }))

    class Proxy:
        alive = False
        error = proxy_error
        summary = SimpleNamespace(snapshot=dict)

        def __init__(self, **options):
            pass

        def refresh(self):
            pass

        start = stop = refresh

    class Backend:
        stdin = SimpleNamespace(close=lambda: None)

        def poll(self):
            return None if usernet_up else 1

        def wait(self, timeout=None):
            return 0

    import resource

    monkeypatch.setattr(resource, "setrlimit", lambda kind, limits: None)
    monkeypatch.setattr("firm_sandbox.host_network.signal.signal", lambda *args: None)
    monkeypatch.setattr(host_network, "EgressProxy", Proxy)
    monkeypatch.setattr(host_network.subprocess, "Popen", lambda *args, **kwargs: Backend())
    monkeypatch.setattr(
        host_network, "listener", lambda path: SimpleNamespace(close=lambda: None)
    )
    return configuration


def test_a_usernet_child_that_never_listens_is_the_filters_outage(tmp_path, monkeypatch):
    configuration = stubbed_filter(tmp_path, monkeypatch, usernet_up=False)
    with pytest.raises(SandboxUnavailable, match="Upstream usernet failed to start"):
        serve(configuration)


@pytest.mark.parametrize(
    ("ended", "raised"),
    [
        (None, SandboxUnavailable),
        (OSError(errno.EBADF, "Bad file descriptor"), SandboxUnavailable),
        (TypeError("a bug in the proxy's loop"), TypeError),
    ],
)
def test_a_stopped_proxy_ends_the_filter_with_what_ended_it(
    tmp_path, monkeypatch, ended, raised
):
    configuration = stubbed_filter(tmp_path, monkeypatch, proxy_error=ended)
    with pytest.raises(raised) as stopped:
        serve(configuration)
    if raised is SandboxUnavailable:
        assert str(stopped.value).startswith("Egress proxy stopped")
        assert stopped.value.__cause__ is ended
    else:
        assert stopped.value is ended


def test_egress_control_and_summary_read_the_live_filter_then_its_saved_record(
    tmp_path, monkeypatch
):
    network = HostNetwork(settings(tmp_path), FakeCommands(), socket_root=tmp_path / "runtime")
    answer(monkeypatch, {"egress": False, "saved": True})
    assert network.set_egress(False)["egress"] is False
    with pytest.raises(RuntimeError, match="not confirmed"):
        network.set_egress(True)
    summary = {"entries": [{"role": "analyst", "host": "pypi.org", "requests": 1}], "overflow": 0}
    answer(monkeypatch, {"egress_summary": summary})
    assert network.egress_summary() == {**summary, "live": True}
    answer(monkeypatch, ConnectionRefusedError("filter is down"))
    with pytest.raises(RuntimeError, match="unavailable"):
        network.egress_summary()
    network.paths["summary"].parent.mkdir()
    network.paths["summary"].write_text(json.dumps(summary))
    assert network.egress_summary() == {**summary, "live": False}
    assert network.prepare_egress(False) == {"egress": False, "live": False}
    assert network.saved_egress() is False


# ---- the network process, with a stand-in for Lima's usernet ---------------------------


@pytest.fixture
def live(tmp_path):
    """A HostNetwork whose filter process really runs; Lima's usernet only binds its socket.

    Unix socket paths are short-limited, so the VM directory lives directly under /tmp.
    """
    root = Path("/tmp").resolve() / f"hn-{uuid4().hex[:8]}"
    root.mkdir(mode=0o700)
    limactl = tmp_path / "limactl"
    # limactl usernet --endpoint EP --listen UPSTREAM ...: bind UPSTREAM and wait.
    limactl.write_text(
        f"#!/bin/sh\nexec {sys.executable} -c 'import socket, sys, time; "
        "s = socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.listen(); time.sleep(600)' "
        '"$5"\n'
    )
    limactl.chmod(0o700)
    network = HostNetwork(
        settings(root), FakeCommands({**os.environ, "FIRM_REAL_LIMACTL": str(limactl)}),
        socket_root=root / "rt", subnet="192.168.94.0/24",
    )
    network.paths["scratch"].mkdir(mode=0o700)
    network.write_configuration()
    yield network
    network.stop()
    shutil.rmtree(root)


def proxied(network, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", network.proxy_port), timeout=5) as connection:
        connection.sendall(request + b"\r\n")
        connection.shutdown(socket.SHUT_WR)
        answer = b""
        while chunk := connection.recv(65536):
            answer += chunk
        return answer


def test_the_network_process_runs_the_proxy_and_answers_its_control_commands(live):
    network = live
    write_hosts(network.paths["hosts"], ["granted.example"])
    network.start()
    assert network.ready(attached=False)
    assert stat.S_IMODE(network.paths["key"].stat().st_mode) == 0o600
    key = network.paths["key"].read_bytes()
    authorization = base64.b64encode(f"analyst:{token(key, 'analyst')}".encode())
    denied = proxied(network, b"CONNECT unlisted.example:443 HTTP/1.1\r\n"
                     b"Proxy-Authorization: Basic " + authorization + b"\r\n")
    assert denied.startswith(b"HTTP/1.1 403")
    assert proxied(network, b"CONNECT pypi.org:443 HTTP/1.1\r\n").startswith(b"HTTP/1.1 407")

    write_hosts(network.paths["hosts"], ["granted.example", "unlisted.example"])
    assert network.reload_hosts()["granted_hosts"] == ["granted.example", "unlisted.example"]
    summary = network.egress_summary()
    assert summary["live"] is True
    rows = {(row["role"], row["host"]): row for row in summary["entries"]}
    assert rows["analyst", "unlisted.example"]["denied"] == 1
    assert rows["unknown", "pypi.org"]["denied"] == 1

    assert network.set_egress(False)["egress"] is False and network.saved_egress() is False
    traffic = network.traffic()
    assert traffic["live"] is True and traffic["egress"] is False
    assert traffic["policy"] == network.policy and traffic["mode"] == "enforce"

    network.stop()
    assert not network.paths["control"].exists()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", network.proxy_port), timeout=1).close()
    assert network.egress_summary()["live"] is False
    lines = network.paths["requests"].read_text().splitlines()
    assert [json.loads(line)["reason"] for line in lines] == ["not_allowed", "credentials"]


def descriptors_of(pid) -> dict[int, str]:
    """Every descriptor process ``pid`` holds open, with what ``lsof`` names it."""
    listing = subprocess.run(
        [LSOF, "-n", "-P", "-a", "-p", str(pid), "-d", "0-65535", "-F", "fn"],
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout
    held, descriptor = {}, None
    for line in listing.splitlines():
        if line.startswith("f"):
            descriptor = int(line[1:])
            held[descriptor] = ""
        elif line.startswith("n") and descriptor is not None:
            held[descriptor] = line[1:]
    return held


def start_limited(network, monkeypatch, limit):
    """Start the filter under a hard descriptor limit of ``limit``."""
    import resource

    popen = subprocess.Popen

    def limited(*args, **kwargs):
        def lower():
            resource.setrlimit(resource.RLIMIT_NOFILE, (limit, limit))

        return popen(*args, preexec_fn=lower, **kwargs)

    monkeypatch.setattr(host_network.subprocess, "Popen", limited)
    try:
        network.start()
    finally:
        monkeypatch.setattr(host_network.subprocess, "Popen", popen)


def test_a_filter_whose_limit_holds_no_proxy_connection_does_not_start(live, monkeypatch):
    limit = FILTER_DESCRIPTORS + PROXY_DESCRIPTORS + DESCRIPTORS_PER_CONNECTION - 1
    with pytest.raises(RuntimeError, match="did not start"):
        start_limited(live, monkeypatch, limit)
    assert f"A descriptor limit of {limit} leaves" in live.paths["log"].read_text()


def test_egress_off_reaches_a_filter_whose_proxy_is_flooded_at_its_descriptor_limit(
    live, monkeypatch, tmp_path
):
    """Clients past the proxy's cap are turned away, so a control command always has a
    descriptor to arrive on, however many the guest opens: the cap is taken from the
    limit the filter runs at, beside the reserve, and the filter holds no more than its
    reserve outside the proxy."""
    limit = 64
    network = live
    start_limited(network, monkeypatch, limit)
    clients = []
    try:
        for _ in range(2 * limit):  # Each holds its slot, sending no request.
            try:
                clients.append(
                    socket.create_connection(("127.0.0.1", network.proxy_port), timeout=2)
                )
            except OSError:
                break
        assert len(clients) == 2 * limit
        assert network.set_egress(False)["egress"] is False
        assert network.boundary(attached=False) is Boundary.ENFORCED
        clients[-1].settimeout(5)
        assert clients[-1].recv(64).startswith(b"HTTP/1.1 503")  # Turned away at the cap.

        # The proxy's own descriptors outside its connections and its listener, as this
        # process sees them when one starts: its event loop's.
        before = open_descriptors()
        proxy = EgressProxy(port=0, role="analyst", log=RequestLog(tmp_path / "requests"))
        proxy.start()
        try:
            loop = len(open_descriptors() - before) - 1
        finally:
            proxy.stop()
        held = descriptors_of(network._filter.pid)
        serving = [name for name in held.values() if f":{network.proxy_port}" in name]
        capacity = (
            (limit - FILTER_DESCRIPTORS - PROXY_DESCRIPTORS) // DESCRIPTORS_PER_CONNECTION
        )
        assert len(serving) == 1 + capacity  # The listener and every admitted client.
        assert len(held) - len(serving) - loop <= FILTER_DESCRIPTORS
    finally:
        for client in clients:
            client.close()


def test_a_filter_without_the_tooling_tranche_refuses_tooling_hosts(live):
    network = HostNetwork(
        live.settings, live.commands, socket_root=live.socket_root, subnet=live.subnet,
        tooling_hosts=False,
    )
    network.write_configuration()
    network.start()  # Ready only once the filter reports this policy.
    try:
        assert network.ready(attached=False) and not live.ready(attached=False)
        key = network.paths["key"].read_bytes()
        authorization = base64.b64encode(f"analyst:{token(key, 'analyst')}".encode())
        denied = proxied(network, b"CONNECT github.com:443 HTTP/1.1\r\n"
                         b"Proxy-Authorization: Basic " + authorization + b"\r\n")
        assert denied.startswith(b"HTTP/1.1 403")
        assert b"Host not allowed by the firm: github.com" in denied
    finally:
        network.stop()


def test_a_proxy_that_cannot_listen_stops_the_filter_with_it(live):
    network = live
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", network.proxy_port))
        taken.listen()
        with pytest.raises(
            RuntimeError,
            match=f"did not start: another process holds its proxy port 127.0.0.1:"
                  f"{network.proxy_port}; inspect",
        ):
            network.start()
    assert not network.paths["control"].exists()
    assert "Egress proxy cannot listen" in network.paths["log"].read_text()


def test_the_port_probe_explains_only_a_port_it_saw_taken(monkeypatch):
    from firm_sandbox.host_network import _port_taken

    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        assert _port_taken(port)
    assert not _port_taken(port)

    def unavailable(*args, **kwargs):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr("firm_sandbox.host_network.socket.socket", unavailable)
    assert not _port_taken(port)  # A probe that cannot tell does not guess.


def test_a_start_that_fails_for_another_reason_does_not_blame_the_port(live, monkeypatch):
    network = live
    monkeypatch.setattr("firm_sandbox.host_network._port_taken", lambda port: False)
    network.paths["config"].write_text("{}")  # A filter that cannot read its settings.
    with pytest.raises(RuntimeError, match=r"did not start; inspect"):
        network.start()
    assert not network.paths["control"].exists()


def hand_over(path, descriptor=None):
    """Lima's side of the BESS handshake: one byte, carrying ``descriptor`` if given."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(5)
        connection.connect(str(path))
        try:
            if descriptor is None:
                connection.sendall(b"\0")
            else:
                send_descriptor(connection, descriptor)
        except OSError as exc:
            # The filter refuses a second NIC before it reads the handshake, and may hang
            # up before this send: done with this connection either way.
            if exc.errno not in (errno.ENOTCONN, errno.EPIPE, errno.ECONNRESET):
                raise
            return
        try:
            connection.recv(1)  # The filter is done with this connection.
        except ConnectionResetError:
            pass


def test_the_filter_outlives_bad_handshakes_hung_up_callers_and_a_second_nic(live):
    network = live
    network.start()
    hand_over(network.paths["fd"])  # No descriptor at all.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as caller:
        caller.connect(str(network.paths["control"]))  # Hangs up without a command.
    vm, nic = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    with vm, nic:
        hand_over(network.paths["fd"], nic.fileno())
        hand_over(network.paths["fd"], nic.fileno())
        status = ask(network.paths["control"], b"status")
    assert status["policy"] == network.policy and status["failed"] is False
    assert network.boundary(attached=False) is Boundary.ENFORCED
    log = network.paths["log"].read_text()
    assert "Invalid BESS descriptor handshake" in log
    assert "Refusing a second VM NIC" in log
