"""The host side of the Linux guest's export: unpack its tar stream, and nothing more.

The guest's files are role-written. Every write here is made relative to a directory
descriptor this module opened itself with ``O_NOFOLLOW``, so nothing the stream sends is
ever followed, and every new entry is created exclusively, so nothing is overwritten. The
host volume answers every naming question: whether a later name is the same as an earlier
one (case, Unicode normalization, folds a newer Unicode version added) and whether it can
store a name at all. A member that cannot be stored is refused and listed with a short
reason; only a volume that cannot take more, or a stream tarfile cannot read or whose
member header is larger than any the guest writes, fails the export. Whether the
archive was whole is the guest's exit status to say.
"""

from __future__ import annotations

import errno
import os
import tarfile
from pathlib import Path

from .errors import SandboxUnavailable
from .linux_vm_guest import EXPORT_MAX_DEPTH

DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
CHUNK = 1024 * 1024
BLOCK = 512  # a tar archive's unit: each member's data is padded to whole blocks
# What one header read may take from the stream beyond the rest of the member before it:
# the header block, the pax records or GNU long names before it (a path and a link
# target, each at most a few KiB from the guest's walker) and the one record tarfile
# reads ahead. tarfile holds an extended header whole while it parses it, so this is
# what bounds the host's memory against a header of whatever size the guest names.
HEADER_ALLOWANCE = 1024 * 1024
# Not one member's fault: every member after it would fail the same way.
FATAL = frozenset({errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EMFILE, errno.ENFILE})
# Errors from a member's own name or values; a fatal errno among them stops the export.
MEMBER_ERRORS = (OSError, ValueError, OverflowError)


class StreamBroken(SandboxUnavailable):
    """The stream ended inside a member or is not a tar archive."""


class VolumeFailed(SandboxUnavailable):
    """The host volume, or this process, cannot take the rest of the export."""


class _Refused(Exception):
    def __init__(self, reason: str):
        self.reason = reason


