"""The firm's runtime ID in its identity file, validated with owner-only host record checks."""

from __future__ import annotations

import json
import re
import secrets
from pathlib import Path

from .errors import RequestRefused
from .host_paths import create_if_absent, read_private_json

# runtime_id identifies this firm's sandbox installation and is the only key. A file
# that is not the owner's, or not this shape, refuses the firm until the owner looks.
REQUIRED_KEYS = {"runtime_id"}


def _read_json(path: Path, *, limit: int = 256 * 1024) -> dict:
    try:
        value = read_private_json(path, limit=limit)
    except ValueError:
        raise RequestRefused(f"Invalid firm identity file: {path}") from None
    if not isinstance(value, dict):
        raise RequestRefused(f"Invalid firm identity file: {path}")
    return value


def _validate(value: dict, path: Path) -> str:
    runtime_id = value.get("runtime_id")
    if (
        set(value) != REQUIRED_KEYS
        or not isinstance(runtime_id, str)
        or not re.fullmatch(r"[0-9a-f]{16}", runtime_id)
    ):
        raise RequestRefused(f"Invalid firm identity file: {path}")
    return runtime_id


def load_runtime_id(config) -> str:
    """Read and validate the runtime ID. Raises FileNotFoundError if none exists yet."""
    return _validate(_read_json(config.identity_file), config.identity_file)


def ensure_runtime_id(config) -> str:
    """Create the identity file with a fresh runtime ID if none exists yet.

    The caller holds the firm's ``FirmDirectory``, so ``durable/`` exists and is private.
    """
    runtime_id = secrets.token_hex(8)
    payload = json.dumps({"runtime_id": runtime_id}, sort_keys=True, separators=(",", ":"))
    # Whole or absent: a write that fails never leaves an empty file every later
    # construction would refuse. A concurrent creator's ID wins.
    if not create_if_absent(config.identity_file, payload.encode()):
        return load_runtime_id(config)
    return runtime_id
