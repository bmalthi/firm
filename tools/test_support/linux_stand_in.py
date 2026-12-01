"""The Linux VM as the test suites stand it in: one stand-in, for every suite.

Test support only: no firm uses it and nothing here is installed in a guest. It ships
beside ``testing`` for the same reason: each package's suite, run from its own sdist,
and the tools suite import it. It imports no test framework.

Everything above what a VM itself provides is firm_sandbox's own code:

- ``SimulatedGuest`` is the guest system under the real guest controller
  (``linux_vm_guest``): each privileged step the controller takes is recorded and
  answered as a guest would, and every pure step runs for real against a local tree
  (``guest_tree``).
- ``BootedGuest`` adds what runs in a booted VM: each run's supervisor is the
  controller's own ``supervise`` on a thread, a role's process is a pipe and an exit
  code inside its slice, a slice stop kills it, and the guest-control channel's request
  is answered by the controller's own ``serve``.
- ``SimulatedLinuxVM`` is the real ``LinuxVM`` driver, its guest-control channel
  included, over a ``BootedGuest``. Only Lima (the VM's power and its disk) and the
  packet filter (``SimulatedNetwork``) are simulated.
- ``simulated_sandbox`` is a real ``Sandbox`` over a booted ``SimulatedLinuxVM``, its
  host SSH forwards simulated (``SimulatedTunnel``), and ``local_runner`` gives a
  ``FileServer`` the guest's file steps on a local tree, through the same guest control.

A ``patch`` argument is pytest's ``monkeypatch``: only its ``setattr`` is used, and it
puts every module path and seam back after the test.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import threading
import traceback
import uuid
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from firm_sandbox import lima_paths, tunnel
from firm_sandbox import linux_vm_guest as guest
from firm_sandbox.commands import CommandError
from firm_sandbox.errors import SandboxError, SandboxUnavailable
from firm_sandbox.guest_control import GuestControl, lifecycle, read_record, save
from firm_sandbox.host_network import Boundary, locations, read_egress, write_egress
from firm_sandbox.host_paths import private_directory
from firm_sandbox.linux_vm import LinuxVM
from firm_sandbox.models import Config
from firm_sandbox.sandbox import Sandbox

# The guest controller's paths, as (directory in the tree, module attribute).
TREE = (
    ("state", "STATE"), ("sessions", "SESSIONS"), ("run", "RUN_ROOT"), ("home", "HOMES"),
    ("etc", "SUBID"), ("units", "UNITS"), ("cgroup", "CGROUP"), ("proc", "PROC"),
)


def _make_tree(root: Path, boot_id: str) -> None:
    """The guest's own directories, as a guest has them, and what its kernel reports."""
    for name in (*(name for name, _ in TREE), "proc/sys/kernel/random", "proc/self"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "proc/sys/kernel/random/boot_id").write_text(boot_id + "\n")
    (root / "proc/self/mountinfo").write_text("")


def guest_tree(root: Path, patch) -> Path:
    """Point the guest controller's paths into ``root``, a fresh guest's tree."""
    _make_tree(root, "boot-1")
    for name, attribute in TREE:
        patch.setattr(guest, attribute, root / name)
    patch.setattr(guest, "LOGIND_CONF", root / "etc" / "logind.conf.d" / "firm.conf")
    patch.setattr(guest, "SMB_CONF", root / "etc" / "samba" / "smb.conf")
    return root


