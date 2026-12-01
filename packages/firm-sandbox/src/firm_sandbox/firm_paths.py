"""The firm directory: one value for a firm's root, its ``durable/`` state, its lock
directory, its sandbox configuration and its ID.

Every entry point that reads or writes a firm's state on the host holds a
``FirmDirectory`` first, and the value exists only once its directories have passed the
host's one private-directory policy (``host_paths.private_directory``). The layout's
names below are spelled only here; ``models.Config`` takes them from here too.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

from .errors import RequestRefused
from .host_paths import UnsafeDirectory, private_directory

DURABLE = "durable"
DATABASE = "firm.sqlite3"
LOCKS = "locks"
# The owner's sandbox configuration, in the firm directory beside ``durable/``.
CONFIG = "sandbox.toml"
# The runtime's host locks in ``locks/``, each taken through ``locking``. The execution
# host holds HOST_LOCK for as long as it runs, and whatever must not meet a running host
# (an export that boots the VM, a discard, a delete) takes it; a launcher holds
# LAUNCH_LOCK while it finds or starts the one host.
HOST_LOCK = "host.lock"
LAUNCH_LOCK = "launch.lock"


def firm_identifier(value: str) -> str:
    """The firm ID grammar, for both packages: at most 64 lowercase letters and digits
    in runs joined by single ``-`` or ``_``. Returns ``value``; raises ``ValueError``."""
    if (
        not isinstance(value, str)
        or len(value) > 64
        or not re.fullmatch(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", value)
    ):
        raise ValueError(
            "Firm IDs must use at most 64 lowercase letters/digits with single - or _ separators"
        )
    return value


class UnsafeFirmDirectory(RequestRefused):
    """A firm root, ``durable/`` or ``locks/`` that is missing, a link, not a directory,
    not this user's, or open to other users.

    The owner's refusal, as ``UnsafeDirectory`` is for any other host directory: nothing
    was read or written through it. ``problem`` names the directory; ``action`` is what
    the owner can do about it.
    """

    def __init__(self, label: str, path: Path):
        self.path = path
        self.problem = f"{label} must be a real, private, owner-only directory: {path}"
        self.action = (
            "Use a real directory owned by the current user, then make it owner-only "
            f"with `chmod 700 {shlex.quote(str(path))}`."
        )
        super().__init__(f"{self.problem}. {self.action}")


def default_firm_id(directory: Path) -> str:
    """The ID a firm in ``directory`` takes when none is given: its name, lower-cased.

    Raises ``ValueError`` with the wording to show the owner when that name cannot be a
    firm ID, so no caller advises an ID the loader would refuse. Pure: nothing is read.
    """
    name = Path(directory).expanduser().resolve().name
    try:
        return firm_identifier(name.lower())
    except ValueError:
        raise ValueError(
            f"the firm directory name {name!r} cannot be used as a firm ID: use at most 64 "
            "letters and digits, separated by single hyphens or underscores"
        ) from None


def config_file(directory: Path) -> Path:
    """The sandbox configuration of the firm in ``directory``: ``FirmDirectory.config``
    for a directory not held as one, such as a firm whose files are still being written.
    Pure: nothing is read or checked."""
    return Path(directory) / CONFIG


class FirmDirectory:
    """A firm's directory, checked as the value is made: ``FirmDirectory(path)``.

    The root, ``durable/`` and ``locks/`` each follow the private-directory policy: a
    real directory of this user with no group or other permission, checked unfollowed
    and never changed, so a ``durable`` or ``locks`` link is refused before anything
    reads, writes or locks through it. Without ``create`` nothing is written: the root
    must exist and the other two may not yet. With ``create`` whichever is missing is
    made owner-only. Raises ``UnsafeFirmDirectory`` otherwise.
    """

    __slots__ = ("root",)

    def __init__(self, path: Path, *, create: bool = False):
        root = Path(path).expanduser().absolute()
        for directory, label in (
            (root, "Firm directory"),
            (root / DURABLE, "Firm durable directory"),
            (root / LOCKS, "Firm lock directory"),
        ):
            try:
                exists = private_directory(directory, create=create)
            except (UnsafeDirectory, FileExistsError):
                raise UnsafeFirmDirectory(label, directory) from None
            if not exists and directory == root:
                raise UnsafeFirmDirectory(label, directory)
        # The root itself is no link, so resolving it changes only how its ancestors
        # are spelled.
        self.root = root.resolve()

    def __repr__(self) -> str:
        return f"FirmDirectory({str(self.root)!r})"

    @property
    def durable(self) -> Path:
        """The firm's persistent state: the runtime database and the sandbox's records."""
        return self.root / DURABLE

    @property
    def database(self) -> Path:
        return self.durable / DATABASE

    @property
    def locks(self) -> Path:
        """The firm's host locks, beside ``durable/``, each taken through ``locking``."""
        return self.root / LOCKS

    @property
    def config(self) -> Path:
        """The owner's sandbox configuration; it may be a link to wherever they keep it."""
        return config_file(self.root)

    @property
    def default_firm_id(self) -> str:
        """``default_firm_id`` of this directory."""
        return default_firm_id(self.root)


def holds_durable_entry(path: Path) -> bool:
    """Whether ``path`` has a ``durable`` entry of any kind, a link included.

    For telling a directory ``FirmDirectory`` refused that was meant as a firm from one
    that never was. Only the entry itself is looked at: nothing is followed or written.
    """
    return os.path.lexists(Path(path) / DURABLE)
