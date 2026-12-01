"""Host filesystem checks and operations shared by the sandbox and runtime."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import json
import os
import secrets
import shutil
import stat
import tempfile
from pathlib import Path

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


class UnsafePrivateFile(ValueError):
    """A private record that is a link, not a regular file, not this user's, writable by
    others, or over its size limit."""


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

    Raises ``UnsafePrivateFile`` for anything else, ``FileNotFoundError`` when it is
    absent, and ``ValueError`` when it is not UTF-8. ``limit=None`` reads it whole.
    """
    try:
        descriptor = os.open(path, PRIVATE_READ)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UnsafePrivateFile(f"{path} must not be a link") from None
        raise
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o022
        ):
            raise UnsafePrivateFile(f"{path} must be an owner-controlled regular file")
        if limit is not None and info.st_size > limit:
            raise UnsafePrivateFile(f"{path} exceeds {limit} bytes")
        data = _read_bounded(descriptor, limit)
    finally:
        os.close(descriptor)
    if limit is not None and len(data) > limit:
        raise UnsafePrivateFile(f"{path} exceeds {limit} bytes")
    return _decode(data, path)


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


def private_directory(path: Path) -> None:
    """Make ``path`` if missing, then require a real owner-only directory there.

    Only the leaf is checked, and it is checked unfollowed: a link at ``path`` is refused
    rather than followed. Raises ``RuntimeError`` for anything else.
    """
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError(f"Unsafe host state directory: {path}")


def _read_json(path: Path, *, limit: int = 4096) -> dict:
    try:
        value = read_private_json(path, limit=limit)
    except UnsafePrivateFile:
        raise RuntimeError(f"Unsafe host state record: {path}") from None
    except FileNotFoundError:
        raise
    except (OSError, ValueError):
        # An owner-owned record of mode 000 passes the checks and cannot be read.
        raise RuntimeError(f"Invalid host state record: {path}") from None
    if not isinstance(value, dict):
        raise RuntimeError(f"Invalid host state record: {path}")
    return value


def _pid(path: Path) -> int | None:
    try:
        value = int(read_private_text(path, limit=32).strip())
    except (FileNotFoundError, ValueError):
        return None
    return value if value > 1 else None


def _link(link: Path, target: Path) -> None:
    try:
        info = link.lstat()
    except FileNotFoundError:
        link.symlink_to(target, target_is_directory=True)
        return
    if stat.S_ISLNK(info.st_mode) and os.readlink(link) == str(target):
        return
    raise RuntimeError(f"{link} must be an exact link to this firm's durable VM state")


def _fcopyfile(source_fd: int, destination_fd: int) -> None:
    copy = ctypes.CDLL(None, use_errno=True).fcopyfile
    copy.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    if copy(source_fd, destination_fd, None, COPYFILE_DATA | COPYFILE_DATA_SPARSE):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _copy_file(source, destination):
    """Copy one regular file to the new path ``destination``, holes, mode and times kept.

    The copy is synced before it returns, so the caller may then remove the source.
    """
    source_fd = os.open(source, PRIVATE_READ)
    try:
        if not stat.S_ISREG(os.fstat(source_fd).st_mode):
            raise RuntimeError(f"Cannot move a special file: {source}")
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


def _move_durably(source: Path, destination: Path) -> None:
    """``os.replace(source, destination)``, kept to the same outcomes across volumes.

    Across volumes (``EXDEV``) a regular file replaces a missing or existing regular
    file, and a directory replaces a missing or empty owner-controlled directory;
    anything else is refused before the source is touched. The copy keeps a sparse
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
            raise RuntimeError("Destination already exists")
    elif stat.S_ISDIR(source_info.st_mode):
        if existing is not None and (
            not stat.S_ISDIR(existing.st_mode)
            or existing.st_uid != os.getuid()
            or existing.st_mode & 0o022
            or any(destination.iterdir())
        ):
            raise RuntimeError("Destination already exists")
    else:
        raise RuntimeError(f"Cannot move a special file: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if stat.S_ISREG(source_info.st_mode):
        staging = destination.parent / f".{destination.name}.{secrets.token_hex(8)}.new"
        try:
            _copy_file(source, staging)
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
            source, staging, symlinks=True, copy_function=_copy_file, dirs_exist_ok=True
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


def _transient_instance_entry(name: str) -> bool:
    return name in {
        "mnt", "sock", "ssh.config", "logs", "logs.previous", "logs.staging",
    } or name.endswith((".log", ".pid", ".sock"))


def remove_directory(parent: Path, name: str) -> None:
    if not shutil.rmtree.avoids_symlink_attacks:
        raise RuntimeError("This platform lacks symlink-safe directory deletion")
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        shutil.rmtree(name, dir_fd=fd)
    finally:
        os.close(fd)
