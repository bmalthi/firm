"""Host-owned packet boundary on Lima 2.2's private user-v2 BESS transport.

The VM receives the filter socket. Only the filter receives the upstream socket.
Losing this process closes the VM's link, rather than exposing an unfiltered route.
The same process runs the VM's egress proxy, the one destination the filter lets the
guest reach; if either fails, both stop.
"""

from __future__ import annotations

import array
import contextlib
import enum
import errno
import hashlib
import ipaddress
import json
import os
import resource
import select
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from .egress_proxy import (
    BASELINE_HOSTS,
    PROVIDER_BASELINE_HOSTS,
    EgressProxy,
    RequestLog,
    read_hosts,
    token,
)
from .errors import RequestRefused, SandboxUnavailable, failing_as_unavailable
from .host_paths import (
    UnsafeDirectory,
    atomic_write_json,
    atomic_write_text,
    create_if_absent,
    private_directory,
    read_private_json,
)
from .models import EGRESS_MODES, host_entries, identifier
from .network_observation import Traffic
from .packet_policy import MAX_FRAME, PacketPolicy, usernet_subnet

# The filter loop's longest wait for a caller, between its checks for a stop, a failed
# proxy and the next observation snapshot.
TURN = 0.25
# The descriptors the filter holds beside its proxy's, at their most: stdin, stdout and
# stderr (3); the usernet child's stdin pipe (1); the control and NIC listeners (2); the
# guest's NIC and the pair it is forwarded through (3); a control connection in hand (1);
# a NIC handshake in hand, the descriptor it carries and the transport to usernet (3); an
# atomic write's file and its directory (2).
FILTER_DESCRIPTORS = 3 + 1 + 2 + 3 + 1 + 3 + 2
# The descriptor limit the filter runs at, or its hard limit when that is lower; the proxy
# takes its connection cap from it.
DESCRIPTOR_LIMIT = 4096


def hosts_file(root: Path) -> Path:
    """The owner's granted hosts for the VM whose directory is ``root``."""
    return root / "hosts.json"


def locations(root: Path, socket_root: Path) -> dict[str, Path]:
    """The filter's files for the VM whose directory is ``root`` (``VMSettings.root``)."""
    scratch = root / "scratch"
    network = socket_root / "lima" / "_networks" / "user-v2"
    return {
        "pid": network / "usernet_user-v2.pid",
        "fd": network / "user-v2_fd.sock",
        "ep": network / "user-v2_ep.sock",
        "upstream": socket_root / "net-up.sock",
        "control": socket_root / "net.sock",
        "scratch": scratch,
        "config": scratch / "network.json",
        "log": scratch / "network.log",
        # The owner's cutoff decision and grants must survive scratch removal; keep them
        # beside the VM record, with the proxy key that never enters the guest.
        "egress": root / "egress.json",
        "hosts": hosts_file(root),
        "key": root / "proxy.key",
        "traffic": scratch / "traffic.json",
        "requests": scratch / "egress.jsonl",
        "summary": scratch / "egress-summary.json",
    }


def proxy_port(root: Path) -> int:
    """The VM's egress proxy port on host loopback, stable per VM directory.

    Usernet forwards ``gateway:port`` to the host's ``127.0.0.1:port``, so every VM on
    the host needs its own port, as every Linux VM has its own subnet. A port another
    process holds fails this filter's start instead of sharing a listener.
    """
    return 20000 + int(hashlib.sha256(str(root).encode()).hexdigest()[:8], 16) % 20000


