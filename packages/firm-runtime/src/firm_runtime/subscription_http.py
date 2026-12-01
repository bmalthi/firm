"""Bounded reads of the display-only allowance endpoints, and their one failure reading."""

from .provider_contract import SubscriptionPollResult
from .remote_http import RemoteRefused, RemoteUnavailable, remote_json

MAX_QUOTA_BYTES = 65536


def read_quota(url, headers):
    """The endpoint's JSON object; ``RemoteRefused``/``RemoteUnavailable`` otherwise."""
    data = remote_json(
        url, headers={"Accept": "application/json", **headers}, timeout=5, limit=MAX_QUOTA_BYTES
    )
    if not isinstance(data, dict):
        raise RemoteUnavailable("reply is not a JSON object")
    return data


def unavailable(exc: Exception) -> SubscriptionPollResult:
    """Retain only a fixed reason; provider responses and secrets never escape."""
    reason = "reading_unavailable"
    if isinstance(exc, RemoteRefused):
        reason = (
            "rate_limited"
            if exc.status == 429
            else "authentication_unavailable"
            if exc.status in (401, 403)
            else "provider_unavailable"
        )
    return SubscriptionPollResult("unavailable", reason=reason)
