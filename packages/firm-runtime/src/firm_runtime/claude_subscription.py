"""Read-only, account-level Claude subscription capability."""

from datetime import datetime
from pathlib import Path

from firm_sandbox.strict_json import json_value, mapping, number, text

from .claude_auth import read_auth
from .provider_contract import SubscriptionPollResult, SubscriptionWindow
from .remote_http import RemoteRefused, RemoteUnavailable
from .subscription_http import read_quota, unavailable

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
WINDOWS = {
    "five_hour": "Five-hour allowance",
    "seven_day": "Weekly allowance",
    "seven_day_opus": "Weekly Opus allowance",
    "seven_day_sonnet": "Weekly Sonnet allowance",
}


def stream_windows(windows: list[SubscriptionWindow]) -> list[SubscriptionWindow]:
    """Add display labels without changing the native stored observation."""
    return [
        {**window, "label": WINDOWS[window["window"]]}
        for window in windows
        if window["window"] in WINDOWS
    ]


def _instant(value: str | None) -> float | None:
    """An ISO 8601 time with its zone as a POSIX timestamp, else None."""
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return moment.timestamp() if moment.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _read_subscription(auth_file) -> SubscriptionPollResult:
    """Read the same subscription endpoint used by Claude Code, with bounded I/O.

    Returns stream_only for a setup token: its inference-only scope is refused by this
    endpoint, so that account's allowance comes only from Claude role streams.
    """
    kind, raw = read_auth(Path(auth_file))
    if kind == "oauth-token":
        return SubscriptionPollResult("stream_only")
    token = text(mapping(json_value(raw), "claudeAiOauth"), "accessToken")
    if not token or not token.strip():
        raise ValueError("Claude OAuth token unavailable")
    data = read_quota(
        USAGE_URL,
        {
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
        },
    )
    windows: list[SubscriptionWindow] = []
    for key, label in WINDOWS.items():
        value = mapping(data, key)
        used = number(value, "utilization")
        resets_at = _instant(text(value, "resets_at"))
        if used is None or not 0 <= used <= 100 or resets_at is None:
            continue
        windows.append(
            {"window": key, "label": label, "used_percent": used, "resets_at": resets_at}
        )
    if not windows:
        raise ValueError("No supported subscription readings")
    return SubscriptionPollResult("reading", tuple(windows))


def poll_subscription(auth_file) -> SubscriptionPollResult:
    """Read current auth mode on every refresh; never renew credentials.

    A credential that cannot be read, a refused or unusable reply and a reply with no
    supported window are all one fixed unavailable reason.
    """
    try:
        return _read_subscription(auth_file)
    except (RemoteRefused, RemoteUnavailable, OSError, ValueError) as exc:
        return unavailable(exc)