def _port_taken(port: int) -> bool:
    """Whether another socket holds ``127.0.0.1:port`` as the proxy would bind it.

    Only explains a start that already failed closed; a probe that cannot tell answers
    ``False`` rather than guess.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # As the proxy binds.
            probe.bind(("127.0.0.1", port))
    except OSError as exc:
        return exc.errno == errno.EADDRINUSE
    return False


def policy_id(gateway: str, port: int, mode: str, *, tooling_hosts: bool = True) -> str:
    """The filter's one fixed exception, the proxy's mode and its baseline tranches; a
    grant never changes it."""
    policy = [gateway, port, mode] + ([] if tooling_hosts else ["providers-only"])
    return hashlib.sha256(json.dumps(policy).encode()).hexdigest()


def _write_json(path: Path, value) -> None:
    private_directory(path.parent)
    atomic_write_json(path, value)


def read_egress(path: Path, default=True) -> bool:
    try:
        value = json.loads(path.read_text())["egress"]
    except FileNotFoundError:
        value = default
    except (ValueError, KeyError, TypeError) as exc:
        raise SandboxUnavailable(f"Invalid persisted egress policy: {path}") from exc
    if type(value) is not bool:
        raise SandboxUnavailable(f"Invalid persisted egress policy: {path}")
    return value


def write_egress(path: Path, enabled: bool) -> None:
    if type(enabled) is not bool:
        raise ValueError("Egress control requires a boolean")
    _write_json(path, {"egress": enabled})


def write_hosts(path: Path, hosts) -> tuple[str, ...]:
    hosts = host_entries(hosts)
    _write_json(path, {"hosts": list(hosts)})
    return hosts


def read_proxy_key(path: Path) -> bytes:
    """The VM's proxy key as the running proxy holds it; never made here, so a key lost
    while the proxy runs cannot be replaced by one it would reject."""
    try:
        key = path.read_bytes()
    except FileNotFoundError:
        raise SandboxUnavailable(f"proxy key missing; stop and start the VM ({path})") from None
    if len(key) != 32:
        raise SandboxUnavailable(f"Invalid proxy key: {path}")
    return key


def create_proxy_key(path: Path) -> bytes:
    """The VM's 32-byte proxy key, created once with mode 0600 and never sent to the guest.

    Only a filter's start makes it, before the proxy that will check it reads it.
    """
    if not path.exists():
        private_directory(path.parent)
        create_if_absent(path, os.urandom(32))  # A concurrent creator's key wins.
    return read_proxy_key(path)


class Boundary(enum.Enum):
    """What a boundary probe established, keeping "no" apart from "I could not ask".

    The filter holds the only upstream socket, so an unreachable control socket
    never means an unfiltered guest: it means either a busy single-threaded
    ``serve()`` loop or a filter whose loss has already severed the guest's link.
    """

    ENFORCED = "enforced"
    UNENFORCED = "unenforced"
    UNREACHABLE = "unreachable"


class NoReply(Exception):
    """What holds a control path took the command and sent back no reply: more than any
    reply, or something that is not one JSON object (nothing at all among them)."""


def ask(path: Path, command: bytes, timeout: float = 1.0) -> dict:
    """One command on the control socket, answered within ``timeout`` seconds in all.

    Raises ``OSError`` (``TimeoutError`` past the bound) or ``NoReply`` instead of
    answering.
    """
    deadline = time.monotonic() + timeout

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("The filter's control socket did not answer in time")
        return left

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(remaining())
        connection.connect(str(path))
        connection.sendall(command)
        output = bytearray()
        while True:
            connection.settimeout(remaining())
            chunk = connection.recv(65536)
            if not chunk:
                break
            output.extend(chunk)
            # Bounded above the largest reply: the egress summary's 512 (role, host) rows.
            if len(output) > 512 * 1024:
                raise NoReply("Control reply exceeded its size limit")
        # The filter is the owner's own process, behind a socket in an owner-only
        # directory, and encodes every reply itself: owner-trusted JSON.
        try:
            reply = json.loads(output)
        except ValueError as exc:  # not JSON, or not UTF-8
            raise NoReply(f"Control reply is not JSON: {exc}") from exc
        if not isinstance(reply, dict):
            raise NoReply("Control reply is not an object")
        return reply


class Control(enum.Enum):
    """Whether a filter runs at a control path: the one reading every caller acts on."""

    ANSWERED = "answered"  # A filter took the command and replied.
    ABSENT = "absent"  # No filter listens there, so one may be started in its place.
    SILENT = "silent"  # Something holds the path and gave no answer: perhaps a busy filter.


def control(path: Path, command: bytes, timeout: float = 1.0) -> tuple[Control, dict | None]:
    """Send ``command`` to whatever is at ``path`` and say what that established.

    ``ABSENT`` only for nothing there, a socket nobody listens on (a killed filter's), a
    link to nothing, or a file or directory in the socket's place. A link to something
    else is never that answer: the connection followed it, perhaps to a live filter.
    Darwin also refuses a connection when a listener's queue is full; the filter's queue
    is the system's largest, so a refusal is read as a socket nobody listens on.
    """
    try:
        return Control.ANSWERED, ask(path, command, timeout)
    except (FileNotFoundError, ConnectionRefusedError):
        return Control.ABSENT, None
    except (OSError, NoReply):
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return Control.ABSENT, None  # Gone since: whatever held it has stopped.
        except OSError:
            return Control.SILENT, None
        if stat.S_ISSOCK(mode) or stat.S_ISLNK(mode):
            return Control.SILENT, None
        return Control.ABSENT, None


class HostNetwork:
    """One VM's filter and proxy. ``proxy_role`` names the one role every proxied request
    belongs to (the Mac); without it each request names its role with credentials.
    ``tooling_hosts`` keeps the tooling tranche in the proxy's baseline beside the model
    providers."""

    def __init__(
        self, settings, commands, *, socket_root: Path, subnet="192.168.5.0/24",
        verify=lambda: None, proxy_role=None, tooling_hosts=True,
    ):
        if type(tooling_hosts) is not bool:
            raise ValueError("tooling_hosts must be a boolean")
        self.settings, self.commands = settings, commands
        self.subnet = usernet_subnet(subnet)
        network = ipaddress.ip_network(self.subnet)
        self.socket_root = socket_root
        self.paths = locations(settings.root, socket_root)
        self.gateway = str(network.network_address + 2)
        self.proxy_port = proxy_port(settings.root)
        self.proxy_role = None if proxy_role is None else identifier(proxy_role)
        self.tooling_hosts = tooling_hosts
        self.policy = policy_id(
            self.gateway, self.proxy_port, settings.egress_mode, tooling_hosts=tooling_hosts,
        )
        # The control socket lives in socket_root, the VM's runtime. ``verify`` raises
        # SandboxUnavailable for a runtime that may be another firm's, whose filter would
        # otherwise answer here, before anything is sent to it or started in it.
        self._verify = verify
        # The filter this object started, kept so stop() can collect its exit.
        self._filter = None

    def write_configuration(self) -> None:
        """``network.json``, what the next filter process enforces."""
        _write_json(self.paths["config"], {
            "scratch": str(self.paths["scratch"]),
            "socket_root": str(self.socket_root),
            "subnet": self.subnet,
            "proxy_port": self.proxy_port,
            "proxy_role": self.proxy_role,
            "mode": self.settings.egress_mode,
            "tooling_hosts": self.tooling_hosts,
            "allow_hosts": list(self.settings.allow_hosts),
        })

    def create_key(self) -> None:
        """Make the proxy key if there is none. Only while no filter runs: ``start`` calls
        it before launching one."""
        if self.proxy_role is None:
            create_proxy_key(self.paths["key"])

    def proxy_url(self, identity: str) -> str:
        """``http://<identity>:<token>@<gateway>:<port>``, the Linux guest's proxy setting.

        The token is the only secret in it, and it names only ``identity``: the key it is
        derived from stays on the host.
        """
        if self.proxy_role is not None:
            # A bug, never a failure: only the Linux VM's runs ask, and its proxy has a key.
            raise RuntimeError("This VM's proxy takes no credentials")
        identifier(identity)
        secret = token(read_proxy_key(self.paths["key"]), identity)
        return f"http://{identity}:{secret}@{self.gateway}:{self.proxy_port}"

    def _control(self, command: bytes, timeout: float = 1.0) -> tuple[Control, dict | None]:
        self._verify()
        return control(self.paths["control"], command, timeout)

    def _query(self, command: bytes) -> dict | None:
        """The filter's reply, or ``None`` for callers that act the same on any silence."""
        return self._control(command)[1]

    def boundary(self, *, attached: bool = True) -> Boundary:
        """Whether the configured filter is enforcing, is not, or could not be asked."""
        try:
            state, record = self._control(b"status")
        except (SandboxUnavailable, UnsafeDirectory):
            # A refused runtime's filter, an unsafe one's included, is not this VM's to
            # ask; whatever acts through the runtime is refused by its own check.
            return Boundary.UNREACHABLE
        if state is not Control.ANSWERED:
            return Boundary.UNREACHABLE
        enforcing = (
            record.get("policy") == self.policy and (not attached or bool(record.get("attached")))
        )
        return Boundary.ENFORCED if enforcing else Boundary.UNENFORCED

    def ready(self, *, attached: bool = True) -> bool:
        """The conservative reading: anything short of a confirmed filter is not ready."""
        return self.boundary(attached=attached) is Boundary.ENFORCED

    def publish_lima_pid(self) -> int:
        """Identify the real network process in Lima's temporary usernet marker.

        Lima may signal this PID during failed startup or shutdown. Publishing
        the runtime/launcher PID here would terminate the runtime itself.
        """
        target = self.paths["pid"]
        # Never leave an earlier runtime PID available to Lima's failure
        # cleanup if this network-status lookup fails.
        target.unlink(missing_ok=True)
        status = self._query(b"status")
        pid = status.get("pid") if status else None
        if (not status or status.get("policy") != self.policy
                or status.get("failed") or type(pid) is not int or pid <= 1
                or pid == os.getpid()):
            raise SandboxUnavailable("Cannot identify the live host network process for Lima")
        target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        atomic_write_text(target, str(pid) + "\n")
        return pid

    def traffic(self) -> dict:
        result = self._query(b"traffic")
        if result is None:
            try:
                result = json.loads(self.paths["traffic"].read_text())
            except (OSError, ValueError) as exc:
                raise SandboxUnavailable("Network observation is unavailable") from exc
            return {**result, "live": False}
        return {**result, "live": True}

    def egress_summary(self) -> dict:
        """The proxy's requests by role and host; the last persisted one when it is down."""
        result = self._query(b"egress-summary")
        summary = result.get("egress_summary") if result else None
        if not isinstance(summary, dict):
            try:
                summary = json.loads(self.paths["summary"].read_text())
            except (OSError, ValueError) as exc:
                raise SandboxUnavailable("Egress summary is unavailable") from exc
            return {**summary, "live": False}
        return {**summary, "live": True}

    def reload_hosts(self, timeout: float = 1.0) -> dict | None:
        """Have the running proxy read ``hosts.json`` again, and confirm what it holds.

        ``None`` when no filter runs: its proxy reads the file when it starts. A filter
        that does not confirm within ``timeout`` seconds raises, like one that refuses.
        """
        expected = list(read_hosts(self.paths["hosts"]))
        state, result = self._control(b"hosts", timeout)
        if state is Control.ABSENT:
            return None
        if state is Control.SILENT or result.get("granted_hosts") != expected:
            raise SandboxUnavailable("Allowed hosts change was not confirmed")
        return result

    def set_egress(self, enabled: bool) -> dict:
        if type(enabled) is not bool:
            raise ValueError("Egress control requires a boolean")
        result = self._query(b"egress-on" if enabled else b"egress-off")
        if result is None or result.get("egress") is not enabled:
            raise SandboxUnavailable("Network egress change was not confirmed")
        if result.get("saved") is not True:
            # Only a cutoff takes effect unsaved: it holds now, the next boot has egress.
            raise SandboxUnavailable(
                "Egress is off in the running filter but could not be saved for the next "
                "boot; see the VM's network.log"
            )
        return result

    def saved_egress(self) -> bool:
        return read_egress(self.paths["egress"])

    def prepare_egress(self, enabled: bool) -> dict:
        """Set the next boot's policy. Caller must hold the firm lifecycle lock.

        This does not claim to change a running filter; use set_egress and require its
        acknowledgement for a live VM.
        """
        write_egress(self.paths["egress"], enabled)
        return {"egress": enabled, "live": False}

    def start(self) -> None:
        state, status = self._control(b"status")
        if state is Control.ANSWERED and status.get("policy") == self.policy:
            return
        if state is not Control.ABSENT:
            # A filter that answers, or that is too busy to, holds the port and the
            # sockets a new one needs.
            raise RequestRefused("Stop the VM before changing its host network policy")
        self.create_key()
        self.paths["pid"].parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with self.paths["log"].open("wb") as log:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-m",
                    "firm_sandbox.network_main",
                    str(self.paths["config"]),
                ],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                env=self.commands.env,
                start_new_session=True,
            )
        deadline = time.monotonic() + 10
        while process.poll() is None and time.monotonic() < deadline:
            if self.ready(attached=False):
                self._filter = process
                return
            time.sleep(0.05)
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        reason = ""
        if _port_taken(self.proxy_port):
            reason = f": another process holds its proxy port 127.0.0.1:{self.proxy_port}"
        raise SandboxUnavailable(
            f"Host network boundary did not start{reason}; inspect {self.paths['log']}"
        )

    def stop(self) -> None:
        # Silence is not absence: a busy filter may have the stop queued, and one that
        # still runs must not be taken for gone. Only the control path going absent
        # says it has stopped; the filter keeps its socket until it has let go of the rest.
        state, _ = self._control(b"stop")
        deadline = time.monotonic() + 5
        while state is not Control.ABSENT:
            if time.monotonic() >= deadline:
                raise SandboxUnavailable("Host network boundary did not stop")
            time.sleep(0.05)
            state, _ = self._control(b"status", max(0.05, deadline - time.monotonic()))
        self._reap()

    def _reap(self) -> None:
        """Collect the exit of a filter this object started, so it leaves no zombie."""
        process, self._filter = self._filter, None
        if process is None:
            return
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._filter = process


