"""Filesystem ownership checks for firm state."""

import os
import stat
from pathlib import Path


def require_owner_directory(
    path: Path, label: str, *, missing_ok: bool = False, private: bool = False
) -> bool:
    """Require ``path`` itself, unfollowed, to be a directory the current user owns.

    No group or other write bit may be set; with ``private`` no group or other bit at all.
    Return whether it exists: a missing path is allowed only with ``missing_ok``. Raise
    ValueError naming ``label`` otherwise.
    """
    kind = "private, owner-only" if private else "owner-controlled"
    try:
        details = Path(path).lstat()
    except FileNotFoundError:
        if missing_ok:
            return False
        raise ValueError(f"{label} must be a real, {kind} directory") from None
    if (
        not stat.S_ISDIR(details.st_mode)
        or details.st_uid != os.getuid()
        or details.st_mode & (0o077 if private else 0o022)
    ):
        raise ValueError(f"{label} must be a real, {kind} directory")
    return True


def validate_firm_directories(directory: Path) -> bool:
    """Require the firm root and any existing durable parent to be real owner dirs.

    Return whether ``durable/`` exists. This runs before inspecting database contents so
    a durable symlink cannot redirect writes to another tree.
    """
    directory = Path(directory)
    durable = directory / "durable"
    require_owner_directory(directory, "Firm directory")
    return require_owner_directory(durable, "Firm durable directory", missing_ok=True)
