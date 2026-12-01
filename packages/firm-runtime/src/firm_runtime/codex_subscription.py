"""Read-only, account-level Codex subscription capability."""

from pathlib import Path

from firm_sandbox.strict_json import integer, json_value, mapping, number, text

from .codex_auth import read_auth
from .provider_contract import SubscriptionPollResult, SubscriptionWindow
from .remote_http import RemoteRefused, RemoteUnavailable
from .subscription_http import read_quota, unavailable

USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
LAST_INSTANT = 253402300799  # 9999-12-31T23:59:59Z


def stream_windows(windows: list[SubscriptionWindow]) -> list[SubscriptionWindow]:
    """Label opaque stream buckets by their reported slot, never guessed duration."""
    projected = []
    for window in windows:
        bucket, _, slot = window["window"].rpartition("_")
        if bucket and slot in ("primary", "secondary"):
            projected.append({**window, "label": f"{bucket} {slot} allowance"})
    return projected


def _read_subscription(auth_file) -> SubscriptionPollResult:
    """Read Codex's subscription endpoint without refreshing or changing credentials."""
    auth = json_value(read_auth(Path(auth_file)))
    if text(auth, "auth_mode") == "apikey" or text(auth, "OPENAI_API_KEY"):
        return SubscriptionPollResult("unsupported_auth")
    tokens = mapping(auth, "tokens")
    token = text(tokens, "access_token")
    if not token or not token.strip():
        raise ValueError("Codex subscription token unavailable")
    headers = {"Authorization": f"Bearer {token}"}
    account_id = text(tokens, "account_id")
    if account_id and account_id.strip():
        headers["ChatGPT-Account-Id"] = account_id
    data = read_quota(USAGE_URL, headers)
    # Sol/Astra use the standard allowance; separate product buckets do not apply.
    limits = mapping(data, "rate_limit")
    if limits is None:
        raise ValueError("No supported subscription readings")
    windows: list[SubscriptionWindow] = []
    for key in ("primary_window", "secondary_window"):
        value = mapping(limits, key)
        used, reset = number(value, "used_percent"), number(value, "reset_at")
        duration = integer(value, "limit_window_seconds", LAST_INSTANT)
        if (
            used is None
            or not 0 <= used <= 100
            or reset is None
            or not 0 < reset <= LAST_INSTANT
            or not duration
        ):
            continue
        duration_label = {18000: "Five-hour", 604800: "Weekly"}.get(duration)
        if duration_label is None:
            duration_label = (
                f"{duration // 60}-minute" if duration % 60 == 0 else f"{duration}-second"
            )
        windows.append(
            {
                "window": f"codex:{key}",
                "label": f"{duration_label} allowance",
                "used_percent": used,
                "resets_at": reset,
            }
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
