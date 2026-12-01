"""The Linux guest controller in simulation, for contract tests only.

The root controller (``firm_sandbox.linux_vm_guest``) does every privileged step through
its ``privileged`` object. ``simulation()`` swaps in ``SimulatedPrivileged``, which
records those steps instead of running them, while every pure step runs for real
against a temporary tree. ``local_runner()`` gives a ``FileServer`` the guest's file
steps on a local tree. None of this is installed in the guest.
"""

from __future__ import annotations

import io
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from firm_sandbox import linux_vm_guest as guest


class SimulatedPrivileged(guest.Privileged):
    """Commands are recorded and answered from ``replies``, keyed by an argv prefix.

    Accounts a recorded ``useradd`` creates are visible to later lookups; mounts recorded
    by ``mount.cifs`` or ``mount`` are reported mounted until ``umount``; ownership set
    through ``chown`` is what ``owner`` reports; ``spawn`` hands out ``processes`` in
    turn; the scratch worker runs in this process.
    """

    def __init__(self):
        super().__init__()
        self.environments = []
        # No session is open on a simulated file server.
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
            request["info"], request["deadline"], entire_home=request["entire_home"]
        )

    def wait_for_socket(self, path, deadline):
        pass  # No simulated daemon creates a socket.

    @contextmanager
    def as_user(self, info):
        yield

    def spawn(self, argv, **options):
        self.spawned.append(([str(item) for item in argv], options))
        if self.processes:
            return self.processes.pop(0)
        return SimpleNamespace(pid=4242, wait=lambda: 0, stdout=io.BytesIO(b""))


@contextmanager
def simulation(recorder=None):
    """Run the controller against the module's paths with privileged steps recorded."""
    previous = guest.privileged
    guest.privileged = recorder or SimulatedPrivileged()
    try:
        yield guest.privileged
    finally:
        guest.privileged = previous


def local_runner(root: Path):
    """Run the guest controller's file steps against a local tree, recording commands."""
    recorder = SimulatedPrivileged()  # Accounts persist across calls, as in a guest.

    def run(request: dict) -> list[dict]:
        with simulation(recorder):
            samba, guest.SMB_CONF = guest.SMB_CONF, Path(root) / "smb.conf"
            try:
                return guest.files({**request, "root": str(root)})
            finally:
                guest.SMB_CONF = samba

    return run
