"""What both guest VMs share on the host: owner-only records, lifecycle locks, the files
a root-owned guest controller is installed as, and the one-request control channel to it."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import select
import shlex
import signal
import subprocess
import tempfile
import time
from functools import wraps
from pathlib import Path, PurePosixPath

from . import guest_results, strict_json
from .errors import RequestRefused, SandboxUnavailable
from .host_network import Boundary
from .host_paths import atomic_write_json, read_private_json
from .locking import lifecycle_locked
from .strict_json import json_value, text

MAX_FILE = 8 * 1024 * 1024
MAX_REPLY = 24 * 1024 * 1024
# The in-flight re-check exists for one event: the filter detaching part-way through a
# call. That is rare and not time-critical to the second, so five seconds bounds the guest's
# exposure well enough while costing the single-threaded control socket almost nothing.
BOUNDARY_INTERVAL = 5.0
# A probe that cannot be answered is a transport fact, not a verdict: the control socket is
# single-threaded and several roles share it. Tolerate silence this long — long enough to
# outlast a busy accept queue, short enough that a filter which really is gone stops the
# call well inside the guest's own timeout — then fail closed.
BOUNDARY_GRACE = 15.0
logger = logging.getLogger(__name__)


class RequestNotSent(SandboxUnavailable):
    """The guest controller was never reached, so the request cannot have run.

    The VM's boundary was not enforced, the runtime could not be vouched for, or the
    controller's process did not start. A caller retrying a lost reply needs to know it.
    """


class GuestRefused(RequestRefused):
    """The guest controller's own refusal: the request does not apply to the guest as it
    stands, and ``code`` says which refusal when the guest's protocol names one.

    Raised only by ``control_request``, the one place a guest's refusal enters, and
    only with no code or one the VM's controller defines (``GuestControl.guest_codes``).
    Every refusal the host raises itself is another ``RequestRefused``, so a caller that
    acts on what the guest answered catches this class.
    """


def lifecycle(*, exclusive=False, timeout=None):
    """Coordinate the full operation, including nested public API calls.

    The holder names the firm's lock directory as ``firm_locks``; the Linux VM, the
    Mac VM, its station and the sandbox all take the one firm-wide lock there. With
    ``timeout`` the call is refused (``LockBusy``) instead of waiting longer for it.
    """

    def decorate(method):
        @wraps(method)
        def call(self, *args, **kwargs):
            bound = {} if timeout is None else {"timeout": timeout}
            with lifecycle_locked(self.firm_locks, exclusive=exclusive, **bound):
                return method(self, *args, **kwargs)

        return call

    return decorate


def read_record(path: Path):
    """An owner-only host record.

    One that is not the owner's is refused as it is (``UnsafePrivateFile``, a
    ``RequestRefused``); one whose bytes are not a record (not UTF-8, not JSON) is
    ``SandboxUnavailable``. A file that cannot be read raises its ``OSError``, so a
    caller can tell a record that is gone.
    """
    try:
        return read_private_json(path)
    except ValueError as exc:
        raise SandboxUnavailable(f"Unreadable VM record {path}: {exc}") from exc


def save(path: Path, value):
    atomic_write_json(path, value, indent=2)


def controller_files(source: Path, installed: str) -> dict[str, bytes]:
    """A guest controller's install, as guest path and bytes: the controller ``source`` at
    ``installed``, and beside it, under its own file name, the one decoder it loads by path.
    """
    decoder = Path(strict_json.__file__)
    return {
        installed: source.read_bytes(),
        str(PurePosixPath(installed).with_name(decoder.name)): decoder.read_bytes(),
    }


def controller_digest(files: dict[str, bytes], driver: Path) -> str:
    """What a host records once ``files`` are installed by ``driver``, its install's source."""
    return hashlib.sha256(b"".join(files.values()) + driver.read_bytes()).hexdigest()


def staged_install(
    files: dict[str, bytes], staged: dict[str, str], *, checksum: str, install: str, group: str
) -> str:
    """The shell lines that install a controller's ``files`` from the guest paths they
    were ``staged`` at: the one install contract of both VMs.

    Every staged file is first checked against the bytes the host sent, with the guest's
    SHA-256 ``checksum`` command, so a copy cut short or changed on its way is never
    installed. Then each is installed root-owned under ``group``: the controller, the
    first of ``files`` as ``controller_files`` orders them, executable, and the decoder
    beside it only readable. The caller stages the files where only the control account
    can write, runs these lines as root under ``set -eu`` and removes the staged copies.
    """
    controller = next(iter(files))
    checksums = " ".join(
        shlex.quote(f"{hashlib.sha256(content).hexdigest()}  {staged[path]}")
        for path, content in files.items()
    )
    installs = (
        f"{install} -m {755 if path == controller else 644} -o root -g {group} "
        f"{staged[path]} {path}"
        for path in files
    )
    return "\n".join((f"printf '%s\\n' {checksums} | {checksum} --check --status", *installs))