class SimulatedGuest(guest.Privileged):
    """The controller's privileged steps recorded and answered, never run.

    A command is answered from ``replies``, keyed by an argv prefix, and succeeds by
    default. Accounts a recorded ``useradd`` creates are visible to later lookups;
    mounts recorded by ``mount.cifs`` or ``mount`` are mounted until ``umount``;
    ownership set through ``chown`` is what ``owner`` reports; ``spawn`` hands out
    ``processes`` in turn; the scratch worker runs in this process.
    """

    def __init__(self, tree: Path | None = None):
        super().__init__()
        self.tree = tree
        self.environments = []
        # No session is open on a guest's file server.
        self.replies = {("smbstatus",): (0, '{"sessions": {}}')}
        self.accounts = {}
        self.mounts = set()
        self.owned = {}
        self.spawned = []
        self.processes = []

    def run(self, argv, *, input=None, env=None, check=True, timeout=None, pass_fds=()):
        argv = [str(item) for item in argv]
        self.commands.append(argv)
        self.environments.append(env)
        code, output = next(
            (
                reply
                for prefix, reply in self.replies.items()
                if tuple(argv[: len(prefix)]) == prefix
            ),
            (0, ""),
        )
        if argv[0] == "useradd" and not code:
            name = argv[-1]
            uid = int(argv[argv.index("-u") + 1]) if "-u" in argv else 65533
            gid = int(argv[argv.index("-g") + 1]) if "-g" in argv else uid
            home = argv[argv.index("-d") + 1] if "-d" in argv else ""
            self.accounts[name] = SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=gid, pw_dir=home)
        elif argv[0] == "mount.cifs" and not code:
            self.mounts.add(argv[2])
        elif argv[0] == "mount" and not code:
            self.mounts.add(argv[-1])
        elif argv[0] == "umount":
            self.mounts.discard(argv[-1])
        if check and code:
            raise subprocess.CalledProcessError(code, argv, output)
        return subprocess.CompletedProcess(argv, code, output, output)

    def lookup(self, *, name=None, uid=None):
        for entry in self.accounts.values():
            if entry.pw_name == name or entry.pw_uid == uid:
                return entry
        return None

    def chown(self, fd, uid, gid):
        self.owned[os.fstat(fd).st_ino] = (uid, gid)

    def owner(self, fd):
        return self.owned.get(os.fstat(fd).st_ino, (0, 0))[0]

    def mounted(self, point):
        return point in self.mounts

    def reclaim_worker(self, request, timeout):
        return guest.reclaim_scratch(
            request["info"],
            request["deadline"],
            entire_home=request["entire_home"],
            target=request.get("target", "scratch"),
            recreate=request.get("recreate", True),
        )

    def wait_for_socket(self, path, deadline):
        pass  # No daemon of a guest's creates a socket here.

    @contextmanager
    def as_user(self, info):
        yield

    def spawn(self, argv, **options):
        self.spawned.append(([str(item) for item in argv], options))
        if self.processes:
            return self.processes.pop(0)
        return SimpleNamespace(pid=4242, wait=lambda: 0, stdout=io.BytesIO(b""))


@contextmanager
def _swapped(**values):
    """The guest module's attributes set to ``values`` for one call, then put back."""
    previous = {name: getattr(guest, name) for name in values}
    for name, value in values.items():
        setattr(guest, name, value)
    try:
        yield
    finally:
        for name, value in previous.items():
            setattr(guest, name, value)


def _serve(raw: bytes) -> tuple[bytes, bytes, int]:
    """The guest controller's process answering the request ``raw``: what it writes on
    stdout and on stderr, and its exit status. One whose controller raised ends as Python
    ends it: its traceback on stderr, status 1."""
    replies = io.BytesIO()
    try:
        guest.serve(io.BytesIO(raw), replies)
    except Exception:  # noqa: BLE001 - the process exits with what it raised
        return replies.getvalue(), traceback.format_exc().encode(), 1
    return replies.getvalue(), b"", 0


class _LocalChannel(GuestControl):
    """The Linux VM's guest control, to a controller with no VM around it: no runtime to
    vouch for, a boundary always enforced, and the controller's process ``popen_factory``.
    """

    guest_instance = LinuxVM.guest_instance
    guest_controller_command = LinuxVM.guest_controller_command
    guest_codes = LinuxVM.guest_codes
    guest_results = LinuxVM.guest_results
    lima = "limactl"
    paths = SimpleNamespace(verify_runtime=lambda: None)
    network = SimpleNamespace(boundary=lambda: Boundary.ENFORCED)
    commands = SimpleNamespace(env={})


def local_runner(root: Path):
    """A ``FileServer`` runner doing the guest controller's file steps on a local tree.

    One ``SimulatedGuest`` records every call, so accounts persist across calls as in a
    guest. Each request goes the way a Linux VM's does: through its guest control, its
    reply read by ``control_request`` and its result checked against the ``files``
    shape, so a step's failure reaches the caller as from a real guest. The controller's
    own lock is beside ``root``, where its state would be in a guest.
    """
    root = Path(root)
    recorder = SimulatedGuest(root)
    state = root.with_name(f".{root.name}-controller")
    proc = state / "proc"
    (proc / "self").mkdir(parents=True, exist_ok=True)
    (proc / "self/mountinfo").write_text("")

    def controller(argv, *, stdin, **_options):
        raw = json.dumps({**json.loads(stdin.read()), "root": str(root)}).encode()

        def answer():
            with _swapped(
                privileged=recorder, SMB_CONF=root / "smb.conf", STATE=state, PROC=proc
            ):
                return _serve(raw)

        return ControllerProcess(answer)

    channel = _LocalChannel(popen_factory=controller)
    return lambda request: channel._rpc("files", **request)


