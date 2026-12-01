"""The Mac VM as the test suites stand it in: one stand-in, for every suite.

Test support only, beside ``linux_stand_in`` and for the same reason: no firm uses it,
nothing here is installed in a guest, and it imports no test framework.

Everything above what the Mac itself provides is firm_sandbox's own code:

- ``SimulatedMac`` is the macOS guest under the real guest controller
  (``mac_vm_guest``), installed as the controller's ``privileged`` seam. Each command,
  process, signal, account lookup and machine report the controller asks for is
  answered as a Mac would, from its station accounts and what runs in them: processes,
  launchd services, crontabs, desktops, drives. Every file step runs for real against a
  local tree (``mac_tree``). A station worker is the controller's own
  ``run_station_worker`` on a thread, as its station's account; a station's helper
  answers its own protocol through the relay; the guest-control channel's request is
  answered by the controller's own ``serve``.
- ``SimulatedMacVM`` is the real ``MacVM`` driver, its guest-control channel and every
  station's helper relay included, over a ``SimulatedMac``. Only Lima (the VM's power,
  its disk, the image copy and the controller's install on that disk) and the packet
  filter (``SimulatedNetwork``) are simulated.
- ``simulated_firm`` is a real ``Sandbox`` over both stand-ins, booted as ``up`` boots a
  firm. The host's SSH forwards (``linux_stand_in.SimulatedTunnel``) are the only other
  simulation.

A station's account is simulated in one respect a test can see: its processes in the
Mac's listings carry its uid, 501 + its number, while its home and everything in it
belong to this process's user, whom a station worker runs as. A station's desktop is
its helper and its launchd domain; the desktop's own processes are not listed, so what
the listings show of a station is what a lease started there.

A ``patch`` argument is pytest's ``monkeypatch``: only its ``setattr`` is used, and it
puts every module path and seam back after the test.
"""

from __future__ import annotations

import base64
import hashlib
import io
import itertools
import json
import os
import plistlib
import secrets
import shlex
import shutil
import subprocess
import threading
import traceback
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from firm_sandbox import lima_paths
from firm_sandbox import mac_vm_guest as guest
from firm_sandbox.commands import CommandError
from firm_sandbox.guest_control import lifecycle, save
from firm_sandbox.host_network import locations
from firm_sandbox.host_paths import atomic_write_bytes, private_directory
from firm_sandbox.mac_vm import BOOT_SCRIPT, MacVM
from firm_sandbox.models import Config
from firm_sandbox.sandbox import Sandbox
from tools.test_support.linux_stand_in import (
    ControllerProcess,
    HostState,
    SilentProcess,
    SimulatedLinuxVM,
    SimulatedTunnels,
    booted_guest,
    simulated_tunnels,
)

GIB = 1 << 30
# The guest's own directories and files, as (path in the tree, module attribute).
DIRECTORIES = (
    ("var/db/firm", "STATE"), ("Users", "HOMES"),
    ("var/db/firm-station/passwords", "PASSWORDS"), ("var/log/firm-station", "COMMAND_LOGS"),
)
FILES = (
    ("var/db/firm-station/stations.json", "STATIONS"),
    ("etc/ssh/firm-lease-keys", "LEASE_KEYS"),
    ("Users/firmvm/password", "CONTROL_PASSWORD"),
    ("Users/firmvm/Library/Keychains/login.keychain-db", "CONTROL_KEYCHAIN"),
    ("etc/kcpassword", "KCPASSWORD"),
    ("etc/ssh/sshd_config.d/050-firm-proxy.conf", "PROXY_SSH_CONFIG"),
    ("var/run/firm-station-add-platform.lock", "PLATFORM_INSTALL_LOCK"),
    ("Library/Application Support/Apple/Remote Desktop/RemoteManagement.launchd",
     "REMOTE_MANAGEMENT"),
)
STAFF = 20
STATION_GROUP_ID = 701
STATION_GROUP_UID = "B7B0C7A0-7A1E-4F00-9C4B-F1A5F1A5F1A5"
LSTART = "Mon Sep 15 10:00:00 2026"
SSH_PORT = 60022
LOST = b"Connection to lima-mac closed by remote host"
# Each simulator step of a sweep, by the command that takes it.
SIMULATOR_STEPS = {
    ("/usr/bin/xcrun", "simctl", "shutdown", "all"): "shutdown",
    ("/usr/bin/xcrun", "simctl", "delete", "all"): "default",
    ("/bin/sh", "-c", guest.DELETE_TESTING_SET): "testing",
}
DESKTOP_SERVICES = ("com.apple.Finder", "dev.firm.station-helper")
# What a station helper's window capture holds: a PNG's signature, enough of one here.
CAPTURE = b"\x89PNG\r\n\x1a\n"


def _directory(path: Path, mode=0o755) -> Path:
    """A directory of the stand-in's guest tree, as a Mac has it: no host state."""
    path.mkdir(mode=mode, parents=True, exist_ok=True)
    return path


def _make_tree(root: Path) -> None:
    """The Mac's own directories, and the parents of the files its controller keeps."""
    for relative, _ in DIRECTORIES:
        _directory(root / relative)
    for relative, _ in FILES:
        _directory((root / relative).parent)


