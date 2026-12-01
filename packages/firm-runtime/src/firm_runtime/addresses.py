"""Role slugs and addresses: the one validated spelling every module checks against."""

from __future__ import annotations

import re

from .errors import FirmError

MAX_ROLE_DEPTH = 16
MAX_ADDRESS_CHARS = 1024
ROLE_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def require_slug(value: str, label: str) -> None:
    if not isinstance(value, str) or ROLE_SLUG.fullmatch(value) is None:
        raise FirmError(f"invalid {label}: {value!r}")


def require_address(address: str) -> None:
    parts = address.split("/")
    if (
        len(address) > MAX_ADDRESS_CHARS
        or len(parts) > MAX_ROLE_DEPTH
        or any(ROLE_SLUG.fullmatch(part) is None for part in parts)
    ):
        raise FirmError(f"invalid role address: {address!r}")