class _RoleProcess:
    """A role's process as its supervisor sees it: output on a pipe, then an exit code.

    ``exited`` is told when it exits, as the kernel tells the process's cgroup.
    """

    def __init__(self, uid, exited):
        self.uid = uid
        read, self._write = os.pipe()
        self.stdout = os.fdopen(read, "rb")
        self.code = None
        self._exited = exited
        self._lock = threading.Lock()

    @property
    def exited(self):
        return self._write is None

    def exit(self, output=b"", code=0):
        """Write ``output`` and exit with ``code``; a process that already exited stays so."""
        with self._lock:
            if self._write is None:
                return
            os.write(self._write, output)
            os.close(self._write)
            self._write, self.code = None, code
        self._exited(self.uid)

    def wait(self):
        return self.code


def _write_all(descriptor, data):
    """Write ``data`` and close; a reader that stopped reading ends the write."""
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view):]
    except BrokenPipeError:
        pass  # The caller stopped reading: at its deadline, or a reply over its limit.
    finally:
        os.close(descriptor)


class ControllerProcess:
    """One guest controller call, which runs beside the host as a guest's does.

    ``answer`` runs on the call's own thread and returns its reply, its diagnostics and
    its exit code, which then appear on the call's pipes, so a host that gives up at its
    deadline gives up as it does on a real guest. The call reports itself exited, so that
    host has no process group to kill, and the call still runs to its end. A host that
    gives the call a file for its ``stderr``, as an export does, gets the diagnostics
    there, as from ``subprocess.Popen``.
    """

    def __init__(self, answer, *, stderr=subprocess.PIPE):
        self.returncode = None
        self._done = threading.Event()
        stdout, self._stdout = os.pipe()
        self.stdout = open(stdout, "rb", buffering=0)
        if stderr == subprocess.PIPE:
            read, self._stderr = os.pipe()
            self.stderr = open(read, "rb", buffering=0)
        else:
            self._stderr, self.stderr = stderr, None
        self.thread = threading.Thread(target=self._run, args=(answer,), daemon=True)
        self.thread.start()

    def _run(self, answer):
        reply, diagnostics, code = answer()
        if not isinstance(self._stderr, int):
            # A file is whole before the process is seen to exit, as a real one's is.
            self._stderr.write(diagnostics)
            self._stderr.flush()
        self.returncode = code
        self._done.set()
        if isinstance(self._stderr, int):
            _write_all(self._stderr, diagnostics)
        _write_all(self._stdout, reply)

    def poll(self):
        return self.returncode if self._done.is_set() else 0

    def wait(self, timeout=None):
        self._done.wait(timeout)
        return self.returncode


class SilentProcess:
    """A guest controller call that never writes its reply: its pipes stay open, empty.

    It reports itself exited, so the channel ending the call at its deadline has no
    process group to kill; ``end`` closes the pipes' writing ends.
    """

    returncode = 0

    def __init__(self):
        self._writers = []
        self.stdout, self.stderr = self._stream(), self._stream()

    def _stream(self):
        read, write = os.pipe()
        self._writers.append(write)
        return open(read, "rb", buffering=0)

    def end(self):
        while self._writers:
            os.close(self._writers.pop())

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


LOST = b"Connection to lima-linux closed by remote host"


