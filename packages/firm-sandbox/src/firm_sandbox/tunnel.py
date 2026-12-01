"""Owner-controlled SSH port forwards between the host and either guest.

The host owns the SSH key and control socket. Guests get a loopback address, not
authority to create tunnels or connect to arbitrary owner services. A tunnel is
bound to one VM generation; a replaced VM cannot inherit a stale forward.

Failures are the sandbox's named errors: a forward that is not up, an ssh command that
fails or does not finish, a record that cannot be read or is malformed, or a runtime
that cannot be vouched for is ``SandboxUnavailable``; a forward, record or control
socket that is not this tunnel's is ``RequestRefused``.
"""

from __future__ import annotations

import hashlib
import os
import socket
import stat
import subprocess
from pathlib import Path

from .commands import CommandError
from .errors import RequestRefused, SandboxError, SandboxUnavailable, failing_as_unavailable
from .guest_control import read_record, save
from .host_paths import private_directory
from .locking import locked


class Tunnel:
    def __init__(
        self, *, name, host, forward, ssh_config, socket_root, root, locks, generation, commands,
        verify,
    ):
        """``root`` holds the tunnel's record; ``locks`` is the firm's lock directory.

        ``ssh_config`` and ``socket_root`` are in the VM's runtime; ``verify`` refuses a
        runtime that may be another firm's before any ssh command goes through it.
        """
        self.name, self.host, self.forward = name, host, tuple(forward)
        self.ssh_config, self.commands, self.generation = ssh_config, commands, generation
        self._verify = verify
        # OpenSSH adds a 17-byte temporary suffix before publishing its socket.
        # Keep lease IDs in the durable record, within Darwin's 104-byte limit here.
        socket_name = name if len(os.fsencode(name)) <= 16 else hashlib.sha256(
            name.encode()
        ).hexdigest()[:16]
        self.socket = Path(socket_root) / f"{socket_name}.sock"
        self.root = Path(root)
        self.locks = Path(locks)
        self.record = self.root / f"{name}.json"

    def _argv(self):
        # Every ssh command this tunnel runs is built here.
        try:
            self._verify()
        except SandboxError as exc:
            raise SandboxUnavailable(f"The VM runtime cannot be vouched for: {exc}") from exc
        return [
            "/usr/bin/ssh",
            "-F",
            str(self.ssh_config),
            "-o",
            f"ControlPath={self.socket}",
            "-o",
            "ServerAliveInterval=5",
            # Lima's SSH forward can stall for twenty seconds under concurrent load
            # while the guest remains alive. Allow thirty seconds before dropping
            # every lease's drive; this still detects a dead guest within half a minute.
            "-o",
            "ServerAliveCountMax=6",
        ]

    def _ssh(self, argv, **options):
        """Run one ssh command; one that fails or does not finish is ``SandboxUnavailable``."""
        try:
            return self.commands.run(argv, **options)
        except (CommandError, OSError, subprocess.SubprocessError) as exc:
            raise SandboxUnavailable(f"The {self.name} tunnel's ssh did not answer: {exc}") from exc

    def _control(self, operation):
        return self._ssh(
            [*self._argv(), "-O", operation, self.host], check=False, timeout=10
        ).returncode == 0

    def _identity(self):
        return {"generation": self.generation(), "forward": list(self.forward)}

    def _matches(self):
        return self.record.exists() and read_record(self.record) == self._identity()

    def _remove_dead_socket(self):
        try:
            before = self.socket.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.getuid():
            raise RequestRefused(f"Unsafe {self.name} control socket")
        if not self.record.exists():
            raise RequestRefused(f"Unrecognized {self.name} control socket")
        read_record(self.record)  # Verify owner-controlled metadata before recovery.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            try:
                probe.connect(str(self.socket))
            except ConnectionRefusedError:
                pass
            except FileNotFoundError:
                return
            else:
                raise RequestRefused(
                    f"{self.name} control socket has a live unrecognized listener"
                )
        after = self.socket.lstat()
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise RequestRefused(f"{self.name} control socket changed during recovery")
        self.socket.unlink()

    def start(self):
        with failing_as_unavailable(f"The {self.name} tunnel did not start"):
            private_directory(self.root)
            with locked(self.locks, self.name):
                if self._control("check"):
                    if not self._matches():
                        raise RequestRefused(
                            f"An existing {self.name} tunnel has a different binding"
                        )
                    return
                self._remove_dead_socket()
                save(self.record, self._identity())
                self._ssh(
                    [
                        *self._argv(),
                        "-o",
                        "ControlMaster=yes",
                        "-o",
                        "ControlPersist=yes",
                        "-o",
                        "ExitOnForwardFailure=yes",
                        "-fN",
                        *self.forward,
                        self.host,
                    ],
                    timeout=30,
                )
                self.require_ready()

    def ready(self):
        """Whether this forward is up and bound as recorded.

        ``SandboxUnavailable`` when the check itself cannot answer (its ssh failed to run
        or did not finish, or its record or the VM's cannot be read or is malformed);
        ``RequestRefused`` for a record that is not the owner's.
        """
        with failing_as_unavailable(f"The {self.name} tunnel could not be checked"):
            return self._matches() and self._control("check")

    def require_ready(self):
        if not self.ready():
            raise SandboxUnavailable(
                f"{self.name} connection is unavailable; reconnect before use"
            )

    def close(self):
        with failing_as_unavailable(f"The {self.name} tunnel did not close"):
            with locked(self.locks, self.name):
                if self._control("check"):
                    if not self._matches():
                        raise RequestRefused(
                            f"Refusing to close a differently bound {self.name} tunnel"
                        )
                    if not self._control("exit"):
                        raise SandboxUnavailable(f"{self.name} tunnel shutdown was not confirmed")
                else:
                    self._remove_dead_socket()


def runtime_tunnel(vm, port: int) -> Tunnel:
    """Forward only the runtime's localhost service into the firm's Linux guest."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid runtime port")
    return Tunnel(
        name="runtime-mcp",
        host="lima-linux",
        forward=("-R", f"127.0.0.1:{port}:127.0.0.1:{port}"),
        ssh_config=vm.ssh_config,
        socket_root=vm.socket_root,
        root=vm.root,
        locks=vm.firm_locks,
        generation=lambda: vm._state()["generation"],
        commands=vm.commands,
        verify=vm.paths.verify_runtime,
    )
