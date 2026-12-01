"""Shared HTTP OAuth transport and renewal races for Claude and Codex."""

from __future__ import annotations

import json

from firm_sandbox.strict_json import json_text, text

from . import claude_auth, codex_auth
from .credential_files import MAX_AUTH_BYTES, failure
from .provider_contract import ProviderSetupError
from .remote_http import RemoteRefused, RemoteUnavailable, remote_json

REFRESH_MARGIN = 600
MAX_RESPONSE_BYTES = MAX_AUTH_BYTES


def refresh_credentials(provider, document, now):
    """Exchange one refresh token into a complete host-only bundle."""
    if provider == "agy":
        raise failure("credential_native_renewal_required")
    codecs = {"claude": claude_auth, "codex": codex_auth}
    try:
        codec = codecs[provider]
    except KeyError:
        raise failure("credential_provider_invalid") from None
    endpoint, body = codec.refresh_request(document)
    try:
        result = remote_json(
            endpoint,
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            body=body,
            timeout=15,
            limit=MAX_RESPONSE_BYTES,
        )
    except RemoteRefused as refusal:
        rejected = refusal.status in (400, 401, 403)
        raise failure(
            "credential_refresh_rejected" if rejected else "credential_refresh_unavailable",
            transient=not rejected,
        ) from None
    except RemoteUnavailable:
        raise failure("credential_refresh_unavailable", transient=True) from None
    if not isinstance(result, dict):
        raise failure("credential_refresh_unavailable", transient=True)
    access = text(result, "access_token")
    rotated = text(result, "refresh_token") if "refresh_token" in result else body["refresh_token"]
    if not access or not access.strip() or not rotated or not rotated.strip():
        raise failure("credential_refresh_unavailable", transient=True)
    try:
        renewed = codec.apply_refresh(document, result, now, rotated)
        # Saved as strict JSON: a lifetime so long its expiry overflows is no lifetime.
        json_text(renewed)
    except ProviderSetupError:
        raise
    except (ValueError, OverflowError):  # A lifetime left out, or too large for a float.
        raise failure("credential_refresh_unavailable", transient=True) from None
    return renewed


def snapshot(provider, codec, files, force, *, margin, clock, refresh):
    """Read/project first; serialize renewal and preserve external writer precedence."""
    original = files.read()
    snapshot = codec.project(original)
    if not codec.renewable(snapshot["kind"], snapshot["data"]):
        return snapshot
    expires = snapshot["expires_at"]
    if not force and (margin is None or expires is None or expires > clock() + margin):
        return snapshot
    with files.locked():
        for _ in range(3):
            raw = files.read()
            current = codec.project(raw)
            expires = current["expires_at"]
            # Another Firm/local CLI renewal won while we waited for the lock.
            if raw != original:
                force = False
            if not force and (margin is None or expires is None or expires > clock() + margin):
                return current
            kind, document = codec.decode(raw)
            if not codec.renewable(kind, document):
                return current
            try:
                renewed = refresh(provider, document, clock())
                encoded = json.dumps(renewed).encode()
                result = codec.project(encoded)
                if result["expires_at"] is not None and result["expires_at"] <= clock():
                    raise failure("credential_refresh_invalid", transient=True)
            except ProviderSetupError:
                if files.read() != raw:
                    original, force = raw, False
                    continue
                raise
            try:
                if files.replace(raw, renewed):
                    return result
            except OSError:
                raise failure("credential_persist_unavailable", transient=True) from None
            original, force = raw, False
    raise failure("credential_refresh_conflict", transient=True)
