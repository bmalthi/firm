"""The failures the sandbox reports to its caller: one base and three named kinds.

Every operation the runtime and the owner's CLI call (runs, VM lifecycle, the file
server, the network policy, the Mac stations and their helper relays, and the guest
controllers' replies) fails with one of these. Each is raised where the fact is known,
never inferred later from a builtin's type:

``RunUnsettled``
    The guest answered, but this one run is not settled within the caller's bound: it
    is still running after a stop or a wait, or its cleanup did not finish. The VM and
    its control channel work; other runs are unaffected.
``SandboxUnavailable``
    The VM, its network boundary, its control channel or a host component the sandbox
    runs (a host command, the file server's forwards and ledger, the packet filter, a
    Mac station's helper relay) did not answer, or answered with something that is not
    a reply (a guest controller that failed rather than reply among them); or a VM did
    not come up or go down. Nothing is known about any run, and a
    request in flight may have committed.
``RequestRefused``
    The sandbox or its guest controller answered and refused the request: it does not
    apply to this run, role, station or firm in its current state. ``code`` names the
    refusal when a caller acts on which one it is: one of the sandbox's below, or on a
    guest controller's own refusal (``guest_control.GuestRefused``) only a code that
    controller defines (the Mac's ``BUSY``, Linux's ``UNSETTLED``).

An argument the caller built wrongly (a malformed identifier, a negative timeout) is
a programming error and stays a ``ValueError``, as any other bug stays what it is.
``SandboxError`` is a ``RuntimeError``, so a caller that reports every operational
failure alike still does.

Two helpers keep that sorting in one place: ``failing_as_unavailable`` names the host
failures of an operation whose every step is the sandbox's own, and ``Attempts`` runs
every step of a stop and reports what they left.
"""

import subprocess
from contextlib import contextmanager

# The Mac stations' refusal codes (``mac_station``). A lease or an owner operation holds
# the station; no station holds the lease a call names; an earlier lease left its record
# or dirty marker for a verified release or the owner's recovery; the Mac has no station
# account; the station's desktop session is not ready; a clean station is below its
# free-space floor after reclaiming (``mac_station.StationDiskFull`` carries the evidence).
STATION_BUSY = "station_busy"
LEASE_NOT_HELD = "lease_not_held"
NEEDS_RECOVERY = "needs_recovery"
NOT_ENROLLED = "not_enrolled"
SESSION_NOT_READY = "session_not_ready"
DISK_FULL = "disk_full"
# The file server's refusal of a path or name the owner or a role gave it: not a plain
# relative path, or outside what the caller may read.
INVALID_PATH = "invalid_path"
# A run of a Linux VM generation that was discarded: its run ID may name another run.
DISCARDED_GENERATION = "discarded_generation"


class SandboxError(RuntimeError):
    """A sandbox operation failed; the subclass says what is known."""


class RunUnsettled(SandboxError):
    """This run is still running or its cleanup unconfirmed while the VM still answers."""


class SandboxUnavailable(SandboxError):
    """The VM or its control channel did not answer; a sent request may have committed."""


class HelperNotReady(SandboxUnavailable):
    """A Mac station's desktop helper cannot take a request, and nothing was asked of it.

    The Mac's runtime could not be vouched for, so no relay was opened; the relay never
    reached the helper; or the helper answered that its desktop cannot serve a lease. A
    relay that fails once a request is on its way is plain ``SandboxUnavailable``: that
    request may or may not have run.
    """


class RequestRefused(SandboxError):
    """The sandbox or its guest controller refused the request."""

    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code


# What the host itself reports when a dependency the sandbox runs does not answer: a
# file, socket or process call that failed, or a child process that timed out. A
# failure of the sandbox's own making is raised as a named error where it is known.
HOST_FAILURES = (OSError, subprocess.SubprocessError)


@contextmanager
def failing_as_unavailable(what):
    """Report a host failure inside as this operation's ``SandboxUnavailable``.

    For an operation whose every step is the sandbox's own (booting or powering off a
    VM, reading the network policy, a tunnel, a Mac lease): a named error passes as
    itself, and a ``HOST_FAILURES`` one is ``SandboxUnavailable`` saying ``what``
    failed and why, the original chained as its cause. Anything else is a bug and
    passes unchanged, never reported as an outage. A refusal must be raised as
    ``RequestRefused`` before it gets here.
    """
    try:
        yield
    except HOST_FAILURES as exc:
        error = SandboxUnavailable(f"{what}: {exc}")
        for note in getattr(exc, "__notes__", ()):
            error.add_note(note)
        raise error from exc


class Attempts:
    """The steps of an operation that tries every one, whatever an earlier one raised.

    For a stop or a power-off, where a step left out is worse than a step that failed.
    Each step runs inside ``step()``, which keeps what it raised and lets the next one
    run. A failure is a ``SandboxError`` or one of ``HOST_FAILURES``; anything else is a
    defect, ``BaseException`` such as ``KeyboardInterrupt`` included, and is never filed
    as a failure. ``finish()``, once every step was attempted, raises the first defect
    as itself with every other one as a note on it; otherwise the failures together, as
    one ``SandboxUnavailable`` saying ``what`` and naming each (by the step's ``label``
    when it has one), the first its cause.

    Steps that clean up after an operation that failed (a failed boot's power-off, a
    failed start's or acquire's undo) finish ``after`` that failure: their failures are
    then a note on it rather than raised, so the operation's own failure is the one
    reported, and a defect among them still raises as itself.
    """

    def __init__(self, what: str):
        self.what = what
        self.failures: list[BaseException] = []
        self.defects: list[BaseException] = []
        self._said: list[str] = []

    @contextmanager
    def step(self, label: str | None = None):
        try:
            yield
        except (SandboxError, *HOST_FAILURES) as exc:
            self.failures.append(exc)
            self._said.append(str(exc) if label is None else f"{label}: {exc}")
        except BaseException as exc:  # Raised by finish(), once every step has run.
            self.defects.append(exc)

    def finish(self, *, after: BaseException | None = None) -> None:
        if self.defects:
            first = self.defects[0]
            for other in (*self.defects[1:], *self.failures):
                first.add_note(f"{self.what}; another step failed too: {other!r}")
            raise first
        if self.failures:
            said = f"{self.what}: " + "; ".join(self._said)
            if after is not None:
                after.add_note(said)
                return
            raise SandboxUnavailable(said) from self.failures[0]