class BootedGuest(SimulatedGuest):
    """The guest of a booted VM: the controller's runs run, and its channel answers.

    ``controller`` stands in for the ``limactl shell ... sudo`` process the guest-control
    channel starts: the controller's own ``serve`` answers it, and every request it is
    sent is kept in ``requests`` as (operation, payload). Each run's supervisor is the
    controller's ``supervise`` on a thread; each role's process is a ``_RoleProcess``,
    which runs until it is told to ``exit`` or its slice stops (``role_process`` finds it;
    ``spawned`` holds what each was started with). A role's slice has the kernel's
    counters while it runs, systemd calls it active, and a slice stop kills its
    processes and removes it.

    ``lost`` makes the channel fail as a dropped SSH connection does, before the request
    is served; ``lose_reply(operation)`` drops the next such reply after it was served;
    ``silent`` makes the controller never reply, as a wedged guest does;
    ``slice_stop_fails`` makes the guest's settlement fail; a run ID in ``unkillable``
    outlives its slice stop.

    ``host_states`` is what the host keeps of each firm's VM, by its root, whichever
    driver reads it: Lima's power and the VM's packet filter (``HostState``).
    """

    def __init__(self, tree: Path):
        super().__init__(tree)
        self.host_states = defaultdict(HostState)
        self.requests = []
        self.role_processes = {}
        self.supervisors = {}
        self.unkillable = set()
        self.slice_stop_fails = False
        self.lost = False
        self.silent = False
        self.boots = 1
        self._lost_replies = []
        self._silences = []
        self._calls = []
        self._spawned = threading.Condition()
        self._power = threading.RLock()
        # Held over every change to a slice's cgroup files, as the kernel orders them.
        # Re-entrant: stopping a slice ends its processes, which signal the slice.
        self._slices = threading.RLock()

    # ---- the guest-control channel -----------------------------------------------------

    def lose_reply(self, operation):
        """Drop the next reply to ``operation`` after the controller has acted on it."""
        self._lost_replies.append(operation)

    def controller(self, argv, *, stdin, stderr=subprocess.PIPE, **_options):
        raw = stdin.read()
        request = json.loads(raw)
        operation = request["operation"]
        self.requests.append((operation, {k: v for k, v in request.items() if k != "operation"}))
        if self.silent:
            silence = SilentProcess()
            self._silences.append(silence)
            return silence
        lost, reply_lost = self.lost, not self.lost and operation in self._lost_replies
        if reply_lost:
            self._lost_replies.remove(operation)
        if isinstance(request.get("root"), str):
            # The shared trees the host names (files, export) are in the guest's tree.
            request["root"] = str(self.tree / request["root"].lstrip("/"))
            raw = json.dumps(request).encode()

        def answer():
            if lost:
                return b"", LOST, 255
            served = _serve(raw)
            if reply_lost:
                return b"", LOST, 255
            return served

        call = ControllerProcess(answer, stderr=stderr)
        self._calls.append(call.thread)
        return call

    # ---- processes and slices ----------------------------------------------------------

    def run(self, argv, *, check=True, **options):
        argv = [str(item) for item in argv]
        # As root, directly or through the control user's sudo.
        command = argv[2:] if argv[:2] == ["sudo", "-n"] else argv
        unit = command[2] if len(command) == 3 and command[0] == "systemctl" else ""
        if not (unit.startswith("user-") and unit.endswith(".slice")):
            return super().run(argv, check=check, **options)
        uid = int(unit.removeprefix("user-").removesuffix(".slice"))
        if command[1] == "is-active":
            code, output = (0, "active\n") if guest.slice_cgroup(uid).is_dir() else (
                3, "inactive\n")
        elif command[1] == "stop" and self.slice_stop_fails:
            code, output = 1, ""
        elif command[1] == "stop":
            self._stop_slice(uid)
            return super().run(argv, check=check, **options)
        else:
            return super().run(argv, check=check, **options)
        self.commands.append(argv)
        self.environments.append(options.get("env"))
        if check and code:
            raise subprocess.CalledProcessError(code, argv, output)
        return subprocess.CompletedProcess(argv, code, output, output)

    def _stop_slice(self, uid):
        with self._slices:
            with self._spawned:
                processes = dict(self.role_processes)
            survivors = False
            for run_id, process in processes.items():
                if process.uid != uid:
                    continue
                if run_id in self.unkillable:
                    survivors = survivors or not process.exited
                else:
                    process.exit(code=-9)
            if not survivors:
                shutil.rmtree(guest.slice_cgroup(uid), ignore_errors=True)

    def _start_slice(self, uid):
        cgroup = guest.slice_cgroup(uid)
        with self._slices:
            cgroup.mkdir(parents=True, exist_ok=True)
            for name, text in (
                ("cgroup.events", "populated 1\nfrozen 0\n"), ("cpu.stat", "usage_usec 1000\n"),
                ("memory.peak", "1048576\n"), ("memory.events", "oom_kill 0\n"),
            ):
                (cgroup / name).write_text(text)

    def _process_exited(self, uid):
        """The kernel's populated signal falls once the slice's last process is gone."""
        with self._slices:
            with self._spawned:
                live = any(
                    p.uid == uid and not p.exited for p in self.role_processes.values()
                )
            events = guest.slice_cgroup(uid) / "cgroup.events"
            if not live and events.exists():
                events.write_text("populated 0\nfrozen 0\n")

    def spawn(self, argv, **options):
        argv = [str(item) for item in argv]
        self.spawned.append((argv, options))
        if "--supervise" in argv:
            thread = threading.Thread(target=self._supervise, args=(argv[-1],), daemon=True)
            self.supervisors[argv[-1]] = thread
            thread.start()
            return SimpleNamespace(pid=os.getpid())
        uid = int(next(item for item in argv if item.startswith("--uid=")).removeprefix("--uid="))
        process = _RoleProcess(uid, self._process_exited)
        self._start_slice(uid)
        with self._spawned:
            self.role_processes[options["env"]["FIRM_RUN_ID"]] = process
            self._spawned.notify_all()
        return process

    def _supervise(self, run_id):
        try:
            guest.supervise(run_id)
        finally:
            with self._spawned:
                self._spawned.notify_all()

    def supervises(self, pid, run_id):
        """Whether ``pid`` is root's supervisor of ``run_id``: here, this process's thread."""
        return pid == os.getpid() and run_id in self.supervisors

    def role_process(self, run_id, timeout=10):
        """The run's role process, once its supervisor has started it."""
        with self._spawned:
            if not self._spawned.wait_for(lambda: run_id in self.role_processes, timeout):
                raise TimeoutError(f"{run_id} has no role process")
            return self.role_processes[run_id]

    def end_runs(self):
        """Lift every fault, end every role process and wait for its run to be settled."""
        self.unkillable.clear()
        self.slice_stop_fails = self.lost = self.silent = False
        self._lost_replies.clear()
        for silence in self._silences:
            silence.end()
        self._silences.clear()
        for run_id, thread in tuple(self.supervisors.items()):
            # A supervisor either starts its role's process or ends without one.
            with self._spawned:
                self._spawned.wait_for(
                    lambda run_id=run_id, thread=thread: (
                        run_id in self.role_processes or not thread.is_alive()
                    ),
                    10,
                )
            if run_id in self.role_processes:
                self.role_processes[run_id].exit(code=-9)
            thread.join(10)
            if thread.is_alive():
                raise TimeoutError("A run's supervisor did not settle it")
        while self._calls:
            call = self._calls.pop()
            call.join(30)
            if call.is_alive():
                raise TimeoutError("A guest controller call did not end")

    # ---- the machine -------------------------------------------------------------------

    def power_off(self):
        """What losing power does: every process ends, and the next boot is a new one
        with nothing mounted and an empty ``/run``. Two power-offs at once, as a forced
        stop and a failed start's cleanup can be, are one after the other."""
        with self._power:
            self.end_runs()
            self.boots += 1
            self.mounts.clear()
            shutil.rmtree(self.tree / "run")
            _make_tree(self.tree, f"boot-{self.boots}")

    def discard(self):
        """What discarding the VM's disk does: a new guest, with nothing of the old one."""
        self.power_off()
        for entry in tuple(self.tree.iterdir()):
            shutil.rmtree(entry)
        _make_tree(self.tree, f"boot-{self.boots}")
        self.accounts.clear()
        self.mounts.clear()
        self.owned.clear()
        self.role_processes.clear()
        self.supervisors.clear()