class HandshakeRefused(Exception):
    """A VM NIC handshake the filter does not take: not exactly one Unix datagram
    socket, or a NIC while it already forwards one."""


def receive_fd(connection: socket.socket) -> socket.socket:
    connection.settimeout(2)
    _, controls, flags, _ = connection.recvmsg(1, socket.CMSG_SPACE(4 * 4))
    descriptors = []
    for level, kind, data in controls:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            values = array.array("i")
            values.frombytes(data[: len(data) - len(data) % values.itemsize])
            descriptors.extend(values)
    if len(descriptors) != 1 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
        for descriptor in descriptors:
            os.close(descriptor)
        raise HandshakeRefused("Invalid BESS descriptor handshake")
    try:
        result = socket.socket(fileno=descriptors[0])
    except OSError:
        os.close(descriptors[0])  # Not a socket at all: nothing owns it but this call.
        raise HandshakeRefused("BESS endpoint must be a Unix datagram socket") from None
    if result.family != socket.AF_UNIX or result.type != socket.SOCK_DGRAM:
        result.close()
        raise HandshakeRefused("BESS endpoint must be a Unix datagram socket")
    result.setblocking(False)
    return result


def forward(
    guest: socket.socket,
    upstream: socket.socket,
    retained: socket.socket,
    policy: PacketPolicy,
    stop,
    traffic=None,
) -> None:
    # Keep the sent socket alive for the connection lifetime, as Lima's VZ driver
    # does; Darwin can otherwise sever a datagram pair during descriptor transfer.
    with guest, upstream, retained:
        while not stop.is_set():
            readable, _, _ = select.select([guest, upstream], [], [], 0.25)
            for source in readable:
                direction = "outbound" if source is guest else "inbound"
                try:
                    frame, _, flags, _ = source.recvmsg(MAX_FRAME)
                except BlockingIOError:
                    # A readable report with nothing left to read (another reader, or a
                    # spurious wakeup) is not a lost frame and must not end the link.
                    continue
                except ConnectionResetError:
                    return  # Normal VM shutdown also closes this datagram link.
                if flags & socket.MSG_TRUNC:
                    if traffic is not None:
                        traffic.drop(direction, "truncated")
                    continue
                if not frame:
                    return
                allowed = policy.outbound(frame) if source is guest else policy.inbound(frame)
                if source is guest and traffic is not None:
                    traffic.observe(frame, allowed)
                if allowed:
                    target = upstream if source is guest else guest
                    try:
                        target.send(frame)
                    except BlockingIOError:
                        # Packet loss under backpressure is safer than unbounded queues.
                        if traffic is not None:
                            traffic.drop(direction, "would_block")
                    except OSError as exc:
                        if exc.errno == errno.ENOBUFS:
                            if traffic is not None:
                                traffic.drop(direction, "enobufs")
                            continue
                        destination = "upstream" if source is guest else "guest"
                        raise SandboxUnavailable(
                            f"Network send to {destination} failed ({len(frame)} bytes): {exc}"
                        ) from exc


