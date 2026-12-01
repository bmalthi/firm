"""The firm's runtime ID in its identity file, validated with owner-only host record checks."""

from __future__ import annotations

import json
import re
import secrets
from pathlib import Path

from .host_paths import UnsafePrivateFile, create_if_absent, read_private_json

# runtime_id identifies this firm's sandbox installation and is the only key.
REQUIRED_KEYS = {"runtime_id"}


def _read_json(path: Path, *, limit: int = 256 * 1024) -> dict:
    try:
        value = read_private_json(path, limit=limit)
    except UnsafePrivateFile:
        raise RuntimeError(f"Unsafe firm identity file: {path}") from None
    except ValueError:
        raise RuntimeError(f"Invalid firm identity file: {path}") from None
    if not isinstance(value, dict):
        raise RuntimeError(f"Invalid firm identity file: {path}")
    return value


def _validate(value: dict, path: Path) -> str:
    runtime_id = value.get("runtime_id")
    if (
        set(value) != REQUIRED_KEYS
        or not isinstance(runtime_id, str)
        or not re.fullmatch(r"[0-9a-f]{16}", runtime_id)
    ):
        raise RuntimeError(f"Invalid firm identity file: {path}")
    return runtime_id


def load_runtime_id(config) -> str:
    """Read and validate the runtime ID. Raises FileNotFoundError if none exists yet."""
    return _validate(_read_json(config.identity_file), config.identity_file)


def ensure_runtime_id(config) -> str:
    """Create the identity file with a fresh runtime ID if none exists yet."""
    config.durable.mkdir(mode=0o700, exist_ok=True)
    runtime_id = secrets.token_hex(8)
    payload = json.dumps({"runtime_id": runtime_id}, sort_keys=True, separators=(",", ":"))
    # Whole or absent: a write that fails never leaves an empty file every later
    # construction would refuse. A concurrent creator's ID wins.
    if not create_if_absent(config.identity_file, payload.encode()):
        return load_runtime_id(config)
    return runtime_id