def mac_tree(root: Path, patch) -> Path:
    """Point the guest controller's paths into ``root``, a fresh Mac's tree."""
    root = _directory(root).resolve()
    _make_tree(root)
    for relative, attribute in (*DIRECTORIES, *FILES):
        patch.setattr(guest, attribute, root / relative)
    patch.setattr(guest, "DATA_VOLUME", str(root))
    return root


def mac_image(path: Path, stations=1) -> Path:
    """A sealed Mac image at ``path`` with ``stations`` enrolled accounts, as mac-prepare
    leaves one: its record and the stopped base instance it is cloned from."""
    base = path / "lima" / "base"
    keys = path / "lima" / "_config"
    for directory in (path, path / "lima", base, keys):
        private_directory(directory)
    record = {
        "image_id": hashlib.sha256(str(path).encode()).hexdigest()[:32],
        "control_user": "firmvm", "created_with_release": "stand-in",
        **({"enrollment": {"stations": stations}} if stations else {}),
    }
    files = {
        path / "image.json": json.dumps(record).encode(),
        base / "lima.yaml": json.dumps({
            "os": "Darwin", "arch": "aarch64", "vmType": "vz", "images": [],
            "disk": "64GiB", "user": {"name": "firmvm"},
        }).encode(),
        **{base / name: b"" for name in ("disk", "disk.patched", "vz-aux", "vz-hwmodel",
                                          "lima-version")},
        keys / "user": b"control key\n", keys / "user.pub": b"ssh-ed25519 AAAA control\n",
    }
    for file, data in files.items():
        file.write_bytes(data)
        file.chmod(0o600)
    return path


def _account_command(argv):
    """``(uid, command)``: the account ``account_command`` runs ``command`` as, root's
    for a command run directly."""
    if argv[:2] == ["/bin/launchctl", "asuser"]:
        return int(argv[2]), argv[8:]
    return 0, argv


# ---- the processes a Mac runs for the controller ---------------------------------------


class _Process:
    """A process this stand-in runs on a thread: an exit status, and no group to signal.

    A thread cannot be killed: ``kill`` gives the process its status at once, and the
    thread runs to its own end, writing to pipes nobody reads any more.
    """

    def __init__(self, machine):
        self.pid = machine.new_pid()
        self.returncode = None
        self._done = threading.Event()
        machine.started[self.pid] = self

    def exit(self, code):
        if self.returncode is None:
            self.returncode = code
        self._done.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired("simulated", timeout)
        return self.returncode

    def kill(self):
        self.exit(-9)

    terminate = kill


def _read_all(descriptor):
    chunks = []
    while chunk := os.read(descriptor, 65536):
        chunks.append(chunk)
    os.close(descriptor)
    return b"".join(chunks)


class _Worker(_Process):
    """A station worker: the controller's ``run_station_worker`` on a thread, as its
    station's account, which in this stand-in is this process's user."""

    def __init__(self, machine):
        super().__init__(machine)
        request, self._request = os.pipe()
        self._reply, reply = os.pipe()
        self.stdin = open(self._request, "wb", buffering=0)
        self.stdout = open(self._reply, "rb", buffering=0)
        threading.Thread(target=self._run, args=(machine, request, reply), daemon=True).start()

    def _run(self, machine, request, reply):
        data = _read_all(request)
        if not data:
            # Its supervisor closed the request unwritten (it killed the worker at its
            # deadline, or was stopped first): a real worker reads no request and exits
            # non-zero without a reply.
            os.close(reply)
            self.exit(1)
            return
        raw = json.loads(data)
        # Started with the station's credentials, the worker is that account.
        raw["info"].update(uid=os.getuid(), gid=os.getgid(), groups=os.getgroups())
        machine.worker.station = raw["info"]["station"]
        replies = open(reply, "wb", buffering=0)
        try:
            guest.run_station_worker(io.BytesIO(json.dumps(raw).encode()), replies)
        except BrokenPipeError:
            pass  # Its supervisor stopped reading: the worker was killed at its deadline.
        finally:
            self.exit(0)
            replies.close()


class _Terminal(_Process):
    """A command on the pseudo-terminal it was started on: it prompts for each password
    it takes, reads each answer, then says what it did and exits."""

    def __init__(self, machine, command, options):
        super().__init__(machine)
        terminal = os.dup(options["stdin"])
        uid = options.get("user", 0)
        threading.Thread(
            target=self._run, args=(machine, uid, command, terminal), daemon=True,
        ).start()

    def _run(self, machine, uid, command, terminal):
        code = -9
        try:
            account, command = _account_command(command)
            answers = []
            for _ in range(machine.prompts(command)):
                os.write(terminal, b"Password:")
                line = b""
                while not line.endswith(b"\n"):
                    chunk = os.read(terminal, 1024)
                    if not chunk:
                        raise EOFError
                    line += chunk
                answers.append(line.rstrip(b"\r\n").decode())
            code, said = machine.with_passwords(account or uid, command, answers)
            os.write(terminal, said.encode())
        except (OSError, EOFError):
            pass  # Its caller closed the terminal: the command was cut off.
        finally:
            os.close(terminal)
            self.exit(code)