def listener(path: Path) -> socket.socket:
    """A listening socket at ``path``, in place of whatever ``control`` finds no filter in.

    Anything else there, answering or silent, is refused: it may be a live filter.
    """
    if control(path, b"status")[0] is not Control.ABSENT:
        raise RequestRefused(f"Another process may be listening at {path}")
    try:
        directory = stat.S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        directory = False
    if directory:
        path.rmdir()  # Only an empty one: anything inside is not the filter's to remove.
    else:
        path.unlink(missing_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    path.chmod(0o600)
    # The single-threaded serve() loop accepts one connection per turn while every
    # in-flight guest call re-checks the boundary periodically. A short backlog makes
    # Darwin refuse those probes outright, so the queue must absorb the concurrency
    # rather than turning it into refusals the callers have to reason about.
    sock.listen(socket.SOMAXCONN)
    sock.settimeout(0.25)
    return sock


def _log(message: str) -> None:
    """One line in ``network.log``, where the filter's output goes."""
    print(message, file=sys.stderr, flush=True)


def _persist(path: Path, snapshot) -> None:
    """Replace ``path`` with ``snapshot``, owner-only from its first byte; best effort.

    Observation failure must not break enforcement or shutdown.
    """
    with contextlib.suppress(OSError):
        atomic_write_json(path, snapshot)


class _Link:
    """The guest NIC's forwarding state, which control commands read and change."""

    def __init__(self, egress: bool):
        self.egress = egress
        self.policy = None
        self.worker = None

    @property
    def attached(self) -> bool:
        return bool(self.worker and self.worker.is_alive() and self.policy.address)

    @property
    def failed(self) -> bool:
        return bool(self.worker and not self.worker.is_alive())


def _handle_control(connection, *, link, proxy, traffic, paths, status, persist, stop) -> None:
    """Answer one control command; ``status`` holds the fields every reply carries.

    A caller that goes away loses only its own answer, and ``stop`` stops the filter
    whether or not its caller hears the reply.
    """
    command = b""
    try:
        connection.settimeout(1)
        command = connection.recv(16)
        observation = {}
        if command in {b"egress-on", b"egress-off"}:
            enabled = command == b"egress-on"
            try:
                write_egress(paths["egress"], enabled)
            except (OSError, UnsafeDirectory) as exc:
                # Unsaved, turning egress on would not survive a restart, so it does not
                # happen and the reply's ``egress`` says so. Turning it off always takes
                # effect now: cutting the guest off never waits on a disk write. Either
                # way the reply's ``saved`` says the next boot does not have it.
                _log(f"Cannot save the egress setting: {exc}")
                saved = False
            else:
                saved = True
            observation["saved"] = saved
            if saved or not enabled:
                link.egress = enabled
                if link.policy is not None:
                    link.policy.egress = enabled
                if not enabled:
                    # The filter now drops their frames; end them outright too.
                    proxy.close_relays()
        elif command == b"hosts":
            # A nudge: the proxy re-reads the file on every change anyway.
            proxy.refresh(force=True)
            if proxy.hosts_error:
                observation["hosts_error"] = proxy.hosts_error
            observation["granted_hosts"] = list(proxy.granted)
        elif command == b"egress-summary":
            observation["egress_summary"] = proxy.summary.snapshot()
            persist()
        elif command == b"traffic":
            observation = traffic.snapshot()
            persist()
        connection.sendall(json.dumps({
            **status,
            "attached": link.attached,
            "failed": link.failed,
            "egress": link.egress,
            **observation,
        }).encode())
    except OSError:
        pass  # The caller gave up waiting; the next probe asks again.
    finally:
        if command == b"stop":
            stop.set()


def _attach_nic(connection, *, link, upstream: Path, port, subnet, stop, traffic) -> None:
    """Take the guest's one NIC from Lima and start forwarding it through the policy.

    Raises ``OSError`` or ``HandshakeRefused`` with every descriptor it received or made
    already closed: the filter goes on serving the NIC it has, or waits for a good
    handshake.
    """
    if link.worker is not None:
        raise HandshakeRefused("Refusing a second VM NIC")
    guest = receive_fd(connection)
    client = server = None
    try:
        client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        for endpoint in (client, server):
            endpoint.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024**2)
            endpoint.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024**2)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as transport:
            transport.settimeout(2)
            transport.connect(str(upstream))
            transport.sendmsg(
                [b"\0"],
                [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [server.fileno()]))],
            )
        client.setblocking(False)
        policy = PacketPolicy(port, egress=link.egress, subnet=subnet)
        worker = threading.Thread(
            target=forward,
            args=(guest, client, server, policy, stop, traffic),
            daemon=True,
        )
        worker.start()
    except BaseException:
        for endpoint in (guest, client, server):
            if endpoint is not None:
                endpoint.close()
        raise
    link.policy, link.worker = policy, worker