@contextmanager
def booted_guest(tree: Path, patch):
    """A ``BootedGuest`` whose tree is ``tree``, installed as the controller's guest.

    Leaving the block ends every run.
    """
    guest_tree(tree, patch)
    machine = BootedGuest(tree)
    patch.setattr(guest, "privileged", machine)
    patch.setattr(guest, "supervisor_identity", machine.supervises)
    try:
        yield machine
    finally:
        machine.end_runs()


class SimulatedNetwork:
    """A VM's packet filter and egress proxy as the host asks them.

    ``live`` is whether its filter process runs (a VM's own filter runs while the VM
    does; ``stop`` ends it), and ``enforced`` whether that filter enforces the boundary.
    The boundary is enforced only when both hold; a filter that does not run cannot be
    asked, and its proxy reads the hosts file when it starts. ``fail`` makes a hosts
    reload unconfirmed; ``calls`` and ``timeouts`` are what was asked of it. The proxy
    listens at ``gateway``:``proxy_port`` on the VM's network.

    The egress switch is the VM's own ``egress.json`` (``paths``, the VM's network files,
    which its driver names), as the real filter starts from and saves it: a running
    filter takes a change at once, a stopped VM's is the next boot's. While the filter
    runs it reports its traffic (``destinations``) and its proxy's requests by role and
    host (``entries``); a filter that does not run has neither, as one that never saved
    any.
    """

    gateway = "192.168.5.2"
    proxy_port = 23456

    def __init__(self, *, live=True):
        self.live = live
        self.enforced = True
        self.fail = None
        self.calls = []
        self.timeouts = []
        self.paths = None
        self.destinations = []
        self.entries = []

    def boundary(self, *, attached=True):
        if not self.live:
            return Boundary.UNREACHABLE
        return Boundary.ENFORCED if self.enforced else Boundary.UNENFORCED

    def ready(self, *, attached=True):
        return self.boundary(attached=attached) is Boundary.ENFORCED

    def proxy_url(self, role_id):
        return f"http://{role_id}@{self.gateway}:{self.proxy_port}"

    def reload_hosts(self, timeout=1.0):
        if not self.live:
            return None
        self.calls.append("hosts")
        self.timeouts.append(timeout)
        if self.fail:
            raise SandboxUnavailable(self.fail)
        return {}

    def saved_egress(self):
        return read_egress(self.paths["egress"])

    def prepare_egress(self, enabled):
        write_egress(self.paths["egress"], enabled)
        return {"egress": enabled, "live": False}

    def set_egress(self, enabled):
        if not self.live:
            raise SandboxUnavailable("Network egress change was not confirmed")
        write_egress(self.paths["egress"], enabled)
        return {"egress": enabled, "saved": True}

    def traffic(self):
        if not self.live:
            raise SandboxUnavailable("Network observation is unavailable")
        return {"live": True, "egress": self.saved_egress(),
                "destinations": list(self.destinations)}

    def egress_summary(self):
        if not self.live:
            raise SandboxUnavailable("Egress summary is unavailable")
        return {"live": True, "entries": list(self.entries), "overflow": 0}

    def stop(self):
        self.live = False