def unpack(stream, destination: Path, trees: tuple[str, ...]) -> list[dict]:
    """Unpack the tar ``stream`` under ``destination``; return the refused members.

    Only regular files (not sparse ones), directories and links under the named ``trees``
    are kept. A link
    must be relative and may climb only at its start and no higher than ``destination``,
    so no chain of links resolves outside it. Each refusal is ``{"name", "reason"}``,
    with a name that is not UTF-8 escaped so it prints. Directory times are applied once
    every member is in, deepest first. The stream is read to its end.
    """
    path_max = os.pathconf(destination, "PC_PATH_MAX")
    root = os.open(destination, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    tree = _Tree(root, len(os.fsencode(destination)) + 1, path_max)
    source = _Source(stream)
    try:
        try:
            # Opening the stream reads its first header; next() reads each later one.
            with _header(source, lambda: tarfile.open(fileobj=source, mode="r|")) as archive:
                member = None
                while (member := _header(source, archive.next, member)) is not None:
                    tree.add(archive, member, trees)
            while stream.read(CHUNK):
                pass  # the archive's trailing record padding
        except tarfile.TarError as exc:  # a member's data ended early
            raise StreamBroken(f"export stream is unreadable: {exc}") from exc
        tree.set_directory_times()
    finally:
        tree.close()
    return tree.refused


class _Source:
    """The caller's stream as tarfile reads it: what it served, what the stream itself
    raised, and while a header is read (``budget`` not None), how much more it may serve.
    """

    def __init__(self, stream):
        self.stream, self.failure = stream, None
        self.served, self.budget = 0, None

    def read(self, size=-1):
        try:
            data = self.stream.read(size)
        except BaseException as exc:
            self.failure = exc
            raise
        self.served += len(data)
        if self.budget is not None:
            self.budget -= len(data)
            if self.budget < 0:
                raise StreamBroken("export stream sent a member header larger than any "
                                   "the guest writes")
        return data


def _header(source: _Source, read, previous: tarfile.TarInfo | None = None):
    """What ``read`` returns as it reads one member's header from ``source``.

    A header is the guest's bytes parsed by tarfile, which raises more than TarError
    for some it cannot parse (a malformed GNU sparse map raises ValueError). Whatever
    it raises here, no member can be read from this point: the stream is broken. What
    the caller's stream raised is the caller's, and passes unchanged.

    The read may take from the stream what is left of the ``previous`` member's data,
    which tarfile skips, and ``HEADER_ALLOWANCE`` more. Only a regular file's data is
    in the stream for tarfile to skip; any other member's size is a claim, and a sparse
    member's is the size it claims to expand to, so neither adds to the bound.
    """
    end = 0
    if previous is not None:
        end = previous.offset_data
        if previous.isreg() and not previous.issparse():
            end += -(-previous.size // BLOCK) * BLOCK
    source.budget = max(0, end - source.served) + HEADER_ALLOWANCE
    try:
        return read()
    except Exception as exc:
        if exc is source.failure or isinstance(exc, StreamBroken):
            raise
        raise StreamBroken(f"export stream is unreadable: {exc}") from exc
    finally:
        source.budget = None


def _printable(name: str) -> str:
    return os.fsencode(name).decode(errors="backslashreplace")


def _reason(exc: BaseException) -> str:
    if isinstance(exc, OSError) and exc.errno == errno.EEXIST:
        return "the host volume already holds this name"
    if isinstance(exc, OSError) and exc.errno in (errno.ENOTDIR, errno.ELOOP):
        return "under a link or a file"
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    return str(exc) or type(exc).__name__


def _link_stays_inside(parts: list[str], target: str) -> bool:
    """Whether a link at ``parts`` resolves inside the root, whatever its target holds.

    Each link lives in a real directory, so leading ``..`` climbs exactly; once a target
    descends, any later ``..`` would climb from wherever a link on the way pointed.
    """
    if not target or target.startswith("/") or "\0" in target:
        return False
    names = [name for name in target.split("/") if name not in ("", ".")]
    climbs = 0
    while climbs < len(names) and names[climbs] == "..":
        climbs += 1
    return ".." not in names[climbs:] and climbs < len(parts)


def _file_mode(mode: int) -> int:
    """The guest's permission bits, without set-id, sticky or group and other writes."""
    mode &= 0o755
    if not mode & 0o100:
        mode &= ~0o111
    return mode | 0o600


class _Tree:
    """The unpacked tree: its root descriptor, the last parent it opened, its refusals."""

    def __init__(self, root: int, prefix: int, path_max: int):
        self.root, self.prefix, self.path_max = root, prefix, path_max
        self.parent_parts, self.parent_fd = (), root
        self.directories: list[tuple[tuple[str, ...], float]] = []
        self.refused: list[dict] = []

    def close(self) -> None:
        self._drop_parent()
        os.close(self.root)

    def _drop_parent(self) -> None:
        if self.parent_fd != self.root:
            os.close(self.parent_fd)
        self.parent_parts, self.parent_fd = (), self.root

    def _parent(self, parts: tuple[str, ...]) -> int:
        """A descriptor for the real directory at ``parts``, made where it is missing.

        Never a link: ``O_NOFOLLOW`` refuses one, so does ``O_DIRECTORY`` a file. A name
        the volume takes as an existing directory's opens that directory.
        """
        if parts == self.parent_parts:
            return self.parent_fd
        self._drop_parent()
        fd = self.root
        try:
            for name in parts:
                try:
                    child = os.open(name, DIRECTORY, dir_fd=fd)
                except FileNotFoundError:
                    os.mkdir(name, 0o777, dir_fd=fd)
                    child = os.open(name, DIRECTORY, dir_fd=fd)
                if fd != self.root:
                    os.close(fd)
                fd = child
        except BaseException:
            if fd != self.root:
                os.close(fd)
            raise
        self.parent_parts, self.parent_fd = parts, fd
        return fd

    def _refuse(self, name: str, reason: str) -> None:
        self.refused.append({"name": _printable(name), "reason": reason})

    def _failed(self, name: str, exc: BaseException, *, note: str = "") -> None:
        if isinstance(exc, OSError) and exc.errno in FATAL:
            raise VolumeFailed(
                f"Export stopped at {_printable(name)}: {exc.strerror or exc}"
            ) from exc
        self._refuse(name, note + _reason(exc))

    def add(self, archive: tarfile.TarFile, member: tarfile.TarInfo, trees) -> None:
        try:
            parts = self._check(member, trees)
            parent, leaf = self._parent(tuple(parts[:-1])), parts[-1]
            if member.isdir():
                os.mkdir(leaf, 0o777, dir_fd=parent)
                self.directories.append((tuple(parts), member.mtime))
            elif member.issym():
                os.symlink(member.linkname, leaf, dir_fd=parent)
            else:
                self._write(archive, member, parent, leaf)
        except _Refused as refusal:
            self._refuse(member.name, refusal.reason)
        except MEMBER_ERRORS as exc:
            self._failed(member.name, exc)

    def _check(self, member: tarfile.TarInfo, trees) -> list[str]:
        parts = member.name.split("/")
        if {"", ".", ".."} & set(parts) or "\0" in member.name:
            raise _Refused("not a plain relative name")
        if parts[0] not in trees:
            raise _Refused("outside the exported trees")
        if len(parts) > EXPORT_MAX_DEPTH:
            raise _Refused("nested deeper than the export walks")
        if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE,
                               tarfile.SYMTYPE):
            raise _Refused("not a file, directory or link")
        if member.issparse():
            # The guest walker never writes one; its claimed size is whatever it says.
            raise _Refused("a sparse file")
        if len(parts) == 1 and not member.isdir():
            raise _Refused("a tree's root must be a directory")
        if member.issym() and not _link_stays_inside(parts, member.linkname):
            raise _Refused("link may point outside the export")
        if self.prefix + len(os.fsencode(member.name)) >= self.path_max:
            raise _Refused("path too long for the host to open")
        return parts

    def _write(self, archive, member, parent: int, leaf: str) -> None:
        fd = os.open(leaf, NEW_FILE, 0o600, dir_fd=parent)
        try:
            with open(fd, "wb") as target:
                source = archive.extractfile(member)
                while chunk := source.read(CHUNK):
                    target.write(chunk)
                target.flush()
                os.fchmod(target.fileno(), _file_mode(member.mode))
                os.utime(target.fileno(), (member.mtime, member.mtime))
        except BaseException:
            # Exclusively created a moment ago in this directory: the name is still ours.
            try:
                os.unlink(leaf, dir_fd=parent)
            except OSError:
                pass
            raise

    def set_directory_times(self) -> None:
        """Each directory's own time, once its members stopped changing it; deepest first."""
        for parts, mtime in sorted(self.directories, key=lambda item: -len(item[0])):
            try:
                os.utime(parts[-1], (mtime, mtime), dir_fd=self._parent(parts[:-1]),
                         follow_symlinks=False)
            except MEMBER_ERRORS as exc:
                self._failed("/".join(parts), exc, note="kept without its time: ")