def read_configuration(path: Path) -> dict:
    """``network.json`` as ``HostNetwork.write_configuration`` writes it, for ``serve``.

    The host's own record. One that is not the owner's is refused as it is
    (``UnsafePrivateFile``, a ``RequestRefused``); one that is not a filter's record (not
    JSON, a member missing, or one the host would not have written) is
    ``SandboxUnavailable``, as ``guest_control.read_record`` names a record that is not
    one. Its paths come back as paths and its allowlist as ``host_entries`` makes it.
    """

    def unreadable(why):
        return SandboxUnavailable(f"Unreadable network record {path}: {why}")

    try:
        settings = read_private_json(path)
        usernet_subnet(settings["subnet"])
        if settings["proxy_role"] is not None:
            identifier(settings["proxy_role"])
        read = {
            "allow_hosts": host_entries(settings["allow_hosts"]),
            "scratch": Path(settings["scratch"]),
            "socket_root": Path(settings["socket_root"]),
        }
        port, mode, tooling = settings["proxy_port"], settings["mode"], settings["tooling_hosts"]
    except (ValueError, KeyError, TypeError) as exc:
        raise unreadable(exc) from exc
    if (type(port) is not int or not 1 <= port <= 65535 or mode not in EGRESS_MODES
            or type(tooling) is not bool):
        raise unreadable("invalid egress proxy settings")
    return {**settings, **read}