def files_intact(listing: bytes, files: dict[str, bytes]) -> bool:
    """Whether ``listing``, a SHA-256 listing of ``files``' guest paths in order, as
    ``sha256sum`` and ``shasum -a 256`` print it, matches their bytes."""
    expected = [f"{hashlib.sha256(content).hexdigest()}  {path}" for path, content in files.items()]
    return listing.decode(errors="replace").splitlines() == expected


def control_request(
    vm, controller_argv, operation, *, codes=frozenset(), timeout=120, popen=None, **payload
):
    """One JSON request on the guest controller's stdin, one ``ok``/``error`` reply on stdout.

    ``vm`` supplies the packet filter (``network``) and the command environment
    (``commands.env``); ``controller_argv`` launches the guest controller, independently of
    any role command in ``payload["argv"]``. ``popen``, ``subprocess.Popen`` by default,
    starts that process.

    The guest controller's own refusal is ``GuestRefused``, carrying its ``code``: none,
    or one of ``codes``, the refusal codes that controller defines. A request too large
    to send is ``RequestRefused``. Every way the call can end without a reply (no
    enforced boundary, no process, a lost connection, a reply deadline, a controller
    that exited non-zero, something that is not a reply, a refusal code the controller
    does not define) is ``SandboxUnavailable``, and ``RequestNotSent`` when the call
    ended before the controller's process started.
    """
    # Nothing is in flight yet, so one retry is the whole cost of surviving a contended
    # control socket; past that the call never starts, which is the cheap, safe failure.
    boundary = vm.network.boundary()
    if boundary is Boundary.UNREACHABLE:
        time.sleep(0.25)
        boundary = vm.network.boundary()
    if boundary is not Boundary.ENFORCED:
        raise RequestNotSent("VM network boundary is unavailable; stop the VM")
    message = json.dumps({"operation": operation, **payload}).encode()
    if len(message) > 2 * MAX_FILE:
        raise RequestRefused("Guest request exceeds its size limit")
    with tempfile.TemporaryFile() as input_file:
        input_file.write(message)
        input_file.seek(0)
        try:
            process = (popen or subprocess.Popen)(
                controller_argv,
                stdin=input_file,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=vm.commands.env,
                start_new_session=True,
            )
        except OSError as exc:
            raise RequestNotSent(f"Guest control could not start: {exc}") from exc
        output = bytearray()
        diagnostics = bytearray()
        streams = [process.stdout, process.stderr]
        deadline = time.monotonic() + timeout
        next_check = time.monotonic() + BOUNDARY_INTERVAL
        silent_since = None
        try:
            while streams:
                now = time.monotonic()
                if now >= next_check:
                    # Aborting here destroys work the guest has already done, so only a
                    # boundary that answers, and answers no, ends the call at once. Silence
                    # is tolerated until BOUNDARY_GRACE has passed, then fails closed too.
                    boundary = vm.network.boundary()
                    if boundary is Boundary.UNENFORCED:
                        raise SandboxUnavailable("VM network boundary is unavailable")
                    if boundary is Boundary.UNREACHABLE:
                        if silent_since is None:
                            silent_since = now
                        if now - silent_since >= BOUNDARY_GRACE:
                            raise SandboxUnavailable(
                                "VM network boundary stopped answering; treating it as lost"
                            )
                    else:
                        silent_since = None
                    next_check = now + BOUNDARY_INTERVAL
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SandboxUnavailable("Guest controller reply deadline exceeded")
                wait = max(0.0, min(next_check - time.monotonic(), remaining))
                for stream in select.select(streams, [], [], wait)[0]:
                    chunk = os.read(stream.fileno(), 65536)
                    if not chunk:
                        streams.remove(stream)
                    elif stream is process.stderr:
                        diagnostics.extend(chunk)
                        del diagnostics[:-16384]
                    else:
                        output.extend(chunk)
                        if len(output) > MAX_REPLY:
                            raise SandboxUnavailable("Guest response exceeded its size limit")
            try:
                code = process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired as exc:
                raise SandboxUnavailable("Guest controller reply deadline exceeded") from exc
            if code:
                detail = diagnostics.decode(errors="replace").strip()
                raise SandboxUnavailable(
                    "Guest control connection failed" + (f": {detail}" if detail else "")
                )
        finally:
            process.stdout.close()
            process.stderr.close()
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
    # The guest is untrusted: its reply is decoded as untrusted JSON.
    try:
        reply = json_value(output)
    except ValueError:
        reply = None
    if not isinstance(reply, dict) or not (
        (reply.get("ok") is True and "result" in reply)
        or (
            reply.get("ok") is False
            and text(reply, "error") is not None
            and ("code" not in reply or text(reply, "code") is not None)
        )
    ):
        # What the guest wrote beside its reply is the only account of why there was none.
        detail = diagnostics.decode(errors="replace").strip()[-600:]
        raise SandboxUnavailable(
            "Invalid guest controller reply" + (f": {detail}" if detail else "")
        )
    if not reply["ok"]:
        code = reply.get("code")
        if code is not None and code not in codes:
            # Not a refusal this controller can give, so not one the host may act on as one.
            raise SandboxUnavailable("Guest controller refused with a code it does not define")
        raise GuestRefused(reply["error"], code=code)
    if diagnostics:
        logger.warning(
            "Guest controller diagnostics: %s", diagnostics.decode(errors="replace").strip()
        )
    return reply["result"]