class _ControlChild(_Process):
    """A child the controller runs as the control account and talks to over its pipes."""

    def __init__(self, machine, command):
        super().__init__(machine)
        self._machine, self._command, self._output = machine, command, b""

    def communicate(self, input=None, timeout=None):
        if self.returncode is None:
            code, self._output = self._machine.control(self._command, input)
            self.exit(code)
        return self._output, None


class _Command(_Process):
    """A command run as a station's account, its output in the file it was given.

    One the stand-in holds (``None`` for its status) outlasts any wait for it, which
    says so at once rather than after the wait's time has passed, until it is killed.
    """

    def __init__(self, machine, uid, command, options):
        super().__init__(machine)
        code, said = machine.station_command(uid, command)
        self._held = code is None
        if not self._held:
            options["stdout"].write(said.encode())
            self.exit(code)

    def wait(self, timeout=None):
        if self._held and self.returncode is None and timeout is not None:
            raise subprocess.TimeoutExpired("simulated", timeout)
        return super().wait(timeout)


class _Relay(_Process):
    """The helper relay a host's ssh reaches a station's desktop through: it says it is
    connected, then carries each request to the helper and its reply back.

    With no desktop to reach, it says why on stderr and exits, as the relay does when its
    socket is not there.
    """

    def __init__(self, machine, desktop, options):
        super().__init__(machine)
        request, self._request = os.pipe()
        self._reply, reply = os.pipe()
        self.stdin = open(self._request, "wb", buffering=0)
        self.stdout = open(self._reply, "rb", buffering=0)
        errors = options.get("stderr")
        threading.Thread(
            target=self._run, args=(desktop, request, reply, errors), daemon=True,
        ).start()

    def _run(self, desktop, request, reply, errors):
        replies = open(reply, "wb", buffering=0)
        code = 0
        try:
            if desktop is None or not desktop.reachable:
                if errors is not None:
                    errors.write(b"ConnectionRefusedError: [Errno 61] Connection refused\n")
                    errors.flush()
                code = 1
                return
            replies.write(b'{"relay":"connected"}\n')
            with open(request, "rb") as requests:
                for line in requests:
                    replies.write(json.dumps(desktop.answer(json.loads(line))).encode() + b"\n")
        except BrokenPipeError:
            pass  # The host stopped reading.
        finally:
            self.exit(code)
            replies.close()


class Desktop:
    """A station's logged-in desktop and the station helper running in it.

    ``state`` is what the helper's status says beside its session; ``apps`` the
    applications it tracks for its lease, which a release closes; ``binding`` the lease
    it is bound to. A window capture is ``CAPTURE``, a PNG as the helper encodes one.
    ``reachable`` False makes the relay fail to reach it; an operation in ``refusals`` is
    answered with that ``(code, message)``. ``requests`` is every operation it was asked.
    """

    def __init__(self, uid):
        self.uid = uid
        self.state = {"ready": True, "clean": True, "environment": "vm-session"}
        self.apps = []
        self.binding = None
        self.reachable = True
        self.refusals = {}
        self.requests = []

    def status(self):
        return {
            "missing": [], **self.state, "lease_bound": self.binding is not None,
            "session": {"uid": self.uid, "gui_uid": self.uid, "console_uid": guest.CONTROL_UID,
                        "login_done": True, "screen_locked": False},
        }

    def answer(self, request):
        operation = request["op"]
        self.requests.append(operation)
        if operation in self.refusals:
            code, message = self.refusals[operation]
            return {"id": request["id"], "ok": False,
                    "error": {"code": code, "message": message}}
        if operation == "status":
            result = self.status()
        elif operation == "bind_lease":
            self.binding = {key: request[key] for key in ("firm_id", "role_id", "lease_id")}
            result = {"lease_bound": True}
        elif operation == "list_apps":
            result = {"apps": list(self.apps)}
        elif operation == "release":
            self.apps.clear()
            self.binding = None
            result = {"clean": True}
        elif operation == "launch_app":
            self.apps.append({"path": request.get("path"), "pid": 4300 + len(self.apps)})
            result = {"pid": self.apps[-1]["pid"]}
        elif operation == "capture_window":
            result = {"png_base64": base64.b64encode(CAPTURE).decode(),
                      "pid": request.get("pid"), "window_id": request.get("window_id")}
        else:
            result = {}
        return {"id": request["id"], "ok": True, "result": result}


# ---- the Mac ------------------------------------------------------------------------------