def serve(configuration: Path) -> None:
    # The proxy takes its connection cap from the soft descriptor limit, leaving
    # FILTER_DESCRIPTORS for this loop, so a control command, egress off included, always
    # has a descriptor to arrive on. An inherited limit is no budget: launchd's default is
    # 256, and a shell's can be more than the kernel lets one process open, so a cap taken
    # from it would never bind. The filter sets its own, raising or lowering it.
    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    limit = min(hard, DESCRIPTOR_LIMIT)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
    except (OSError, ValueError) as exc:
        raise SandboxUnavailable(
            f"Cannot set the filter's descriptor limit to {limit}: {exc}"
        ) from exc
    if os.getuid() == 0:
        raise ValueError("Run the sandbox as an ordinary host user")
    settings = read_configuration(configuration)
    subnet = settings["subnet"]
    gateway = str(ipaddress.ip_network(subnet).network_address + 2)
    port, mode, proxy_role = settings["proxy_port"], settings["mode"], settings["proxy_role"]
    tooling = settings["tooling_hosts"]
    policy_name = policy_id(gateway, port, mode, tooling_hosts=tooling)
    paths = locations(settings["scratch"].parent, settings["socket_root"])
    proxy = EgressProxy(
        port=port, mode=mode, log=RequestLog(paths["requests"]),
        allow_hosts=settings["allow_hosts"], role=proxy_role,
        key=None if proxy_role is not None else read_proxy_key(paths["key"]),
        hosts_path=paths["hosts"],
        baseline=BASELINE_HOSTS if tooling else PROVIDER_BASELINE_HOSTS,
        reserve=FILTER_DESCRIPTORS,
    )
    proxy.refresh()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    link = _Link(read_egress(paths["egress"]))
    backend = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-m",
            "firm_sandbox.usernet_child",
            "--endpoint",
            str(paths["ep"]),
            "--listen",
            str(paths["upstream"]),
            "--subnet",
            subnet,
            "--mtu",
            "1500",
        ],
        stdin=subprocess.PIPE,
    )
    network = commands = None
    traffic = Traffic(gateway=gateway)
    status = {"policy": policy_name, "pid": os.getpid(), "mode": mode}
    next_snapshot = time.monotonic() + 5

    def persist_observations():
        _persist(paths["traffic"], {**traffic.snapshot(), "egress": link.egress})
        _persist(paths["summary"], proxy.summary.snapshot())

    try:
        deadline = time.monotonic() + 8
        while not paths["upstream"].exists():
            if backend.poll() is not None or time.monotonic() > deadline or stop.is_set():
                raise SandboxUnavailable("Upstream usernet failed to start")
            time.sleep(0.05)
        # Bound before the guest can attach: a filter that reports ready has its proxy.
        proxy.start()
        # The control path first: it is where another filter would answer.
        commands = listener(paths["control"])
        network = listener(paths["fd"])
        while not stop.is_set() and backend.poll() is None:
            if not proxy.alive:
                # What ended the proxy's loop: a host failure named, a bug as itself.
                with failing_as_unavailable("Egress proxy stopped"):
                    if proxy.error is not None:
                        raise proxy.error
                raise SandboxUnavailable("Egress proxy stopped")
            if time.monotonic() >= next_snapshot:
                persist_observations()
                next_snapshot = time.monotonic() + 5
            readable, _, _ = select.select([network, commands], [], [], TURN)
            for ready in readable:
                try:
                    connection = ready.accept()[0]
                except OSError as exc:
                    if exc.errno in (errno.EMFILE, errno.ENFILE):
                        # The proxy's cap leaves this loop its descriptors, so only the
                        # system's table, or a limit lowered under the filter, can be out
                        # of them, and nothing here frees one. The caller stays queued:
                        # take it next turn rather than spin on it.
                        time.sleep(TURN)
                    continue  # Otherwise the caller went away before its turn came.
                with connection:
                    if ready is commands:
                        _handle_control(
                            connection, link=link, proxy=proxy, traffic=traffic, paths=paths,
                            status=status, persist=persist_observations, stop=stop,
                        )
                        continue
                    try:
                        _attach_nic(
                            connection, link=link, upstream=paths["upstream"], port=port,
                            subnet=subnet, stop=stop, traffic=traffic,
                        )
                    except (OSError, HandshakeRefused) as exc:
                        _log(f"Refused a VM NIC handshake: {exc}")
    finally:
        stop.set()
        if network:
            network.close()
        if link.worker:
            link.worker.join(timeout=1)
        proxy.stop()
        persist_observations()
        try:
            backend.stdin.close()
        except OSError:
            pass  # The reaper already exited; the wait below still collects it.
        try:
            backend.wait(timeout=3)
        except subprocess.TimeoutExpired:
            backend.kill()
            backend.wait()
        for key in ("fd", "ep", "upstream"):
            paths[key].unlink(missing_ok=True)
        # Last, and only if this filter bound it: callers wait on the control socket
        # until everything else is let go, so its going is what a stop waits for.
        if commands:
            paths["control"].unlink(missing_ok=True)
            commands.close()
