"""One account and desktop in the firm's Mac, leased to one activation at a time.

Each station keeps independent host records and a host lock while sharing one Mac VM,
guest transport and sshd with the firm's other stations. Enrolling those accounts is
``mac_enrollment``'s job.

Roles never receive the control account's SSH key or helper authority. The runtime
authenticates their role token and holds the lease and the helper relay on their
behalf. Each account keeps its own desktop and applications while machine resources,
loopback ports and Homebrew are shared.
"""

from __future__ import annotations

import base64
import json
import os
import re
import select
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .errors import (
    DISK_FULL,
    HOST_FAILURES,
    LEASE_NOT_HELD,
    NEEDS_RECOVERY,
    NOT_ENROLLED,
    SESSION_NOT_READY,
    STATION_BUSY,
    Attempts,
    HelperNotReady,
    RequestRefused,
    SandboxError,
    SandboxUnavailable,
    failing_as_unavailable,
)
from .firm_paths import firm_identifier
from .guest_control import lifecycle, read_record, save
from .guest_results import HELPER as HELPER_RESULTS
from .guest_results import checked
from .host_paths import private_directory
from .locking import LockBusy, hold
from .mac_vm import PYTHON, RELAY_MASTER
from .models import identifier, role_address
from .strict_json import flag, json_value, mapping, text

MAX_REQUEST = 64 * 1024
MAX_RESPONSE = 16 * 1024 * 1024
# What a helper request may take. The helper bounds the input a request intends to post
# well inside it, leaving room for activation and the reply.
REQUEST_SECONDS = 30
STATUS_SECONDS = 5
# Reaching the helper: ssh into the guest (a channel on the persistent relay master, or
# a new connection when there is none), the relay's socket connect and its peer check
# (10 s each in the relay). Seen live on 2026-09-21: new connections through Lima's
# forward hung for about twenty seconds with the helper alive, and a release recorded
# that as an unusable desktop. Nothing has been asked of the helper before the relay
# says it is connected, so a connection that fails before then is simply made again.
RELAY_CONNECT_SECONDS = 30
RELAY_CONNECT_ATTEMPTS = 3
RELAY_CONNECT_RETRY_SECONDS = 3
SAID_CHARACTERS = 300  # of a failed simulator step's output, in the release's record
# sandbox.py's Sandbox.resources uses the same value for its own sample; mac_station.py
# sits below it and cannot import it without a cycle, so this stays a small copy.
DISK_SAMPLE_TIMEOUT = 10
# A host timeout only kills the host's SSH client; the guest bounds the work itself and
# reaps its own workers first, so the host must wait longer than that bound or a reply
# that arrives late is wrongly treated as lost. Sweep: 75 s simulator commands +
# 360 s retry deadline + two 10 s guest locks = 455 s; 480 s also allows 25 s transport.
# Verify: four 45 s part reads + 45 s session listing + 5 s mount read + 20 s locks
# = 250 s; 285 s leaves room for the documented 15–25 s transport stalls.
# Reset: 45 s sessions + 20 s unmount/check + 80 s login deadline + 20 s locks
# = 165 s; 210 s allows transport and reporting. Reclaim: 60 s worker + 20 s locks
# = 80 s; 110 s includes the same transport allowance.
SWEEP_RPC_TIMEOUT = 480
VERIFY_RPC_TIMEOUT = 285
RECLAIM_RPC_TIMEOUT = 110
SESSION_ENSURE_RPC_TIMEOUT = 90
SESSION_RESET_RPC_TIMEOUT = 210
# Mount: 20 s locks + 15 s unmount + 5 s directories + two 120 s mount attempts with
# their 10 s and 5 s checks = 295 s; 320 s allows 25 s transport.
MOUNT_RPC_TIMEOUT = 320
# Refuse a lease on a clean station below this much free: enough that macOS and one
# build do not fail on a full disk, not a margin for everything a role might do.
DISK_FLOOR_BYTES = 5 * 1024**3
ASSETS = Path(__file__).with_name("assets")
DIRTY_MARKER = "mac-station-dirty"
DIRTY_MARKER_CONTENT = b"Mac lease requires verified release\n"
LEASE_SSH_HOST = "127.0.0.1"
_STATION_LIMIT = 8
LEASE_ID = re.compile(r"[0-9a-f]{32}")
_HELD_STATION_LOCKS = ContextVar("held_mac_station_locks", default=frozenset())
# What the station helper serves: one shape per operation, applied as its reply enters.
OPERATIONS = frozenset(HELPER_RESULTS)
RECOVERY_OPERATIONS = frozenset({"status", "list_apps", "release"})


def station_busy(station):
    """The refusal of a station a lease or an owner operation holds."""
    return RequestRefused(f"Mac station {station} is already leased", code=STATION_BUSY)


class StationDiskFull(RequestRefused):
    """A clean station's free space, after reclaiming, is still below the admission floor.

    Coded ``DISK_FULL`` as every station refusal is coded; this one also carries what
    was measured, which the sandbox and the runtime record.
    """

    def __init__(self, message, *, station, disk, disk_reclaimed, reclaim=None):
        super().__init__(message, code=DISK_FULL)
        self.station = station
        self.disk = disk
        self.disk_reclaimed = disk_reclaimed
        self.reclaim = reclaim

    def evidence(self):
        """What the sandbox and the runtime record of this refusal."""
        return {
            "station": self.station, "disk": self.disk,
            "disk_reclaimed": self.disk_reclaimed, "reclaim": self.reclaim,
        }


class RelayNotConnected(HelperNotReady):
    """The relay ended before reaching the helper, so it may simply be opened again."""


@dataclass(frozen=True)
class Lease:
    lease_id: str
    station: int
    ssh_host: str
    ssh_port: int
    user: str
    drive: str
    project_dir: str
    scratch: str


def lease_identifier(value):
    if not isinstance(value, str) or LEASE_ID.fullmatch(value) is None:
        raise ValueError("Invalid lease identifier")
    return value


def station_number(value):
    """Validate a station number accepted by the guest's eight-account protocol."""
    if type(value) is not int or not 1 <= value <= _STATION_LIMIT:
        raise ValueError(f"Station numbers run from 1 to {_STATION_LIMIT}")
    return value


def awake_settled(awake):
    """Whether a station's awake report says its desktop will neither lock nor sleep.

    The same reading enrollment requires of a station before its turn ends.
    """
    return (
        isinstance(awake, dict)
        and awake.get("screen_lock") == "screenLock is off"
        and awake.get("screen_saver_idle") == 0
        and awake.get("relock_at_login") is not True
        and all(awake.get("power", {}).get(key) == 0
                for key in ("displaysleep", "sleep", "disksleep"))
    )


def lease_ssh_port(station):
    """The Linux VM loopback port a station's lease tunnel listens on: 2222, then 2223.

    The holder reaches the shared guest sshd through the sandbox's per-lease tunnel
    from there; one Linux-side port per station keeps simultaneous leases apart.
    """
    return 2221 + station_number(station)