@dataclass
class HostState:
    """What the host keeps of one firm's VM outside any driver of it, as Lima and the
    packet filter keep it: whether the VM runs, and its filter. Every driver of the
    same VM, in this process or in a later one, reads the same."""

    running: bool = False
    network: SimulatedNetwork = field(default_factory=lambda: SimulatedNetwork(live=False))


class SimulatedLinuxVM(LinuxVM):
    """The real Linux VM driver over ``guest``, with Lima and the packet filter simulated.

    Its guest-control channel is the driver's own code, its ``_shell`` reaches the
    guest's recorded commands, and its host-side runtime is prepared as a boot prepares
    it. Lima's part is simulated: ``up``, ``down``, ``force_down`` and ``remove`` change
    ``running`` and the disk (``vm.json`` and the guest's tree), and each is kept in
    ``calls``. Whether the VM runs and its packet filter are the firm's ``HostState``, so
    a driver built later, as a later command builds one, finds the VM as the last left
    it. A firm's VM starts never booted, as a new firm's does.
    """

    def __init__(self, settings, guest_machine: BootedGuest):
        super().__init__(settings, limactl="/usr/bin/false")
        self.guest = guest_machine
        self.host_state = guest_machine.host_states[Path(settings.root)]
        self.network = self.host_state.network
        self.network.paths = locations(self.root, self.socket_root)
        self.popen_factory = guest_machine.controller
        self.calls = []

    @property
    def running(self):
        """Whether Lima has the VM running; its packet filter runs exactly while it does."""
        return self.host_state.running

    @running.setter
    def running(self, value):
        self.host_state.running = value
        self.network.live = value

    def _running(self):
        return self.running

    def _shell(self, *argv, check=True, timeout=None, **_options):
        if self.running:
            result = self.guest.run(list(argv), check=False)
            code, output = result.returncode, result.stdout
        else:
            code, output = 1, "instance is not running"
        if check and code:
            raise CommandError(f"{self.lima} failed ({code}): {output.strip()}")
        return subprocess.CompletedProcess(argv, code, output.encode(), output.encode())

    @lifecycle(exclusive=True)
    def up(self, *, checkpoint=lambda: None):
        private_directory(self.root)
        self.paths.prepare()
        checkpoint()
        self.calls.append("up")
        if not self.record.exists():
            save(self.record, {
                "firm_id": self.settings.firm_id, "generation": uuid.uuid4().hex,
                "subnet": self.subnet, "ready": False,
            })
        self.running = True
        self._rpc("initialize", firm_id=self.settings.firm_id)
        save(self.record, {**self._state(), "ready": True, "network_ready": True})
        return self.status()

    def _power_off(self):
        self.running = False
        self.guest.power_off()

    @lifecycle(exclusive=True)
    def down(self):
        self.paths.verify_runtime()
        self.calls.append("down")
        self._power_off()
        return self.status()

    def force_down(self):
        try:
            self.paths.verify_runtime()
        except SandboxError as exc:  # as the driver's own force_down reads it
            raise SandboxUnavailable("Linux VM emergency shutdown requires attention") from exc
        self.calls.append("force-down")
        self._power_off()
        return self.status()

    @lifecycle(exclusive=True)
    def remove(self):
        self.calls.append("remove")
        self.running = False
        self.guest.discard()
        self.record.unlink(missing_ok=True)
        return {"removed": True}