class SimulatedMac(guest.Privileged):
    """The Mac under the guest controller: its privileged steps answered as a Mac would.

    ``stations`` accounts are enrolled, as the image it was cloned from holds them: each
    with its password, an empty home and its desktop settings left awake. A station's
    desktop is logged in when something logs it in (the controller's login over Screen
    Sharing) and ends with a reset or a power-off.

    What a lease leaves behind is put there with ``work`` (a process), ``sign_in`` (its
    holder's SSH session), ``agent`` (a LaunchAgent), ``service`` (a launchd service),
    ``crontabs`` and ``litter`` (files in the home). ``unkillable`` pids refuse their
    signal; ``stuck_mounts`` stay mounted; ``refused_mounts`` fail to mount;
    ``simulators`` gives a sweep's simulator step ``(status, said)``, a status of
    ``None`` hanging until the step is killed. ``disk`` is the data volume's size and
    use, ``None`` when it cannot be read. ``desktops`` are the logged-in stations' and
    ``mounts`` the drives mounted.

    The guest-control channel (``channel``): every request is kept in ``requests`` as
    (operation, payload). ``lost`` makes it fail as a dropped SSH connection does, before
    the request is served, and an operation in ``unreachable`` likewise;
    ``lose_reply(operation)`` drops the next such reply after it was served; ``silent``
    makes the controller never reply.
    """

    def __init__(self, tree: Path, stations=1):
        super().__init__()
        self.tree = tree
        self.enrolled = stations
        self.commands = []
        self.requests = []
        self.clock_steps = []
        self.started = {}
        self.unreachable = set()
        self.lost = self.silent = False
        self.boots = 1
        self.installed = {}
        # What the host keeps of each firm's Mac VM, by its root (``HostState``).
        self.host_states = defaultdict(HostState)
        self.worker = threading.local()
        self._lost_replies, self._silences, self._calls = [], [], []
        self._pids = itertools.count(1000)
        self._state = threading.RLock()
        self._fresh()

    def _fresh(self):
        """A Mac as its image leaves it: the control account, the enrolled stations."""
        self.accounts, self.passwords, self.owned = {}, {}, {}
        self.processes, self.unkillable, self.services, self.crontabs = {}, set(), {}, {}
        self.mounts, self.stuck_mounts, self.refused_mounts = set(), set(), set()
        self.desktops, self.simulators = {}, {}
        self.idle, self.screen_lock = {}, {}
        self.power = {"displaysleep": 0, "sleep": 0, "disksleep": 0}
        self.relock = False
        self.disk = {"total_bytes": 100 * GIB, "used_bytes": 40 * GIB}
        control = _directory(self.tree / "Users" / guest.CONTROL_USER)
        self._enroll(guest.CONTROL_USER, guest.CONTROL_UID, control)
        self.owned[self._secret(guest.CONTROL_PASSWORD, guest.CONTROL_USER)] = guest.CONTROL_UID
        for number in range(1, self.enrolled + 1):
            user = f"firmstation{number}"
            home = self.tree / "Users" / user
            _directory(home / "Library" / "LaunchAgents", 0o700)
            _directory(self.temporary(number), 0o700)
            self._enroll(user, 501 + number, home)
            self._secret(guest.PASSWORDS / user, user)
            # Enrollment leaves each desktop awake; a boot restates it.
            self.idle[501 + number] = 0
            self.screen_lock[501 + number] = "screenLock is off"
        if self.enrolled:
            guest.STATIONS.write_text(json.dumps({"stations": self.enrolled}))

    def _enroll(self, user, uid, home):
        self.accounts[user] = SimpleNamespace(pw_name=user, pw_uid=uid, pw_gid=STAFF,
                                              pw_dir=str(home))

    def _secret(self, path, user):
        """The account's password, as the directory takes it and its root-only file holds it."""
        self.passwords[user] = secrets.token_hex(24)
        path.write_text(self.passwords[user] + "\n")
        path.chmod(0o600)
        return path.stat().st_ino

    def new_pid(self):
        return next(self._pids)

    def temporary(self, station):
        """The station's own temporary directory, as Darwin names it for the account."""
        return self.tree / "private" / "var" / "folders" / f"firmstation{station}" / "T"

    def home(self, station):
        return self.tree / "Users" / f"firmstation{station}"

    # ---- what a lease leaves on a station ----------------------------------------------

    def work(self, station, command="/opt/homebrew/bin/node"):
        """A process the station's lease started; its pid."""
        pid = self.new_pid()
        self.processes[pid] = SimpleNamespace(uid=501 + station, start=LSTART, command=command)
        return pid

    def sign_in(self, station):
        """The lease holder's SSH session on the station; its pid."""
        return self.work(station, "/usr/sbin/sshd-session")

    def agent(self, station, name="dev.lease.agent.plist"):
        path = self.home(station) / "Library" / "LaunchAgents" / name
        path.write_text("<plist/>")
        return path

    def service(self, station, label="dev.lease.service", *, domain="user"):
        target = f"{domain}/{501 + station}/{label}"
        self.services[target] = None
        return target

    def litter(self, station, relative, data=b"x"):
        path = self.home(station) / relative
        _directory(path.parent, 0o700)
        path.write_bytes(data)
        return path

    def log_in(self, station):
        """The station's desktop, logged in: its helper and its launchd domain."""
        uid = 501 + station
        self.desktops[station] = Desktop(uid)
        for label in DESKTOP_SERVICES:
            self.services[f"gui/{uid}/{label}"] = None
        return self.desktops[station]

    def _log_out(self, station):
        uid = 501 + station
        self.desktops.pop(station, None)
        for target in [target for target in self.services if target.startswith(f"gui/{uid}/")]:
            del self.services[target]

    # ---- the privileged seam -----------------------------------------------------------

    def run(self, argv, *, input=None, capture_output=False, text=False, check=False,
            timeout=None, env=None, **_options):
        argv = [str(item) for item in argv]
        self.commands.append(argv)
        with self._state:
            code, stdout, stderr = self.answer(*_account_command(argv))
        if text:
            stdout = stdout.decode() if isinstance(stdout, bytes) else stdout
        else:
            stdout, stderr = (
                stdout if isinstance(stdout, bytes) else stdout.encode(), stderr.encode(),
            )
        if check and code:
            raise subprocess.CalledProcessError(code, argv, stdout, stderr)
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    def start(self, argv, **options):
        argv = [str(item) for item in argv]
        self.commands.append(argv)
        if argv[-1] == guest.STATION_WORKER:
            return _Worker(self)
        if argv[2:4] == ["-c", guest.ON_TERMINAL]:
            return _Terminal(self, argv[4:], options)
        uid, command = _account_command(argv)
        if uid == guest.CONTROL_UID:
            return _ControlChild(self, command)
        return _Command(self, uid, command, options)

    def signal(self, pid, number):
        with self._state:
            if pid in self.started:
                self.started[pid].kill()
            elif pid not in self.processes:
                raise ProcessLookupError(pid)
            elif pid in self.unkillable:
                raise PermissionError(1, "Operation not permitted")
            else:
                del self.processes[pid]
                for target, service in self.services.items():
                    if service == pid:
                        self.services[target] = None

    def signal_group(self, pgid, number):
        if pgid not in self.started:
            raise ProcessLookupError(pgid)
        self.started[pgid].kill()

    def account(self, name):
        return self.accounts[name]

    def group(self, name):
        if name != guest.STATION_GROUP:
            raise KeyError(name)
        return SimpleNamespace(gr_name=name, gr_gid=STATION_GROUP_ID)

    def memberships(self, name, gid):
        return [gid] if name == guest.CONTROL_USER else [gid, STATION_GROUP_ID]

    def owner(self, fd):
        # Everything the controller checks is root's, unless the Mac says otherwise.
        return self.owned.get(os.fstat(fd).st_ino, 0)

    def confstr(self, name):
        # Asked only by a station worker, for its own account's directory.
        return str(self.temporary(self.worker.station))

    def set_clock(self, seconds):
        # The stand-in shares the test's own clock, which no test may step.
        self.clock_steps.append(seconds)

    def volume(self, path):
        if self.disk is None:
            raise OSError(5, "Input/output error")
        block, total = 4096, self.disk["total_bytes"]
        return SimpleNamespace(f_frsize=block, f_blocks=total // block,
                               f_bfree=(total - self.disk["used_bytes"]) // block)

    # ---- commands ------------------------------------------------------------------------

    def answer(self, uid, command):
        """``(status, stdout, stderr)`` of ``command`` run as ``uid``."""
        c = tuple(command)
        user = next((a.pw_name for a in self.accounts.values() if a.pw_uid == uid), None)
        if c[:2] == ("/usr/sbin/sysctl", "-n"):
            values = {
                "kern.boottime": f"{{ sec = {1758000000 + self.boots}, usec = 0 }}",
                "hw.memsize": str(16 * GIB), "hw.ncpu": "4",
                "kern.memorystatus_level": "50", "kern.memorystatus_vm_pressure_level": "1",
            }
            return (0, values[c[2]] + "\n", "") if c[2] in values else (1, "", "unknown oid")
        if c == ("/usr/bin/vm_stat",):
            return 0, ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
                       "Pages occupied by compressor:            100.\nSwapouts:     0.\n"), ""
        if c[:1] == (guest.NETWORKSETUP,):
            if c[1:] == ("-listallnetworkservices",):
                return 0, ("An asterisk (*) denotes that a network service is disabled.\n"
                           "Ethernet\n"), ""
            return 0, "", ""
        if c == (guest.SSHD, "-t"):
            return 0, "", ""
        if c[:2] == ("/bin/ps", "-axo"):
            return 0, "".join(f"{p.uid} {pid} {p.start} {p.command}\n"
                              for pid, p in self.processes.items()), ""
        if c[:3] == ("/bin/ps", "-o", "ppid="):
            return (0, "1\n", "") if int(c[-1]) in self.processes else (1, "", "")
        if c[:3] == ("/bin/ps", "-o", "comm="):
            process = self.processes.get(int(c[-1]))
            return (0, process.command + "\n", "") if process else (1, "", "")
        if c[:2] == ("/bin/launchctl", "print"):
            return self._domain(c[2])
        if c == ("/bin/launchctl", "print-disabled", "system"):
            return 0, 'disabled services = {\n\t"com.apple.screensharing" => enabled\n}\n', ""
        if c[:2] == ("/bin/launchctl", "procinfo"):
            return 0, f"(pid {c[2]} is not managed by launchd)\n", ""
        if c[:2] == ("/bin/launchctl", "bootout"):
            return self._bootout(c[2])
        if c[:2] == ("/usr/bin/crontab", "-u"):
            if c[3] == "-r":
                self.crontabs.pop(c[2], None)
                return 0, "", ""
            text = self.crontabs.get(c[2], "")
            return (0, text, "") if text else (1, "", f"crontab: no crontab for {c[2]}\n")
        if c == ("/usr/bin/xcode-select", "-p"):
            return 2, "", "xcode-select: error: unable to get active developer directory\n"
        if c[:2] == ("/usr/bin/pmset", "-a"):
            self.power.update({c[i]: int(c[i + 1]) for i in range(2, len(c), 2)})
            return 0, "", ""
        if c == ("/usr/bin/pmset", "-g"):
            return 0, "Currently in use:\n" + "".join(
                f" {name:<20} {value}\n" for name, value in self.power.items()), ""
        if c[:2] == ("/usr/bin/defaults", "delete") and c[3] == "autoLoginUserScreenLocked":
            self.relock = False
            return 0, "", ""
        if c[:3] == ("/usr/bin/defaults", "read", guest.LOGINWINDOW_PREFERENCES):
            if c[3] == "autoLoginUserScreenLocked" and self.relock:
                return 0, "1\n", ""
            return 1, "", "The domain/default pair does not exist\n"
        if c[:5] == ("/usr/bin/defaults", "-currentHost", "write", "com.apple.screensaver",
                     "idleTime"):
            self.idle[uid] = int(c[-1])
            return 0, "", ""
        if c == ("/usr/bin/defaults", "-currentHost", "read", "com.apple.screensaver",
                 "idleTime"):
            if self.idle.get(uid) is None:
                return 1, "", "The domain/default pair does not exist\n"
            return 0, f"{self.idle[uid]}\n", ""
        if c == ("/usr/bin/defaults", "read", "com.apple.screensaver", "askForPassword"):
            return 1, "", "The domain/default pair does not exist\n"
        if c == ("/usr/sbin/sysadminctl", "-screenLock", "status"):
            lock = self.screen_lock.get(uid, "screenLock delay is immediate")
            return 0, "", f"2026-09-15 10:00:00.000 sysadminctl[123:456] {lock}\n"
        if c[:2] == ("/usr/bin/security", "lock-keychain"):
            return 0, "", ""
        if c == ("/usr/bin/dscl", "-plist", ".", "-read",
                 "/Groups/com.apple.access_screensharing"):
            return 0, plistlib.dumps(
                {"dsAttrTypeStandard:NestedGroups": [STATION_GROUP_UID]}), ""
        if c == ("/usr/bin/dscl", ".", "-read", "/Groups/firmstations", "GeneratedUID"):
            return 0, f"GeneratedUID: {STATION_GROUP_UID}\n", ""
        if c[:1] == ("/usr/sbin/lsof",):
            return 0, "COMMAND PID USER   FD   TYPE\nlaunchd   1 root   3u  IPv6\n", ""
        return 127, "", f"not simulated for {user or uid}: {shlex.join(command)}\n"

    def _domain(self, domain):
        kind, _, uid = domain.partition("/")
        if kind == "gui" and int(uid) - 501 not in self.desktops:
            return 113, "", f"Could not find domain for user gui: {uid}\n"
        rows = [f"\t\t{pid or 0} - \t{target.removeprefix(domain + '/')}"
                for target, pid in self.services.items() if target.startswith(domain + "/")]
        return 0, "\n".join([domain + " = {", "\tservices = {", *rows, "\t}", "}"]) + "\n", ""

    def _bootout(self, target):
        if target.startswith("gui/") and target.count("/") == 1:
            self._log_out(int(target.removeprefix("gui/")) - 501)
            return 0, "", ""
        pid = self.services.pop(target, None)
        self.processes.pop(pid, None)
        return 0, "", ""

    def prompts(self, command):
        """How many passwords ``command`` asks for on its terminal."""
        return 2 if command[1:3] == ["-newPassword", "-"] else 1

    def with_passwords(self, uid, command, answers):
        """``(status, said)`` of a command that took ``answers`` at its prompts."""
        c = tuple(command)
        user = next((a.pw_name for a in self.accounts.values() if a.pw_uid == uid), None)
        with self._state:
            if c[:3] == ("/usr/bin/dscl", ".", "-authonly"):
                if self.passwords.get(c[3]) == answers[0]:
                    return 0, ""
                return 1, "Authentication for node /Local/Default failed. (-14090, eDSAuthFailed)\n"
            if c[:2] == ("/usr/sbin/sysadminctl", "-newPassword"):
                old, new = answers
                if self.passwords.get(user) != old:
                    return 1, "Operation is not permitted without secure token unlock.\n"
                self.passwords[user] = new
                return 0, ""
            if c[:3] == ("/usr/sbin/sysadminctl", "-screenLock", "off"):
                if self.passwords.get(user) != answers[0]:
                    return 1, "Authentication failed\n"
                self.screen_lock[uid] = "screenLock is off"
                return 0, ""
            if c[:2] == ("/usr/bin/security", "unlock-keychain"):
                return 0, ""
            if c[:1] == ("/sbin/mount_smbfs",):
                if c[2] in self.refused_mounts:
                    return 64, "mount_smbfs: server rejected the connection: Authentication error\n"
                self.mounts.add(c[2])
                return 0, ""
        return 127, f"not simulated: {shlex.join(command)}\n"

    def station_command(self, uid, command):
        """``(status, said)`` of a bounded command run as a station's account."""
        c = tuple(command)
        with self._state:
            if c in SIMULATOR_STEPS:
                return self.simulators.get(SIMULATOR_STEPS[c], (0, ""))
            if c[:2] == ("/sbin/umount", "-f"):
                if c[2] not in self.stuck_mounts:
                    self.mounts.discard(c[2])
                return 0, ""
        return 127, f"not simulated: {shlex.join(command)}\n"

    def control(self, command, data):
        """``(status, stdout)`` of a child run as the control account."""
        with self._state:
            if command[:3] == [guest.SESSION_PYTHON, "-I", "-c"]:
                # The login probe: Screen Sharing logs the account in with its password.
                login = json.loads(data)
                user = login["username"]
                authenticated = self.passwords.get(user) == login["password"]
                if authenticated:
                    self.log_in(int(user.removeprefix("firmstation")))
                return 0, json.dumps({"authenticated": authenticated}).encode() + b"\n"
            if command[2:3] == [guest.RELAY] and command[-1] == "--status":
                desktop = self.desktops.get(int(command[3]))
                if desktop is None or not desktop.reachable:
                    return 1, b""
                return 0, json.dumps({"id": 1, "ok": True, "result": desktop.status()}).encode()
        return 127, b""

    # ---- the guest-control channel --------------------------------------------------------

    def lose_reply(self, operation):
        """Drop the next reply to ``operation`` after the controller has acted on it."""
        self._lost_replies.append(operation)

    def _rooted(self, value):
        """``value`` with each path in the tree named as the Mac names it, from its root:
        the tree is the Mac's ``/``."""
        if isinstance(value, dict):
            return {key: self._rooted(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._rooted(item) for item in value]
        if isinstance(value, str) and value.startswith(str(self.tree) + "/"):
            return value.removeprefix(str(self.tree))
        return value

    def channel(self, argv, **options):
        """What the host's ``limactl shell ... sudo`` or ``ssh`` into this Mac starts."""
        if argv[0] == "/usr/bin/ssh":
            station = int(shlex.split(argv[-1])[-1])
            return _Relay(self, self.desktops.get(station), options)
        raw = options["stdin"].read()
        request = json.loads(raw)
        operation = request["operation"]
        self.requests.append((operation, {k: v for k, v in request.items() if k != "operation"}))
        if self.silent:
            silence = SilentProcess()
            self._silences.append(silence)
            return silence
        lost = self.lost or operation in self.unreachable
        reply_lost = not lost and operation in self._lost_replies
        if reply_lost:
            self._lost_replies.remove(operation)

        def answer():
            if lost:
                return b"", LOST, 255
            replies = io.BytesIO()
            try:
                guest.serve(io.BytesIO(raw), replies)
            except Exception:  # noqa: BLE001 - the process exits with what it raised
                # As Python ends the controller's process: its traceback on stderr, status 1.
                return replies.getvalue(), traceback.format_exc().encode(), 1
            if reply_lost:
                return b"", LOST, 255
            return json.dumps(self._rooted(json.loads(replies.getvalue()))).encode(), b"", 0

        call = ControllerProcess(answer)
        self._calls.append(call.thread)
        return call

    def end(self):
        """Lift every fault and wait for every controller call to end."""
        self.lost = self.silent = False
        self.unreachable.clear()
        self._lost_replies.clear()
        for silence in self._silences:
            silence.end()
        self._silences.clear()
        while self._calls:
            call = self._calls.pop()
            call.join(30)
            if call.is_alive():
                raise TimeoutError("A Mac guest controller call did not end")

    # ---- the machine -------------------------------------------------------------------

    def power_off(self):
        """What losing power does: every process and desktop ends, every drive unmounts,
        and the next boot is a new one."""
        self.end()
        self.boots += 1
        for station in tuple(self.desktops):
            self._log_out(station)
        self.processes.clear()
        self.mounts.clear()

    def discard(self):
        """What discarding the VM's disk does: the image's Mac again, nothing of this one."""
        self.power_off()
        self.installed.clear()
        for entry in tuple(self.tree.iterdir()):
            shutil.rmtree(entry)
        _make_tree(self.tree)
        self._fresh()


@contextmanager
def booted_mac(tree: Path, patch, *, stations=1):
    """A ``SimulatedMac`` whose tree is ``tree``, installed as the controller's Mac.

    Leaving the block ends every controller call.
    """
    tree = mac_tree(tree, patch)
    machine = SimulatedMac(tree, stations)
    patch.setattr(guest, "privileged", machine)
    # A mount is the kernel's: a drive is mounted when the Mac mounted it.
    patch.setattr(guest, "drive_mounted_at", lambda info, home: info["drive"] in machine.mounts)
    try:
        yield machine
    finally:
        machine.end()


# ---- the host side ----------------------------------------------------------------------


class SimulatedLima:
    """Lima's command as the Mac driver runs it on an image: its listing of the stopped
    base instance, and the clone of each of its files."""

    def __init__(self, env):
        self.env = env
        self.calls = []

    def run(self, argv, *, check=True, timeout=None, env=None, **_options):
        argv = [str(item) for item in argv]
        self.calls.append(argv)
        if argv[:2] == ["/bin/cp", "-c"]:
            shutil.copyfile(argv[2], argv[3])
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if argv[1:4] == ["list", "--json", "base"]:
            listing = json.dumps({"name": "base", "status": "Stopped"}).encode()
            return subprocess.CompletedProcess(argv, 0, listing + b"\n", b"")
        raise CommandError(f"{argv[0]} failed (127): not simulated")


class SimulatedMacVM(MacVM):
    """The real Mac VM driver over ``machine``, with Lima and the packet filter simulated.

    Its guest-control channel and its stations' helper relays are the driver's own code
    and reach ``machine``. Lima's part is simulated: the clone copies the image as Lima's
    files would be, ``up`` boots the clone and records its SSH port as Lima does,
    ``down``, ``force_down`` and ``remove`` change ``running`` and the disk, and the
    controller and boot script are installed by putting their bytes on the guest's disk
    (``machine.installed``). Each is kept in ``calls``. Whether the VM runs and its
    packet filter are the firm's ``HostState``, which a driver built later finds as the
    last left it. A firm's VM starts never booted.
    """

    def __init__(self, settings, image, machine: SimulatedMac):
        host_state = machine.host_states[Path(settings.root)]
        super().__init__(
            settings, image, network=host_state.network,
            popen_factory=machine.channel, limactl="/usr/bin/false",
        )
        self.commands = SimulatedLima(self.commands.env)
        self.guest = machine
        self.host_state = host_state
        self.network.paths = locations(self.root, self.socket_root)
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

    def _controller_intact(self, files):
        return self.running and all(
            self.guest.installed.get(path) == content for path, content in files.items()
        )

    def _install_controller(self):
        files, digest = self._controller_source()
        if self.controller_installed():
            return
        self.calls.append("install-controller")
        self.guest.installed.update(files)
        save(self.record, {**self._state(), "controller_digest": digest})

    def _boot_script_intact(self, content):
        return self.running and self.guest.installed.get(BOOT_SCRIPT) == content

    def _ensure_boot_script(self):
        content = self._boot_script_source()
        if not self._boot_script_intact(content):
            self.calls.append("install-boot-script")
            self.guest.installed[BOOT_SCRIPT] = content

    @lifecycle(exclusive=True)
    def up(self, *, checkpoint=lambda: None):
        checkpoint()
        private_directory(self.root)
        self.paths.prepare()
        if not self.record.exists():
            self._clone(self.image)
            self.paths.synchronize()
        self._validate_config()
        self.calls.append("up")
        if not self.running:
            checkpoint()
            self.running = True
            try:
                private_directory(self.paths.instance)
                atomic_write_bytes(self.paths.ssh_config,
                                   f"Host lima-mac\n  Port {SSH_PORT}\n".encode())
                checkpoint()
            except BaseException:
                self._power_off()
                raise
        return self._ready_guest()

    def _power_off(self):
        self.running = False
        self.guest.power_off()
        self.paths.ssh_config.unlink(missing_ok=True)

    @lifecycle(exclusive=True)
    def down(self):
        self.paths.verify_runtime()
        self.calls.append("down")
        self._power_off()
        return {"running": False}

    def force_down(self):
        self.paths.verify_runtime()
        self.calls.append("force-down")
        self._power_off()
        return {"running": False}

    @lifecycle(exclusive=True)
    def remove(self):
        self.calls.append("remove")
        self._power_off()
        self.guest.discard()
        for directory in (self.paths.instance, self.instance):
            if directory.is_symlink():
                directory.unlink()
            elif directory.exists():
                shutil.rmtree(directory)
        self.record.unlink(missing_ok=True)
        return {"removed": True}


@dataclass
class SimulatedFirm:
    """A booted firm: its ``box``, the Linux guest, the Mac and the host's forwards."""

    box: Sandbox
    linux: object
    mac: SimulatedMac
    tunnels: SimulatedTunnels


@contextmanager
def simulated_firm(root: Path, patch, *, stations=1, boot=True, **config):
    """A real ``Sandbox`` over a Linux VM and a Mac whose guest controllers run here.

    The firm is ``root / "firm"``, configured with ``config`` and a Mac image of
    ``stations`` enrolled accounts; ``boot`` starts it with ``Sandbox.up``. From
    ``Sandbox`` down to each guest controller this is firm_sandbox's own code; only what
    a VM provides, and the host's SSH forwards, are simulated. Leaving the block ends
    every run and every controller call.
    """
    patch.setattr(lima_paths, "RUNTIME_PARENT", root / "runtime" / "lima")
    tunnels = simulated_tunnels(patch)
    image = mac_image(root / "image", stations)
    with (
        booted_guest(root / "guest", patch) as linux,
        booted_mac(root / "mac-guest", patch, stations=stations) as mac,
    ):
        box = Sandbox(
            Config(root / "firm", mac_image=str(image), **config),
            linux_vm_factory=lambda settings: SimulatedLinuxVM(settings, linux),
            mac_vm_factory=lambda settings, image: SimulatedMacVM(settings, image, mac),
        )
        if boot:
            box.up()
        yield SimulatedFirm(box, linux, mac, tunnels)
