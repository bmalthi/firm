"""Host filesystem checks and operations shared by the sandbox and runtime."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import json
import os
import secrets
import shlex
import shutil
import stat
import tempfile
from pathlib import Path

from .errors import RequestRefused

# Everything Firm keeps in /private/tmp sits under this one directory: the short Lima
# runtimes and the Mac image build workspaces, both there only because Darwin's socket
# paths must be short. /private/tmp is world-writable and private_directory below checks
# only the leaf it is given, so each user validates this directory before creating
# anything inside it.
TEMP_PARENT = Path("/private/tmp") / f"firm-{os.getuid()}"
TEXT_FILE_LIMIT = 1024 * 1024
# A private record is opened, never resolved: a link at its name is refused rather than
# followed, a FIFO or device cannot block the read, and every check is made on what
# was opened, so nothing can be swapped in between the check and the read.
PRIVATE_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
# <copyfile.h>: copy the data, and keep holes as holes so a sparse VM disk stays sparse.
COPYFILE_DATA = 1 << 3
COPYFILE_DATA_SPARSE = 1 << 27


class UnsafePrivateFile(RequestRefused):
    """A private record that is a link, not a regular file, not this user's, writable by
    others, or over its size limit.

    A refusal like ``UnsafeDirectory``: nothing was read from it. Callers let it pass
    as it is; a record that is safe but malformed is a ``ValueError`` instead.
    """


def _read_bounded(descriptor: int, limit: int | None) -> bytes:
    """Up to ``limit + 1`` bytes, so the caller can tell a file over its limit."""
    chunks = []
    remaining = None if limit is None else limit + 1
    while remaining is None or remaining:
        chunk = os.read(descriptor, 64 * 1024 if remaining is None else min(64 * 1024, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        if remaining is not None:
            remaining -= len(chunk)
    return b"".join(chunks)


def _decode(data: bytes, path: Path) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{path} must be valid UTF-8") from None


def read_text_file(path: Path, *, limit: int = TEXT_FILE_LIMIT) -> str:
    """Read a bounded UTF-8 regular file without blocking on special files.

    For the owner's own configuration, which may be a link to wherever they keep it;
    Firm's private state is read with ``read_private_text`` instead.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"{path} must be a regular file")
        data = _read_bounded(descriptor, limit)
    finally:
        os.close(descriptor)
    if len(data) > limit:
        raise ValueError(f"{path} exceeds {limit} bytes")
    return _decode(data, path)


def read_private_text(path: Path, *, limit: int | None = TEXT_FILE_LIMIT) -> str:
    """Read one of Firm's private UTF-8 records: an owner-controlled regular file, not a link.

    Raises ``UnsafePrivateFile`` (a ``RequestRefused``) for anything else,
    ``FileNotFoundError`` when it is absent, and ``ValueError`` when it is not UTF-8.
    ``limit=None`` reads it whole.
    """
    return _decode(read_private_bytes(path, limit=limit), path)


def read_private_bytes(path: Path, *, limit: int | None = TEXT_FILE_LIMIT) -> bytes:
    """``read_private_text``'s checks and refusals, returning the record's bytes as kept."""
    try:
        descriptor = os.open(path, PRIVATE_READ)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UnsafePrivateFile(f"Unsafe host record: {path} must not be a link") from None
        raise
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o022
        ):
            raise UnsafePrivateFile(
                f"Unsafe host record: {path} must be an owner-controlled regular file"
            )
        if limit is not None and info.st_size > limit:
            raise UnsafePrivateFile(f"Unsafe host record: {path} exceeds {limit} bytes")
        data = _read_bounded(descriptor, limit)
    finally:
        os.close(descriptor)
    if limit is not None and len(data) > limit:
        raise UnsafePrivateFile(f"Unsafe host record: {path} exceeds {limit} bytes")
    return data


