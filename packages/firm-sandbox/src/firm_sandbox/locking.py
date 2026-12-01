"""Host locks coordinate processes; they are not guest security boundaries.

Every host lock is a file in a private directory and is taken here, nowhere else:
``locked`` for the length of a block, ``hold`` for a lock kept across calls (a lease,
an execution host's lifetime), ``locked_if_free`` for one taken only when no one holds
it, and ``lifecycle_locked`` for the firm-wide lifecycle lock. Each holds a ``HeldLock``.
"""

import errno
import fcntl
import os
import stat
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .errors import RequestRefused
from .host_paths import private_directory

LIFECYCLE = "lifecycle"
_held = ContextVar("lifecycle_locks", default=())


class LockBusy(RequestRefused):
    """The lock stayed held by another operation for longer than the caller would wait."""


class UnsafeLock(RequestRefused):
    """A lock name that is a link, or not a regular file of this user's."""


class HeldLock:
    """One host lock this process holds until ``release``, or the end of a ``with`` block.

    Releasing twice is harmless; a lock is never taken again through the same value.
    """

    __slots__ = ("_descriptor",)

    def __init__(self, descriptor: int):
        self._descriptor = descriptor

    @property
    def held(self) -> bool:
        return self._descriptor is not None

    def release(self) -> None:
        descriptor, self._descriptor = self._descriptor, None
        if descriptor is not None:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


def _open(directory: Path, name: str, *, others_may_read: bool) -> int:
    """The lock file ``name`` in ``directory``, both made owner-only when missing.

    The directory follows the private-directory policy, so one that is a link or open
    to others is refused (``others_may_read`` as ``private_directory`` takes it). The
    file is never opened through a link, and what was opened must be a regular file of
    this user's: a lock name swapped for anything else would otherwise create, block on
    or lock whatever it names. Its mode is not checked; the directory keeps others out.
    """
    private_directory(directory, others_may_read=others_may_read)
    path = Path(directory) / name
    try:
        descriptor = os.open(
            path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600
        )
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UnsafeLock(f"Unsafe host lock: {path} is a link") from None
        if exc.errno == errno.EISDIR:
            raise UnsafeLock(f"Unsafe host lock: {path} is a directory") from None
        raise
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        os.close(descriptor)
        raise UnsafeLock(f"Unsafe host lock: {path} is not a regular file of the current user")
    return descriptor


def _take(directory, name, *, shared=False, timeout=None, others_may_read=False) -> HeldLock:
    """Open and lock ``name``; with ``timeout``, ``LockBusy`` rather than wait longer."""
    descriptor = _open(Path(directory), name, others_may_read=others_may_read)
    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    try:
        if timeout is None:
            fcntl.flock(descriptor, mode)
        else:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LockBusy(
                            "The firm is busy with a lifecycle operation; try again"
                        ) from None
                    time.sleep(0.02)
    except BaseException:
        os.close(descriptor)
        raise
    return HeldLock(descriptor)


def hold(
    directory: Path, name: str, *, timeout: float | None = None, others_may_read: bool = False
) -> HeldLock:
    """Take the exclusive host lock ``name`` in ``directory`` and keep it until released.

    For a lock held across calls rather than for a block. With ``timeout`` (``0`` for
    no wait at all), ``LockBusy`` is raised rather than waiting longer.
    """
    return _take(directory, name, timeout=timeout, others_may_read=others_may_read)


@contextmanager
def locked(
    directory: Path,
    name: str,
    *,
    shared: bool = False,
    timeout: float | None = None,
    others_may_read: bool = False,
):
    """Hold a host lock; with ``timeout``, raise ``LockBusy`` rather than wait longer.

    ``others_may_read`` is for a lock beside private directories rather than among a
    firm's private state: the host's base image cache, or an owner's credential.
    """
    with _take(
        directory, name, shared=shared, timeout=timeout, others_may_read=others_may_read
    ):
        yield


@contextmanager
def locked_if_free(directory: Path, name: str):
    """Hold an exclusive host lock only if no one holds it now; yields whether it does."""
    try:
        lock = hold(directory, name, timeout=0)
    except LockBusy:
        yield False
        return
    with lock:
        yield True


@contextmanager
def lifecycle_locked(locks: Path, *, exclusive: bool = False, timeout: float | None = None):
    """Hold the firm-wide lifecycle lock in ``locks``, the firm's lock directory.

    Every lifecycle operation of the firm, on either VM or on the whole firm, takes
    this one lock. A call nested in an operation that already holds it proceeds
    without locking again; a shared holder cannot upgrade to exclusive. With
    ``timeout`` the wait is bounded and ``LockBusy`` raised past it.
    """
    # Resolved, so two spellings of one directory (a link, a relative path) are one lock
    # to the nesting check below rather than a self-deadlock. The lock itself is taken
    # as named, where a link is refused.
    path = Path(locks).resolve() / LIFECYCLE
    held = _held.get()
    for other, writer in held:
        if other == path:
            if exclusive and not writer:
                raise RuntimeError("Cannot upgrade a lifecycle lock")
            yield
            return
    bound = {} if timeout is None else {"timeout": timeout}
    with locked(Path(locks), LIFECYCLE, shared=not exclusive, **bound):
        token = _held.set((*held, (path, exclusive)))
        try:
            yield
        finally:
            _held.reset(token)