class GuestControl:
    """The trusted guest controller call both VM drivers share.

    A driver names its Lima instance, the guest command that runs its guest controller,
    the refusal codes that controller defines and the shape of each operation's result
    (``guest_results``); everything else about reaching the guest controller is
    identical. Every result is checked against its shape as it enters.

    ``rpc_client(operation, *, timeout, **payload)`` stands in for the whole guest
    controller call, and ``popen_factory`` for ``subprocess.Popen`` within it; both
    default to the real channel.
    """

    guest_instance: str
    guest_controller_command: tuple[str, ...]
    guest_codes: frozenset[str]
    guest_results: dict
    rpc_client = None
    popen_factory = None

    def __init__(self, *, rpc_client=None, popen_factory=None):
        self.rpc_client = rpc_client
        self.popen_factory = popen_factory

    def _rpc(self, operation, *, timeout=120, **payload):
        result = self._call(operation, timeout=timeout, **payload)
        return guest_results.checked(self.guest_results, operation, result, payload)

    def _call(self, operation, *, timeout, **payload):
        if self.rpc_client is not None:
            return self.rpc_client(operation, timeout=timeout, **payload)
        # Like the driver's own Lima commands, this one acts on whatever the runtime holds.
        try:
            self.paths.verify_runtime()
        except SandboxUnavailable as exc:
            raise RequestNotSent(f"The VM runtime cannot be vouched for: {exc}") from exc
        # An absolute sudo, on macOS and Ubuntu alike: the login shell Lima runs the
        # command in never chooses which sudo receives the controller call.
        argv = [
            self.lima, "shell", "--tty=false", "--workdir=/", self.guest_instance,
            "/usr/bin/sudo", "-n",
            *self.guest_controller_command,
        ]
        return control_request(
            self, argv, operation, codes=self.guest_codes, timeout=timeout,
            popen=self.popen_factory, **payload,
        )

    @lifecycle()
    def rpc(self, operation, **payload):
        """Trusted host calls into the guest controller, under the firm lifecycle lock."""
        return self._rpc(operation, **payload)

    @lifecycle()
    def storage(self, role_id=None):
        """Live attribution within a shared 60-second guest budget."""
        payload = {"role_id": role_id} if role_id is not None else {}
        return self._rpc("storage", timeout=90, **payload)

    @lifecycle()
    def dispose(self, role_id):
        """Explicitly discard a stopped role's scratch and scoped Docker state."""
        return self._rpc("dispose", role_id=role_id)

    @lifecycle()
    def purge(self, role_id):
        """Permanently purge a retired role's private home data and all unused Docker state."""
        return self._rpc("purge", timeout=180, role_id=role_id)

    @lifecycle()
    def info(self):
        """Read the VM identity and its guest's state; lifecycle state belongs to Sandbox."""
        state = self._state()
        return {**state, "guest": self._rpc("info") if self._running() and state["ready"] else None}