@dataclass
class SimulatedTunnels:
    """The host's SSH forwards as ``tunnel.Tunnel`` keeps them, with no ssh behind them.

    ``log`` is every (``"start"`` or ``"close"``, name), in order; a name in ``stuck``
    keeps its forward when it is closed.
    """

    log: list = field(default_factory=list)
    stuck: set = field(default_factory=set)

    def tunnel(self, **options):
        return SimulatedTunnel(self, **options)


class SimulatedTunnel:
    """One forward: its record and its control socket, as the real tunnel's are named."""

    def __init__(self, tunnels, *, name, forward, socket_root, root, generation, **_options):
        self.tunnels, self.name, self.forward = tunnels, name, tuple(forward)
        self.generation = generation
        socket_name = name if len(os.fsencode(name)) <= 16 else hashlib.sha256(
            name.encode()
        ).hexdigest()[:16]
        self.socket = Path(socket_root) / f"{socket_name}.sock"
        self.root = Path(root)
        self.record = self.root / f"{name}.json"
        self.options = {"name": name, "forward": self.forward, "root": self.root,
                        "socket_root": socket_root, "generation": generation, **_options}

    def _identity(self):
        return {"generation": self.generation(), "forward": list(self.forward)}

    def start(self):
        self.tunnels.log.append(("start", self.name))
        private_directory(self.root)
        save(self.record, self._identity())
        self.socket.touch()

    def ready(self):
        return (self.record.exists() and read_record(self.record) == self._identity()
                and self.socket.exists())

    def require_ready(self):
        if not self.ready():
            raise SandboxUnavailable(f"{self.name} connection is unavailable; reconnect before use")

    def close(self):
        self.tunnels.log.append(("close", self.name))
        if self.name not in self.tunnels.stuck:
            self.socket.unlink(missing_ok=True)


def simulated_tunnels(patch) -> SimulatedTunnels:
    """The host's SSH forwards simulated for the test: every ``tunnel.Tunnel`` built from
    here on is a ``SimulatedTunnel`` in the returned log."""
    tunnels = SimulatedTunnels()
    patch.setattr(tunnel, "Tunnel", tunnels.tunnel)
    return tunnels


@contextmanager
def simulated_sandbox(root: Path, patch, **config):
    """A real ``Sandbox`` over a booted Linux VM whose guest controller runs here.

    Yields ``(sandbox, guest)``: from ``Sandbox`` down to each run's supervisor this is
    firm_sandbox's own code; only what a VM provides, and the host's SSH forwards
    (``SimulatedTunnel``), are simulated (see ``BootedGuest`` and ``SimulatedLinuxVM``).
    The firm is ``root / "firm"``, its ``config`` passed to ``Config``; the host's short
    VM runtimes are kept under ``root`` too. Leaving the block ends every run.
    """
    patch.setattr(lima_paths, "RUNTIME_PARENT", root / "runtime" / "lima")
    simulated_tunnels(patch)
    with booted_guest(root / "guest", patch) as machine:
        box = Sandbox(
            Config(root / "firm", **config),
            linux_vm_factory=lambda settings: SimulatedLinuxVM(settings, machine),
        )
        box.linux.up()
        yield box, machine