def generate_key_pair():
    """A fresh ed25519 pair; the private half exists only in an owner-only scratch."""
    keygen = shutil.which("ssh-keygen") or "/usr/bin/ssh-keygen"
    with (
        failing_as_unavailable("The Mac lease's key pair was not generated"),
        tempfile.TemporaryDirectory(prefix="firm-mac-key-") as directory,
    ):
        os.chmod(directory, 0o700)
        path = Path(directory) / "key"
        subprocess.run(
            [keygen, "-q", "-t", "ed25519", "-N", "", "-C", "firm-mac-lease", "-f", str(path)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        return path.read_bytes(), path.with_suffix(".pub").read_text().strip()


def station_lock(locks, station):
    """Take one station's lock in ``locks``, the firm's lock directory, without waiting.

    Releasing the returned ``HeldLock`` lets it go. A lease holds it from acquire to
    verified release. Enrollment, sealing, recovery, helper status and replacement
    hold it too, so none meets a lease.
    """
    try:
        return hold(locks, f"mac-station-{station_number(station)}", timeout=0)
    except LockBusy:
        raise station_busy(station) from None


@contextmanager
def station_locks(locks, stations, *, skip_busy=False):
    """Hold station locks in number order, reusing locks held by this call context.

    Whole-machine host operations use this around all of a VM's stations. Public
    per-station methods can then take their ordinary guard inside that operation without
    trying to lock the same file twice. Descriptors acquired here remain private to this
    context and are closed in reverse order.

    The block receives the stations that were passed over, which is empty unless
    ``skip_busy`` allows an operation that writes nothing outside an account to leave
    another holder's station alone. A passed-over station is not recorded as held, so
    anything inside that touches it takes its ordinary guard and refuses there.
    """
    # Resolved, so a firm reached through a link and directly holds one key per lock.
    path = Path(locks).resolve()
    numbers = tuple(sorted({station_number(station) for station in stations}))
    held = _HELD_STATION_LOCKS.get()
    acquired, busy = [], []
    try:
        for station in numbers:
            if (str(path), station) in held:
                continue
            try:
                acquired.append(station_lock(path, station))
            except RequestRefused as exc:
                if not skip_busy or exc.code != STATION_BUSY:
                    raise
                busy.append(station)
        keys = {(str(path), station) for station in numbers if station not in busy}
        token = _HELD_STATION_LOCKS.set(held | keys)
        try:
            yield tuple(busy)
        finally:
            _HELD_STATION_LOCKS.reset(token)
    finally:
        for lock in reversed(acquired):
            lock.release()


def _verified_dirty_marker(path):
    """Validate the host marker before an owner recovery may remove it."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o777 != 0o600
        or info.st_size != len(DIRTY_MARKER_CONTENT)
        or path.read_bytes() != DIRTY_MARKER_CONTENT
    ):
        raise RequestRefused(f"Unsafe Mac dirty marker: {path}")
    return True


def _sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_marker(path):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(descriptor, DIRTY_MARKER_CONTENT)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    _sync_directory(path.parent)


def _remove(path):
    path.unlink(missing_ok=True)
    _sync_directory(path.parent)


def _disk_reading(vm):
    """The Mac's data-volume free/total bytes via ``sample``; evidence only.

    A failed sample, one missing a field, or one off its shape (``SandboxUnavailable``
    as it enters), all yield None values. A failure never raises, this never waits past
    its own short timeout, and it must never dirty the acquire or release it rides along
    with.
    """
    try:
        sample = vm._rpc("sample", timeout=DISK_SAMPLE_TIMEOUT)
    except (SandboxError, *HOST_FAILURES):
        sample = {}
    used, total = sample.get("disk_used_bytes"), sample.get("disk_total_bytes")
    return {
        "free_bytes": None if used is None or total is None else total - used,
        "total_bytes": total,
    }


def _reclaimed_bytes(reclaim):
    """Bytes a `station-reclaim` reply actually removed, summed across its categories.

    ``None`` when the reclaim never ran or answered with something else. A category's
    own bytes are its logical count, not guest or host space regained (see the guest's
    reclaim contract), and a refused reclaim's categories are all zero, not unknown.
    """
    if not isinstance(reclaim, dict) or not isinstance(reclaim.get("categories"), dict):
        return None
    return sum(category.get("bytes", 0) for category in reclaim["categories"].values())


def _with_earlier_pass(earlier, reclaim):
    """A release's `station-reclaim` reply, counting in what its earlier pass removed.

    A release that sweeps twice reclaims twice, and the second pass finds only what the
    first left: alone, its reply says a release that emptied the scratch removed nothing.
    What a pass skipped is what it left behind, so the later pass's skips stand alone.
    """
    if not all(isinstance(reply, dict) and isinstance(reply.get("categories"), dict)
               for reply in (earlier, reclaim)):
        return reclaim
    return {**reclaim, "categories": {
        name: {**counts, **{
            key: counts.get(key, 0) + earlier["categories"].get(name, {}).get(key, 0)
            for key in ("count", "bytes")
        }}
        for name, counts in reclaim["categories"].items()
    }}


def _reclaim_evidence(reclaim):
    """What a `station-reclaim` reply removed and what it left, for the owner to read.

    Reclaiming less than hoped never dirties a station, so this is where a timed-out
    worker or a skipped entry stays visible. Records, not a mapping by category, so the
    runtime's journal can carry it; the guest's static lists of what it keeps are left out.
    """
    if not isinstance(reclaim, dict) or not isinstance(reclaim.get("categories"), dict):
        return None
    return {
        "completed": reclaim.get("completed") is True,
        "timed_out": reclaim.get("timed_out") is True,
        "refused": reclaim.get("reason") if reclaim.get("refused") else None,
        "categories": [
            {
                "category": name,
                "count": counts.get("count", 0),
                "bytes": counts.get("bytes", 0),
                "skipped": sum(skip.get("count", 0) for skip in counts.get("skipped", {}).values()),
                "skipped_bytes": sum(
                    skip.get("bytes", 0) for skip in counts.get("skipped", {}).values()
                ),
                "skipped_reasons": sorted(counts.get("skipped", {})),
            }
            for name, counts in reclaim["categories"].items()
        ],
    }


def _simulator_evidence(sweep):
    """The sweep's timed simulator steps as records: which completed, which timed out.

    A step that did not complete also carries its exit status and the tail of what it
    said, because simctl says why it failed there and nowhere else. Both are None for a
    step killed at its timeout. A completed step carries neither. What it said is kept
    to its last SAID_CHARACTERS as ASCII, because the release is recorded as one journal
    event with a fixed size cap and escaped text would otherwise lose the whole event.
    """
    if not isinstance(sweep, dict) or not isinstance(sweep.get("simulators"), dict):
        return None
    records = []
    for step, outcome in sweep["simulators"].items():
        record = {
            "step": step, "completed": outcome.get("completed"),
            "timed_out": outcome.get("timed_out"),
        }
        if outcome.get("completed") is not True:
            said = outcome.get("said")
            if isinstance(said, str):
                said = said[-SAID_CHARACTERS:].encode("ascii", "replace").decode()
            record.update(returncode=outcome.get("returncode"), said=said)
        records.append(record)
    return records


def _drive_mounted(unmount, reclaim):
    """Whether the drive is still mounted, by the newest evidence there is.

    Reclaim runs after the unmount and refuses a mounted drive, so its refusal outranks
    an unmount that answered clean before the drive came back.
    """
    if isinstance(reclaim, dict) and reclaim.get("refused") and (
        reclaim.get("reason") == "drive_mounted"
    ):
        return True
    return None if unmount is None else unmount["mounted"]


def _no_further_step(lease, disk, disk_reclaimed):
    return lease, disk, disk_reclaimed


class StationLease:
    """One lease on one station, from taking the station lock to letting it go.

    The lease owns the lock for its whole life, so nothing else, in this process or
    another, ever meets it half made or half released. ``acquire`` runs every step of
    the grant in order, the caller's own ``grant`` step last, and each step that leaves
    something to undo registers that undo as soon as it succeeds. A failure at any step
    runs every registered undo in reverse while the lock is still held, then is raised
    as it was: an undo that fails is noted on it, never raised in its place; a defect in
    one is raised as itself once every undo has run, that failure its context.

    The lease record and the dirty marker are the lease's durable undo. Once written,
    they come off only through ``clear``, after a verified release, so a crash leaves
    them to block the next acquire until a release, the owner's recovery or a session
    reset verifies the station. Everything a later step grants (the drive, the key, the
    sandbox's tunnel and key file, whatever the holder started) is what that release
    checks and clears, so those steps register nothing of their own.
    """

    def __init__(self, station, lease_id):
        self.station = station
        self.lease_id = lease_identifier(lease_id)
        self.path = station._record_path(lease_id)
        self.record = None
        self._lock = None
        self._undo = []
        # Serializes this lease's acquire and release in this process: a release asked
        # for while the grant's last step finishes waits for its outcome.
        self._mutex = threading.Lock()

    @classmethod
    @contextmanager
    def recorded(cls, station, lease_id=None):
        """Under the station lock, the lease a record on the station names; None if none.

        How a lease that another process, or a crashed one, granted is cleared: by
        ``lease_id`` for its release, or without one the station's record (an acquire
        refuses while any exists, so there is one) for the owner's recovery and
        session reset. The lock is taken through ``station_locks``, so a whole-machine
        operation that already holds the station clears it under its own hold.
        """
        if lease_id is not None and not station._record_path(lease_id).is_file():
            yield None
            return
        with station_locks(station.firm_locks, (station.station,)):
            # Read under the lock: what is cleared is what the lock's holder left, not
            # a record a release in another process removed after it was seen.
            records = (
                station._records() if lease_id is None else [station._record_path(lease_id)]
            )
            records = [path for path in records if path.is_file()]
            if not records:
                yield None
                return
            lease = cls(station, records[-1].stem)
            lease.record = read_record(lease.path)
            yield lease

    def acquire(self, role_id, drive, public_key, *, address, activation_id, grant):
        """Lock, admit, record and mark, mount the drive, install the key, then ``grant``.

        A clean station reclaims and measures its free space before anything is written,
        so a refusal below the admission floor leaves no marker or record: it granted
        nothing, so nothing needs recovery. ``grant(lease, disk, disk_reclaimed)`` is the
        caller's last step, run under the lock; what it returns is returned. A host
        failure in the station's own steps is ``SandboxUnavailable``; ``grant``'s own
        failure is raised as it is.
        """
        station = self.station
        failed = f"The Mac station {station.station} lease was not granted"
        with self._mutex:
            with failing_as_unavailable(failed):
                self._lock = station_lock(station.firm_locks, station.station)
            station._lease = self
            self._undo.append(("the station lock", self._let_go))
            try:
                with failing_as_unavailable(failed):
                    lease, disk, disk_reclaimed = self._grant(
                        role_id, drive, public_key, address=address,
                        activation_id=activation_id,
                    )
                result = grant(lease, disk, disk_reclaimed)
            except BaseException as exc:
                self._unwind(exc)
                raise
            # Held from here until release: the lock is let go there, not undone.
            self._undo.clear()
            return result

    def _grant(self, role_id, drive, public_key, *, address, activation_id):
        station, rpc = self.station, self.station._station_rpc
        if os.path.lexists(station.root / DIRTY_MARKER) or station._records():
            raise RequestRefused(
                "The Mac station needs a verified release or owner recovery before a new lease",
                code=NEEDS_RECOVERY,
            )
        if rpc("station-account")["present"] is not True:
            raise RequestRefused(
                "The Mac has no station account; run mac-prepare in an enrollment firm "
                "or name an enrolled image",
                code=NOT_ENROLLED,
            )
        # The lease's work reads certificates and deadlines against this clock.
        station.vm.step_clock()
        session = station._prepare_session()
        if session.get("ready") is not True:
            raise RequestRefused(
                f"Mac station {station.station} session is not ready: "
                f"{session.get('failure', 'session_not_ready')}",
                code=SESSION_NOT_READY,
            )
        try:
            reclaim = rpc("station-reclaim", timeout=RECLAIM_RPC_TIMEOUT)
        except (SandboxError, *HOST_FAILURES):
            # Best effort: a station that cannot reclaim may still measure enough free
            # space to admit the lease, so its own reading still decides.
            reclaim = None
        # A lost reply leaves nothing unverified here: the station was clean, no lease
        # exists, and the guest bounds the reclaim and reaps it under its one lock. The
        # baseline takes that lock, so it returns only once the reclaim is over, and the
        # free space read after it is never a reading mid-reclaim.
        baseline = rpc("station-baseline")
        disk = _disk_reading(station.vm)
        disk_reclaimed = _reclaimed_bytes(reclaim)
        if disk["free_bytes"] is not None and disk["free_bytes"] < DISK_FLOOR_BYTES:
            raise StationDiskFull(
                f"Mac station {station.station} has {disk['free_bytes']} bytes free after "
                f"reclaiming, below the {DISK_FLOOR_BYTES} byte admission floor",
                station=station.station, disk=disk, disk_reclaimed=disk_reclaimed,
                reclaim=_reclaim_evidence(reclaim),
            )
        private_directory(station.root / "leases")
        self.record = {
            "lease_id": self.lease_id,
            "role_id": role_id,
            "activation_id": activation_id,
            "address": address,
            "acquired_at": time.time(),
            "baseline": baseline,
            "steps": [],
            "disk": {"acquired": disk},
            "disk_reclaimed": disk_reclaimed,
            "reclaim": _reclaim_evidence(reclaim),
        }
        save(self.path, self.record)
        self._undo.append(("the lease record", self._undo_record))
        _write_marker(station.root / DIRTY_MARKER)
        mount = rpc("station-mount", drive=drive.request(), timeout=MOUNT_RPC_TIMEOUT)
        if mount.get("point") != station.drive:
            # Not a mount this lease can use: the guest's reply is not the one asked for.
            raise SandboxUnavailable("Guest mounted the station drive at an unexpected path")
        self._step("drive_mounted")
        rpc("station-key-install", public_key=public_key)
        self._step("key_installed")
        lease = Lease(
            self.lease_id,
            station.station,
            LEASE_SSH_HOST,
            lease_ssh_port(station.station),
            station.user,
            station.drive,
            f"{station.drive}/org/{address}/work",
            mount["scratch"],
        )
        return lease, disk, disk_reclaimed

    def _step(self, name):
        self.record["steps"].append(name)
        save(self.path, self.record)

    def _unwind(self, error):
        undone = Attempts("The failed acquire was not wholly undone")
        while self._undo:
            name, undo = self._undo.pop()
            with undone.step(f"Undoing {name}"):
                undo()
        undone.finish(after=error)

    def _undo_record(self):
        """The verified release of a lease that was never granted; unclean keeps it dirty."""
        if not self.clear(self.station._cleanup)["clean"]:
            raise RequestRefused(
                "its release was not verified clean, so the station keeps the lease record "
                "and dirty marker for a release or owner recovery",
                code=NEEDS_RECOVERY,
            )

    def clear(self, verify):
        """The one way the record and dirty marker come off: ``verify(record)`` says clean.

        The caller holds the station lock. ``verify`` checks the station against the
        record's baseline and returns its result; clean, the marker and then the record
        are removed, so a crash between them still leaves the record to block the next
        acquire. Otherwise both stay and the record keeps the result for the owner. An
        unsafe marker is refused before anything is checked.
        """
        marker = self.station.root / DIRTY_MARKER
        _verified_dirty_marker(marker)
        result = verify(self.record)
        if result["clean"]:
            _remove(marker)
            _remove(self.path)
        else:
            save(self.path, {**self.record, "cleanup": result})
        return result

    def release(self):
        """Verified cleanup of this lease, then the lock is let go, clean or not."""
        with self._mutex:
            if self._lock is None:
                # Unwound by its own failed acquire, or released already.
                return {"status": "ok", "lease_id": self.lease_id, "gone": True}
            try:
                return self.clear(self.station._cleanup)
            finally:
                self._let_go()

    def _let_go(self):
        """Close the station lock; the record and marker, if any, stay as they are."""
        lock, self._lock = self._lock, None
        if self.station._lease is self:
            self.station._lease = None
        if lock is not None:
            lock.release()

    abandon = _let_go


class MacStation:
    """The station account and its guest operations; its one lease is a ``StationLease``.

    A lease holds the station lock from acquire through use to verified release.
    Relay connections open and close under it. A lease record under ``<root>/leases``
    and the host dirty marker outlive a runtime crash and block the next acquire until
    release or recovery verifies the four checks.

    ``revoke(lease_id)`` is the sandbox's part of access revocation: it closes the
    lease's tunnel and returns what it verified, folded into ``access_revoked``.
    """

    def __init__(self, vm, station, *, revoke, relay_seconds=1800):
        if type(relay_seconds) is not int or not 1 <= relay_seconds <= 3600:
            raise ValueError("Station relay connections must last between 1 and 3600 seconds")
        self.vm = vm
        self.station = station_number(station)
        self.revoke = revoke
        self.root = Path(vm.root).resolve() / "stations" / str(self.station)
        self.firm_locks = vm.firm_locks
        self.firm_id = firm_identifier(vm.settings.firm_id)
        self.relay_seconds = relay_seconds
        self._lease = None  # the StationLease this process holds, from its lock on

    @property
    def user(self):
        """The guest account represented by this station."""
        return f"firmstation{self.station}"

    @property
    def drive(self):
        """This station account's drive mount point."""
        return f"/Users/{self.user}/drive"

    def _station_rpc(self, operation, **payload):
        """Call one guest station operation with this station selected explicitly."""
        if "station" in payload:
            raise ValueError("The station is selected by MacStation")
        return self.vm._rpc(operation, station=self.station, **payload)

    # ---- records -------------------------------------------------------------

    def _record_path(self, lease_id):
        return self.root / "leases" / f"{lease_identifier(lease_id)}.json"

    def _records(self):
        directory = self.root / "leases"
        if not directory.is_dir():
            return []
        return sorted(path for path in directory.iterdir() if path.suffix == ".json")

    def _binding(self, record):
        """The firm, role and lease the helper is bound to.

        The helper keeps that binding across relay connections, so a reopened connection
        presenting the same binding adopts the applications the lease left open.
        """
        return {
            "firm_id": self.firm_id,
            "role_id": record["role_id"],
            "lease_id": record["lease_id"],
        }

    def holds(self, lease_id):
        """Whether this process holds the lease here or a record here names it.

        How the sandbox routes a release, in this process or in one started after a crash.
        """
        lease = self._lease
        return (lease is not None and lease.lease_id == lease_id) or (
            self._record_path(lease_id).is_file()
        )

    def enrolled(self):
        """Whether the Mac image records a sealed station enrollment."""
        return self.station in self.vm.stations and self.vm.enrolled()

    def status(self):
        lease = self._lease
        records = self._records()
        record = None
        if lease is not None:
            record = lease.record
        elif records:
            # Read without the station lock, which another process's lease may hold: a
            # record its release removed after the listing is simply gone.
            try:
                record = read_record(records[-1])
            except FileNotFoundError:
                records = self._records()
        return {
            "configured": True,
            "station": self.station,
            "enrolled": self.enrolled(),
            "held": lease is not None,
            "lease_id": record["lease_id"] if record else None,
            "holder": record["role_id"] if record else None,
            "since": record["acquired_at"] if record else None,
            "dirty": lease is None
            and (bool(records) or os.path.lexists(self.root / DIRTY_MARKER)),
        }

    def discard(self):
        """Forget the dirty marker and lease records; the guest they describe is gone.

        Only ``Sandbox.replace`` and ``Sandbox.mac_replace`` call this, holding the
        station lock, after the Mac VM was removed.
        """
        (self.root / DIRTY_MARKER).unlink(missing_ok=True)
        for record in self._records():
            record.unlink()

    # ---- lease ----------------------------------------------------------------

    @lifecycle()
    def acquire(self, lease_id, role_id, drive, public_key, *, address, activation_id=None,
                grant=None):
        """Lease this station: a ``StationLease`` runs every step and owns the lock.

        ``grant(lease, disk, disk_reclaimed)`` is the caller's last step, run under the
        station lock, and a failure in it unwinds the lease like any other step; what it
        returns is returned. Without one this returns the ``Lease``, a best-effort disk
        reading and what the reclaim removed, never ``Lease`` fields so neither can leak
        into what a role's endpoint carries by accident.
        """
        identifier(role_id)
        role_address(address)
        if (
            not isinstance(public_key, str)
            or not public_key.startswith("ssh-ed25519 ")
            or "\n" in public_key
            or len(public_key) > 1024
        ):
            raise ValueError("Expected one ed25519 public key line")
        lease = StationLease(self, lease_id)
        if self._lease is not None:
            raise station_busy(self.station)
        return lease.acquire(
            role_id, drive, public_key, address=address, activation_id=activation_id,
            grant=grant or _no_further_step,
        )

    def abandon(self):
        """Let go of this process's hold on a lease its Mac was powered off under.

        Only ``Sandbox.up`` calls this, holding the lifecycle lock exclusively, once the
        Mac is known stopped. The record and dirty marker stay, so the lease is released
        from its record as a new host would release it.
        """
        if self._lease is not None:
            self._lease.abandon()

    @lifecycle()
    def release(self, lease_id):
        """Verified cleanup of exactly this lease; an unknown ID reports the lease gone.

        A host failure on the way (the station's own records, marker or lock) is
        ``SandboxUnavailable``: the release did not finish, and the station keeps
        whatever it had not yet cleared.
        """
        lease_identifier(lease_id)
        with failing_as_unavailable(f"The Mac station {self.station} release did not finish"):
            lease = self._lease
            if lease is not None and lease.lease_id == lease_id:
                return lease.release()
            with StationLease.recorded(self, lease_id) as lease:
                if lease is None:
                    return {"status": "ok", "lease_id": lease_id, "gone": True}
                return lease.clear(self._cleanup)

    def _cleanup(self, record, *, revoked=None):
        errors = []

        def step(name, action):
            try:
                return action()
            except (SandboxError, *HOST_FAILURES) as exc:
                errors.append(f"{name}: {exc}")
                return None

        rpc = self._station_rpc
        if revoked is None:
            revoked = step("tunnel", lambda: self.revoke(record["lease_id"]))
        key = step("key", lambda: rpc("station-key-remove"))
        sessions = step("sessions", lambda: rpc("station-kill-sessions"))
        # The helper serves one connection at a time, so this waits for the holder's
        # connection to end, then closes the applications its lease still tracks.
        step("helper", lambda: self._helper(record, "release"))
        # This also bounds the retry after the final assessment; transport and the
        # intervening checks consume the allowance rather than starting another budget.
        # One retry: work that appears while the drive and desktop are checked is worth
        # a second sweep, and a station that keeps producing it is the owner's to see.
        deadline = time.monotonic() + 75 + 360
        retry, sweeps, reclaim = {}, [], None
        sweep_acknowledged = True
        while True:
            sweep = step(
                "sweep", lambda retry=retry: rpc("station-sweep", baseline=record["baseline"],
                                      timeout=SWEEP_RPC_TIMEOUT, **retry)
            )
            sweep_acknowledged &= sweep is not None and not sweep.get("cleanup_incomplete")
            if sweep is not None and not sweeps:
                # Only unused guest cleanup time can fund a retry; fast simulator
                # commands do not turn their unused allowance into extra sweep time.
                deadline = min(deadline, time.monotonic() + sweep.get("remaining_seconds", 0))
            if sweep is None:
                sweep = {"ok": False, **{
                    name: {"ok": False, "verified": False, "error": errors[-1]}
                    for name in ("processes", "services", "launch_agents", "crontab")
                }}
            else:
                errors.extend(f"sweep.{name}: {sweep[name][key]}"
                              for name in ("processes", "services", "launch_agents", "crontab")
                              for key in ("error", "cleanup_error") if key in sweep[name])
                if sweep["services"].get("unparsed"):
                    errors.append(
                        f"sweep.services: unparsed launchd rows: {sweep['services']['unparsed']}",
                    )
            drive = step("drive", lambda: rpc("station-unmount"))
            # After the unmount, which the guest's own reclaim also requires: it refuses
            # while the drive is still mounted rather than touch it.
            reclaim = _with_earlier_pass(
                reclaim,
                step("reclaim", lambda: rpc("station-reclaim", timeout=RECLAIM_RPC_TIMEOUT)),
            )
            desktop = step("desktop", lambda: self._preflight(record))
            # The same current-state assessment finishes ordinary release and reset. It
            # reads the drive after the reclaim, so a reclaim's refusal of a mounted drive
            # is older evidence, kept in ``reclaim``; recovery's reclaim comes after its
            # verify, so there the refusal is the newest reading (``_drive_mounted``).
            # Earlier observations remain in sweep/errors; only missing mutation completion
            # acknowledgements survive a later clean read as a cleanliness prerequisite.
            verify = self._verify(record)
            diagnostics = [verify[name]["error"] for name in
                           ("services", "launch_agents", "crontab", "processes")
                           if "error" in verify[name]]
            diagnostics.extend(verify.get("status_errors", {}).values())
            if diagnostics:
                errors.append("verify: " + "; ".join(dict.fromkeys(diagnostics)))
            sweeps.append(sweep)
            remaining = deadline - time.monotonic()
            if (verify["ok"] or len(sweeps) > 1 or not sweep["ok"] or not sweep_acknowledged
                    or remaining <= 0 or reclaim is None or drive is None
                    or not all(verify[name].get("verified") for name in
                               ("services", "launch_agents", "crontab", "processes"))):
                break
            # Work appearing during reclaim or desktop checks returns to the same sweep,
            # spending only the time left from its original allowance.
            retry = {"seconds": remaining, "simulators": False}
        log = step("log", lambda: rpc("station-command-log"))
        if log is not None and log.get("data"):
            self._append_log(record["lease_id"], base64.b64decode(log["data"], validate=True))
        checks = self._checks(
            key_present=verify["key_present"],
            sessions=verify["sessions"],
            sweep=verify,
            mounted=verify["drive_mounted"],
            desktop=desktop,
            revoked=revoked,
        )
        # What cleanup met on the way is evidence the durable record keeps, beside the
        # final state that decides: the checks are what the runtime stores.
        for name in ("processes", "services", "launch_agents", "crontab"):
            for key_name in ("kill_errors", "remove_errors", "diagnostics"):
                seen = [sweep[name][key_name] for sweep in sweeps
                        if isinstance(sweep.get(name), dict) and key_name in sweep[name]]
                if seen:
                    checks["work_stopped"][name][key_name] = seen[-1]
        if key is None or sessions is None or sessions.get("cleanup_incomplete"):
            checks["access_revoked"].update(ok=False, cleanup_incomplete=True)
        if drive is None:
            checks["drive_detached"].update(ok=False, cleanup_incomplete=True)
        if not sweep_acknowledged:
            checks["work_stopped"].update(ok=False, cleanup_incomplete=True)
        return {
            "status": "ok",
            "lease_id": record["lease_id"],
            "sweeps": sweeps,
            "verify": verify,
            # Reclaiming less than hoped is reported below and never dirties; only a
            # reclaim the host could not confirm at all (a lost reply, an unreaped
            # worker) leaves the station dirty, like any other unverified step.
            "clean": (all(check["ok"] for check in checks.values())
                      and reclaim is not None and sessions is not None),
            "checks": checks,
            "errors": errors,
            # Read after every check, clean or not: evidence, never a reason to fail.
            "disk": _disk_reading(self.vm),
            "disk_reclaimed": _reclaimed_bytes(reclaim),
            "reclaim": _reclaim_evidence(reclaim),
            "simulators": _simulator_evidence(sweeps[0]),
        }

    @staticmethod
    def _checks(*, key_present, sessions, sweep, mounted, desktop, revoked):
        work = {
            key: sweep[key] for key in ("processes", "services", "launch_agents", "crontab")
        } if sweep is not None else {}
        status_errors = (sweep or {}).get("status_errors", {})
        return {
            "access_revoked": {
                "ok": key_present is False
                and sessions == []
                and revoked is not None
                and all(value is True for value in revoked.values()),
                "key_present": key_present,
                "sessions": sessions,
                **(revoked or {}),
                **({"errors": status_errors} if status_errors else {}),
            },
            "work_stopped": {"ok": sweep is not None and sweep["ok"] is True, **work},
            "drive_detached": {
                "ok": mounted is False, "mounted": mounted,
                **({"error": status_errors["drive_mounted"]}
                   if "drive_mounted" in status_errors else {}),
            },
            "desktop_usable": {
                "ok": desktop is not None
                and desktop.get("ready") is True
                and desktop.get("clean") is True
                and desktop.get("environment") == "vm-session"
                and desktop.get("apps") == [],
                **(desktop or {}),
            },
        }

    def _verify(self, record):
        try:
            return self._station_rpc(
                "station-verify", baseline=record["baseline"], timeout=VERIFY_RPC_TIMEOUT,
            )
        except (SandboxError, *HOST_FAILURES) as exc:
            error = str(exc)
            return {
                "ok": False, "key_present": None, "sessions": None, "drive_mounted": None,
                "status_errors": {key: error for key in
                                  ("key_present", "sessions", "drive_mounted")},
                **{name: {"ok": False, "verified": False, "error": error} for name in
                   ("processes", "services", "launch_agents", "crontab")},
            }

    def _append_log(self, lease_id, data):
        private_directory(self.root / "leases")
        path = self.root / "leases" / f"{lease_id}.log"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.write(descriptor, data)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _helper(self, record, op):
        connection = self._relay(self._binding(record), recovery_only=True)
        try:
            return connection.request(op)
        finally:
            connection.close()

    def _preflight(self, record):
        """Fresh helper status plus its tracked-app ledger, after a helper release.

        The release closes the applications the helper's bound lease still
        tracks, and verifies that what only its ledger names — an earlier helper
        process's work — is gone, clearing it if so.
        """
        connection = self._relay(self._binding(record), recovery_only=True)
        try:
            released = connection.request("release")
            state = connection.request("status")
            apps = connection.request("list_apps").get("apps")
        finally:
            connection.close()
        result = {
            "ready": state.get("ready"),
            "clean": state.get("clean"),
            "environment": state.get("environment"),
            "missing": state.get("missing", []),
            "apps": apps,
        }
        if released["status"] != "ok":
            result["release"] = released.get("message")
        return result

    @lifecycle()
    def recover(self, *, confirm_cleanup=False):
        """Clear a stale marker and record only after the four checks hold and reclaim ran.

        This operation is for the owner (``firm-sandbox mac-recover``). It takes the station
        lock, closes a leftover lease tunnel, verifies against the baseline of the
        last lease record, lets the helper verify and clear its own ledger, terminates
        nothing on the station, reclaims once the four checks hold (never before: a
        station not yet verified stopped is not touched), and clears the marker only
        when every check holds and the reclaim itself was confirmed. A lease that was
        never released still has its key installed, which only a release's cleanup
        removes, so its recovery is never clean: the result says to reset the session,
        which gives a retained lease that cleanup. The reclaim runs after the verify, so
        its refusal of a mounted drive is the newest reading of the drive and decides
        ``drive_detached``.
        """
        if confirm_cleanup is not True:
            raise ValueError(
                "Mac recovery requires the owner to confirm station cleanup and inspection"
            )
        if not self.vm.network.ready() or not self.vm._running():
            raise RequestRefused("Start the isolated VM before recovering its Mac station")
        with StationLease.recorded(self) as lease:
            if lease is None:
                if not _verified_dirty_marker(self.root / DIRTY_MARKER):
                    return {"status": "ok", "clean": True, "recovered": False}
                return {
                    "status": "ok",
                    "clean": False,
                    "recovered": False,
                    "message": "No lease record to verify against; replace the firm",
                }
            result = lease.clear(self._inspect)
            if result["checks"]["access_revoked"]["key_present"] is True:
                # Recovery removes nothing; only a release's cleanup removes the key.
                result = {**result, "message": (
                    "The lease's key is still installed: the lease was never released. "
                    f"Run mac-session-reset --station {self.station}, which releases it, "
                    "then recover if the station is still dirty"
                )}
            return {"status": "ok", "recovered": result["clean"], **result}

    def _inspect(self, record):
        """Recovery's check of the station against ``record``; it terminates nothing.

        The helper verifies and clears its own ledger, and the station reclaims only once
        the four checks hold, so a station not yet verified stopped is never touched.
        Clean needs every check and the reclaim itself confirmed.
        """
        verify = self._verify(record)
        try:
            desktop = self._preflight(record)
        except (SandboxError, *HOST_FAILURES) as exc:
            desktop = {"ready": False, "clean": False, "apps": None, "error": str(exc)}
        checks = self._checks(
            key_present=verify["key_present"],
            sessions=verify["sessions"],
            sweep=verify,
            mounted=verify["drive_mounted"],
            desktop=desktop,
            revoked=self.revoke(record["lease_id"]),
        )
        reclaim = None
        if all(check["ok"] for check in checks.values()):
            try:
                reclaim = self._station_rpc("station-reclaim", timeout=RECLAIM_RPC_TIMEOUT)
            except (SandboxError, *HOST_FAILURES):
                reclaim = None
            # The reclaim's refusal of a mounted drive is newer than the verify above.
            mounted = _drive_mounted({"mounted": verify["drive_mounted"]}, reclaim)
            checks["drive_detached"] = {"ok": mounted is False, "mounted": mounted}
        return {
            "clean": all(check["ok"] for check in checks.values()) and reclaim is not None,
            "checks": checks,
            "disk": _disk_reading(self.vm),
            "disk_reclaimed": _reclaimed_bytes(reclaim),
            "reclaim": _reclaim_evidence(reclaim),
        }

    # ---- helper relay -----------------------------------------------------------

    def _ensure_session(self):
        """Return guest readiness, converting transport failures into not-ready evidence."""
        try:
            return self._station_rpc(
                "station-session-ensure", timeout=SESSION_ENSURE_RPC_TIMEOUT
            )
        except (SandboxError, *HOST_FAILURES) as exc:
            return {
                "station": self.station,
                "user": self.user,
                "uid": 501 + self.station,
                "ready": False,
                "created": False,
                "helper": None,
                "failure": "session_not_ready",
                "error": str(exc),
            }

    def _prepare_session(self):
        """Ensure the desktop and restate its awake settings as one readiness report."""
        result = self._ensure_session()
        if result.get("failure") == "login_blocked":
            # The account rejects its recorded password: the awake step would offer it
            # once more, and every boot would then count one failed login toward lockout.
            return {**result, "awake": None}
        try:
            awake = self._station_rpc("station-keep-awake")
        except (SandboxError, *HOST_FAILURES) as exc:
            return {
                **result,
                "ready": False,
                "failure": result.get("failure", "session_not_ready"),
                "awake": None,
                "error": str(exc),
            }
        # What the guest read back governs, not what the setter said: a desktop that
        # would still lock or sleep takes no lease.
        if not awake_settled(awake):
            return {**result, "ready": False, "failure": "session_not_ready", "awake": awake}
        return {**result, "awake": awake}

    @lifecycle()
    def ensure_session(self):
        """Ensure this desktop and awake settings, reporting failures as not ready."""
        with station_locks(self.firm_locks, (self.station,)):
            return self._prepare_session()

    @lifecycle()
    def session_reset(self):
        """Reset this desktop and attest cleanup of any retained lease baseline."""
        with StationLease.recorded(self) as lease:
            if lease is None:
                if not _verified_dirty_marker(self.root / DIRTY_MARKER):
                    return self._reset_session()
                return {
                    "station": self.station,
                    "user": self.user,
                    "uid": 501 + self.station,
                    "ready": False,
                    "created": False,
                    "helper": None,
                    "reset": False,
                    "failure": "cleanup_baseline_missing",
                    "cleanup": {"clean": False, "errors": ["lease baseline is missing"]},
                }
            reset = {}

            def verify(record):
                revoked = self.revoke(record["lease_id"])
                reset.update(self._reset_session())
                cleanup = self._cleanup(record, revoked=revoked)
                return {**cleanup, "clean": cleanup["clean"] and reset.get("reset") is True}

            cleanup = lease.clear(verify)
            return {**reset, "cleanup": cleanup}

    def _reset_session(self):
        """Remove the station's lease key, then reset its desktop; a failure is not ready."""
        try:
            self._station_rpc("station-key-remove")
            return self._station_rpc("station-session-reset", timeout=SESSION_RESET_RPC_TIMEOUT)
        except (SandboxError, *HOST_FAILURES) as exc:
            return {"station": self.station, "ready": False, "reset": False,
                    "checks": {"session_reset": {"ok": False, "error": str(exc)}}}

    def connect(self, lease_id):
        """A bound helper relay for the held lease; the lease and lock are untouched.

        The binding names the lease, so a connection opened after an earlier one's
        deadline adopts the existing binding and its tracked applications.
        """
        lease = self._lease
        if lease is None or lease.lease_id != lease_id or lease.record is None:
            raise RequestRefused("The Mac lease is not held", code=LEASE_NOT_HELD)
        binding = self._binding(lease.record)
        connection = self._relay(binding)
        try:
            state = connection.request("status")
            if state.get("ready") is not True or state.get("environment") != "vm-session":
                raise HelperNotReady(
                    "The station helper is not ready: " + ", ".join(state.get("missing", []))
                )
            bound = connection.bind_lease()
            if bound.get("lease_bound") is not True:
                raise HelperNotReady(
                    "The station helper could not bind the lease: "
                    + bound.get("message", "the helper refused the lease binding")
                )
        except BaseException:
            connection.close()
            raise
        return connection

    def probe(self):
        """A status-only relay for owner checks; the caller holds the station lock.

        An owner check is often a CLI process that exits right after it, and nothing then
        closes a master it started: one it starts lasts a minute past its last channel.
        """
        return self._relay(
            self._binding({"role_id": "owner-probe", "lease_id": "owner-probe"}),
            recovery_only=True, persist="60",
        )

    @lifecycle()
    def helper_status(self):
        """Fresh helper readiness without a lease, for enrollment and diagnostics."""
        with station_locks(self.firm_locks, (self.station,)):
            connection = self.probe()
            try:
                return connection.request("status")
            finally:
                connection.close()

    @lifecycle()
    def awake_status(self):
        """The station's lock, sleep and screen-saver settings; refused during a lease."""
        with station_locks(self.firm_locks, (self.station,)):
            return self._station_rpc("station-awake-status")

    def _relay(self, binding, *, recovery_only=False, persist="yes"):
        # ssh.config is in the Mac's runtime: whichever VM that holds gets the relay. A
        # refusal is the runtime's, never the helper's: nothing has been sent anywhere.
        try:
            self.vm.paths.verify_runtime()
        except SandboxUnavailable as exc:
            raise HelperNotReady(str(exc)) from exc
        argv = [
            "/usr/bin/ssh",
            "-F",
            str(self.vm.ssh_config),
            "-T",
            "-oBatchMode=yes",
            # Every relay is a channel on one persistent connection into the guest, as
            # the firm's tunnels are: a fresh connection through Lima's forward of the
            # guest's ssh port has hung for twenty seconds at a time after bursts of
            # short connections, with the guest's sshd never seeing it. The master lives
            # in the Mac's runtime, owner-only; a relay's deadline ends its channel.
            # Every station shares it, so a release leaves it open and MacVM closes it
            # when the guest stops.
            "-oControlMaster=auto",
            f"-oControlPath={self.vm.socket_root / RELAY_MASTER}",
            f"-oControlPersist={persist}",
            "-oConnectTimeout=20",
            "-oServerAliveInterval=5",
            "-oServerAliveCountMax=6",
            "lima-mac",
            shlex.join([
                PYTHON, "-I", "-c",
                (ASSETS / "mac-station-relay.py").read_text(),
                str(self.station),
            ]),
        ]
        for attempt in range(1, RELAY_CONNECT_ATTEMPTS + 1):
            try:
                connection = StationConnection(
                    argv, binding, self.relay_seconds, recovery_only=recovery_only,
                    popen=self.vm.popen_factory or subprocess.Popen,
                )
            except OSError as exc:
                raise HelperNotReady(f"The station helper relay could not start: {exc}") from exc
            try:
                connection.wait_connected()
                return connection
            except RelayNotConnected:
                if attempt == RELAY_CONNECT_ATTEMPTS:
                    raise
                time.sleep(RELAY_CONNECT_RETRY_SECONDS)


class StationConnection:
    """Bounded JSON RPC over authenticated SSH, with a non-renewable connection deadline.

    The deadline bounds the connection. The helper keeps the lease state identified by
    ``binding`` until a release, so the next connection adopts it.
    """

    def __init__(self, argv, binding, relay_seconds, *, recovery_only=False,
                 popen=subprocess.Popen):
        self.recovery_only = recovery_only
        self.binding = dict(binding)
        self.relay_seconds = relay_seconds
        self.deadline = time.monotonic() + relay_seconds
        self.lock = threading.RLock()
        self.buffer = bytearray()
        self.closed = False
        # What ssh and the relay say about a failure, read only when one is reported.
        self.errors = tempfile.TemporaryFile()
        try:
            self.process = popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self.errors,
                bufsize=0,
            )
        except BaseException:
            self.errors.close()
            raise
        try:
            os.set_blocking(self.process.stdin.fileno(), False)
            os.set_blocking(self.process.stdout.fileno(), False)
            self.timer = threading.Timer(relay_seconds, self.close)
            self.timer.daemon = True
            self.timer.start()
        except BaseException:
            self.process.kill()
            self.process.wait()
            self.process.stdin.close()
            self.process.stdout.close()
            self.errors.close()
            raise

    def wait_connected(self):
        """Read the relay's first line, which says it reached the helper.

        Until then a failure is the connection's, ssh or the relay's socket, and nothing
        has been asked of the helper; the caller may connect again.
        """
        deadline = time.monotonic() + RELAY_CONNECT_SECONDS
        unreachable = "Station helper unreachable"
        with self.lock:
            try:
                while b"\n" not in self.buffer:
                    self._wait(deadline=deadline)
                    chunk = os.read(self.process.stdout.fileno(), 65536)
                    if not chunk:
                        raise OSError("Station relay ended before connecting")
                    self.buffer.extend(chunk)
                    if len(self.buffer) > MAX_RESPONSE:
                        raise OSError("Station helper response exceeds limit")
            except OSError as exc:
                raise self._broken(RelayNotConnected, unreachable, exc) from exc
            line, _, self.buffer = self.buffer.partition(b"\n")
            try:
                announced = json_value(line) == {"relay": "connected"}
            except ValueError:  # not JSON at all
                announced = False
            if not announced:
                raise self._broken(
                    RelayNotConnected, unreachable, "Station relay did not announce its connection"
                )

    def _broken(self, kind, what, why):
        """``kind`` saying ``what`` failed and ``why``, with what ssh and the relay said
        about it; the connection is closed first, so nothing more is asked on it."""
        said = self._error_output()
        self.close()
        return kind(f"{what}: {why}" + (f" ({said})" if said else ""))

    def _error_output(self):
        try:
            self.errors.seek(0, os.SEEK_END)
            size = self.errors.tell()
            self.errors.seek(max(0, size - 1024))
            return self.errors.read().decode("utf-8", "replace").strip()
        except OSError:
            return ""

    def usable(self):
        return (
            not self.closed
            and self.process.poll() is None
            and time.monotonic() < self.deadline
        )

    def _wait(self, *, write=False, deadline):
        remaining = min(deadline, self.deadline) - time.monotonic()
        if remaining <= 0:
            raise OSError("Helper request or relay connection deadline exceeded")
        stream = self.process.stdin if write else self.process.stdout
        readable, writable, _ = select.select(
            [] if write else [stream], [stream] if write else [], [], remaining
        )
        if not (writable if write else readable):
            raise OSError("Helper request or relay connection deadline exceeded")

    def bind_lease(self):
        return self.request("bind_lease", **self.binding)

    def request(self, op: str, **arguments):
        if op not in OPERATIONS or {"id", "op"} & arguments.keys():
            raise ValueError("Invalid helper operation")
        if self.recovery_only and op not in RECOVERY_OPERATIONS:
            raise ValueError("Recovery connection permits only status, list_apps or release")
        with self.lock:
            if self.closed:
                raise SandboxUnavailable("Relay connection ended")
            if op == "bind_lease":
                if arguments != self.binding:
                    raise ValueError("Helper lease binding does not match its lease")
                arguments = {**self.binding, "duration_seconds": self.relay_seconds}
            request_id = uuid4().hex
            encoded = (
                json.dumps({"id": request_id, "op": op, **arguments}, allow_nan=False).encode()
                + b"\n"
            )
            if len(encoded) > MAX_REQUEST:
                # The holder's own request, refused before anything is sent.
                raise RequestRefused("Helper request exceeds 64 KiB")
            deadline = time.monotonic() + (
                STATUS_SECONDS if op == "status" else REQUEST_SECONDS
            )
            failed = "Helper operation failed; outcome may be unknown"
            try:
                pending = memoryview(encoded)
                while pending:
                    self._wait(write=True, deadline=deadline)
                    count = os.write(self.process.stdin.fileno(), pending)
                    if not count:
                        raise OSError("Station helper disconnected")
                    pending = pending[count:]
                while b"\n" not in self.buffer:
                    self._wait(deadline=deadline)
                    chunk = os.read(self.process.stdout.fileno(), 65536)
                    if not chunk:
                        raise OSError("Station helper disconnected")
                    self.buffer.extend(chunk)
                    if len(self.buffer) > MAX_RESPONSE:
                        raise OSError("Station helper response exceeds limit")
            except OSError as exc:
                raise self._broken(SandboxUnavailable, failed, exc) from exc
            line, _, self.buffer = self.buffer.partition(b"\n")
            # The station's session is the role's: its helper's reply is untrusted.
            try:
                response = json_value(line)
            except ValueError as exc:
                raise self._broken(SandboxUnavailable, failed, exc) from exc
            ok = flag(response, "ok")
            if text(response, "id") != request_id or ok is None:
                raise self._broken(SandboxUnavailable, failed, "Helper response identity mismatch")
            value = mapping(response, "result" if ok else "error")
            if value is None:
                raise self._broken(SandboxUnavailable, failed, "Invalid helper response")
            if ok:
                # What the helper answered is read as the shape it has for ``op``.
                try:
                    return {**checked(HELPER_RESULTS, op, value, arguments), "status": "ok"}
                except SandboxUnavailable as exc:
                    raise self._broken(SandboxUnavailable, failed, exc) from exc
            return {
                "status": "unavailable",
                "reason": text(value, "code") or "helper_error",
                "message": text(value, "message") or "Station helper rejected the operation",
            }

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            self.timer.cancel()
            # EOF makes the guest relay disconnect. The helper keeps the lease state
            # the binding names, so the applications it tracks stay open until a release.
            self.process.stdin.close()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            finally:
                self.process.stdout.close()
                self.errors.close()
