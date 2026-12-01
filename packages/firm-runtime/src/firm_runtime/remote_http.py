"""The host's HTTP to other services: GitHub's API, OAuth token endpoints, allowance readings.

Requests go out the way the owner's environment sends them, proxy and all; calls to
the host's own servers are ``loopback``'s and calls from a guest to the host are the
guest's ``call_host``. No redirect is followed, so a bearer token reaches only the
URL it was sent to. A reply is untrusted: it is read up to a size limit and decoded
only by ``json_value``. Every failure is one of two named errors.
"""

from __future__ import annotations

import http.client
import urllib.error
import urllib.request

from firm_sandbox.strict_json import json_text, json_value


class RemoteRefused(Exception):
    """The service answered with an HTTP error status (a redirect included)."""

    def __init__(self, status: int):
        super().__init__(f"answered {status}")
        self.status = status


class RemoteUnavailable(Exception):
    """No usable answer: no connection, or a reply too long or not JSON."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def remote_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: object = None,
    timeout: float,
    limit: int,
) -> object:
    """Send one request and return its decoded JSON reply, or None for an empty one.

    ``body`` is sent as JSON. Raises ``RemoteRefused`` for an error status and
    ``RemoteUnavailable`` for anything else that leaves no reply within ``limit`` bytes.
    The messages carry neither the reply nor any header, so they never hold a secret.
    """
    request = urllib.request.Request(
        url,
        data=None if body is None else json_text(body).encode(),
        method=method,
        headers=headers or {},
    )
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout) as reply:
            raw = reply.read(limit + 1)
    except urllib.error.HTTPError as refusal:
        refusal.close()
        raise RemoteRefused(refusal.code) from None
    except (OSError, http.client.HTTPException):
        raise RemoteUnavailable("no connection") from None
    if len(raw) > limit:
        raise RemoteUnavailable("reply exceeds its size limit")
    if not raw:
        return None
    try:
        return json_value(raw)
    except ValueError:
        raise RemoteUnavailable("reply is not JSON") from None