def read_private_json(path: Path, *, limit: int = TEXT_FILE_LIMIT):
    """``read_private_text`` decoded as JSON; malformed JSON raises ``ValueError``."""
    return json.loads(read_private_text(path, limit=limit))


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Publish ``data`` at ``path`` as an owner-only file, whole or not at all.

    The new contents are written and synced in a ``0600`` file created beside ``path``,
    then renamed over it, so a reader sees the old file or the new one and never
    another user's view of either.
    """
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".new"
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def create_if_absent(path: Path, data: bytes) -> bool:
    """Create ``path`` as an owner-only file holding ``data`` unless it already exists.

    The data is written and synced in a ``0600`` file beside ``path`` and then linked
    into place, so ``path`` appears whole or not at all and a concurrent creator's file
    is never replaced. Returns ``False`` when ``path`` already existed.
    """
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".new"
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            return False
        return True
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, value, *, indent: int | None = None) -> None:
    atomic_write_text(path, json.dumps(value, indent=indent))


class UnsafeDirectory(RequestRefused):
    """A private directory that is a link, not a directory, not this user's, or open to
    other users.

    A refusal like a busy lock: the request does not apply to the host's state as it
    is, and nothing was read or written through the directory.
    """


def private_directory(path: Path, *, create: bool = True, others_may_read: bool = False) -> bool:
    """Firm's one policy for its host directories: tighten only what it creates.

    Every host directory Firm keeps is made or checked here. With ``create``, a missing
    ``path`` and any missing parents are made owner-only (``0700``). Whatever already
    exists is checked and never changed: ``path`` itself, unfollowed, must be a real
    directory of this user with no group or other permission, so a link at ``path`` is
    refused rather than followed. Only the leaf is checked; an existing parent is left
    as it is. ``others_may_read`` is for a directory that only holds private ones, such
    as the owner's folder of firms: there others may read and search, never write.
    Returns whether ``path`` exists (always true with ``create``); raises
    ``UnsafeDirectory`` for anything else. A non-directory in the way of ``create``
    raises ``FileExistsError`` from the attempt to make it.
    """
    path = Path(path)
    if create:
        _make_owner_only(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        if create:
            raise
        return False
    shared = 0o022 if others_may_read else 0o077
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & shared:
        others, fix = ("write", "go-w") if others_may_read else ("read or write", "700")
        raise UnsafeDirectory(
            f"Unsafe host state directory: {path} must be a real directory of the current "
            f"user that no one else can {others}; fix it with "
            f"`chmod {fix} {shlex.quote(str(path))}`, then retry"
        )
    return True


def _make_owner_only(path: Path) -> None:
    """``mkdir -p`` in which each directory made is ``0700``; what exists is left as it is.

    ``Path.mkdir(parents=True)`` would make the parents at the default mode instead.
    """
    try:
        os.mkdir(path, 0o700)
    except FileNotFoundError:
        if path.parent == path:
            raise
        _make_owner_only(path.parent)
        _make_owner_only(path)
    except FileExistsError:
        # A directory, or a link to one, is the caller's to check unfollowed.
        if not path.is_dir():
            raise


def _fcopyfile(source_fd: int, destination_fd: int) -> None:
    copy = ctypes.CDLL(None, use_errno=True).fcopyfile
    copy.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    if copy(source_fd, destination_fd, None, COPYFILE_DATA | COPYFILE_DATA_SPARSE):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def copy_file(source, destination):
    """Copy one regular file to the new path ``destination``, holes, mode and times kept.

    The copy is synced before it returns, so the caller may then remove the source. A
    source that is not a regular file is refused (``RequestRefused``) before anything is
    created.
    """
    source_fd = os.open(source, PRIVATE_READ)
    try:
        if not stat.S_ISREG(os.fstat(source_fd).st_mode):
            raise RequestRefused(f"Cannot copy a special file: {source}")
        destination_fd = os.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            _fcopyfile(source_fd, destination_fd)
            os.fsync(destination_fd)
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)
    shutil.copystat(source, destination, follow_symlinks=False)
    return destination


def move_durably(source: Path, destination: Path) -> None:
    """``os.replace(source, destination)``, kept to the same outcomes across volumes.

    Across volumes (``EXDEV``) a regular file replaces a missing or existing regular
    file, and a directory replaces a missing or empty owner-controlled directory;
    anything else is refused (``RequestRefused``) before the source is touched, as is a
    special file anywhere in a directory being copied. The copy keeps a sparse
    disk sparse, is synced, and is published by one rename beside the destination,
    so a failure leaves the source whole and the destination as it was.
    """
    try:
        os.replace(source, destination)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    source_info = source.lstat()
    try:
        existing = destination.lstat()
    except FileNotFoundError:
        existing = None
    if stat.S_ISREG(source_info.st_mode):
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise RequestRefused(f"Destination already exists: {destination}")
    elif stat.S_ISDIR(source_info.st_mode):
        if existing is not None and (
            not stat.S_ISDIR(existing.st_mode)
            or existing.st_uid != os.getuid()
            or existing.st_mode & 0o022
            or any(destination.iterdir())
        ):
            raise RequestRefused(f"Destination already exists: {destination}")
    else:
        raise RequestRefused(f"Cannot move a special file: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if stat.S_ISREG(source_info.st_mode):
        staging = destination.parent / f".{destination.name}.{secrets.token_hex(8)}.new"
        try:
            copy_file(source, staging)
            os.replace(staging, destination)
        except BaseException:
            staging.unlink(missing_ok=True)
            raise
        _sync_directory(destination.parent)
        source.unlink()
        return
    staging = Path(tempfile.mkdtemp(dir=destination.parent, prefix=f".{destination.name}."))
    try:
        shutil.copytree(
            source, staging, symlinks=True, copy_function=copy_file, dirs_exist_ok=True
        )
        # rename(2) replaces an empty directory, so a destination that gained an entry
        # since the check above is refused here rather than overwritten.
        os.replace(staging, destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    _sync_directory(destination.parent)
    shutil.rmtree(source)


def _sync_directory(path: Path) -> None:
    """Flush ``path``'s entries to stable storage, so a rename into it survives power loss
    before anything is deleted on the strength of it."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        full_fsync = getattr(fcntl, "F_FULLFSYNC", None)
        if full_fsync is None:
            os.fsync(fd)
        else:
            fcntl.fcntl(fd, full_fsync)
    finally:
        os.close(fd)


def remove_directory(parent: Path, name: str) -> None:
    if not shutil.rmtree.avoids_symlink_attacks:
        # Never true on Darwin or Linux: a platform the sandbox does not run on, not a
        # failure of any operation.
        raise RuntimeError("This platform lacks symlink-safe directory deletion")
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        shutil.rmtree(name, dir_fd=fd)
    finally:
        os.close(fd)
