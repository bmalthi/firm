"""Owner-console constants, session state, request guards and the local-security middleware."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import stat
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import anyio
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from firm_sandbox.host_paths import create_if_absent
from firm_sandbox.strict_json import json_value

from .errors import FirmError
from .levels import level_of
from .messaging import MAX_BODY_BYTES
from .quota_observer import QuotaObserver
from .runtime import Runtime

# Console failures keep logging under the public console module's name.
LOGGER = logging.getLogger("firm_runtime.console")
SESSION_COOKIE = "firm_owner_console"
KEY_FILE = "console-key"
KEY_LIFETIME = 365 * 24 * 60 * 60
STATIC_ROOT = Path(__file__).resolve().parent / "web_console"
STATIC_ASSETS = {
    "index.html": "text/html; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    **dict.fromkeys(
        (
            "app.js", "analysis.js", "dom.js", "format.js", "role_tree.js", "overview.js",
            "inbox.js", "results.js", "team.js", "system.js",
        ),
        "text/javascript; charset=utf-8",
    ),
}
MAX_DIAGNOSTIC_HISTORY = 50
# A body within the message limit can grow up to six times when JSON-escaped (a control
# character becomes \u00XX); the rest is room for the envelope.
MAX_MUTATION_BYTES = 8 * MAX_BODY_BYTES


def read_owner_only_text(path: Path, limit: int) -> str | None:
    """Read a small owner-only regular file through one descriptor, or None.

    The checks run on the opened descriptor, so a file swapped between a check and the read
    cannot be substituted; links are refused rather than followed. Unlike the sandbox's
    ``read_private_text``, any group or other permission bit refuses the file (``0o077``).
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                return None
            return stream.read(limit).decode("utf-8")
    except (OSError, UnicodeError):
        return None


def read_console_key(durable: Path) -> str | None:
    """The firm's existing console key, or None when it is absent, malformed or not private."""
    text = read_owner_only_text(durable / KEY_FILE, 128)
    key = text.strip() if text is not None else ""
    return key if re.fullmatch(r"[A-Za-z0-9_-]{43}", key) else None


def console_cookie_name(allowed_host: str) -> str:
    """The session cookie's name for a console served at ``allowed_host``."""
    suffix = allowed_host.replace("[", "").replace("]", "").replace(":", "_")
    return f"{SESSION_COOKIE}_{suffix}"


def console_key(durable: Path) -> str:
    """The firm's console key: created once in `durable/`, owner-readable only, reusable.

    Loopback is reachable by every account on the machine, so the console is not open to
    anyone who can connect to the port. Keeping the key in the firm's durable directory —
    which only the owner can read — makes the console's address stable across host restarts
    instead of handing out a fresh one-use link every boot.
    """
    path = durable / KEY_FILE
    key = secrets.token_urlsafe(32)
    # Created 0600 and linked into place whole, so a crash never leaves an empty key.
    if create_if_absent(path, key.encode("ascii")):
        return key
    existing = read_console_key(durable)
    if existing is None:
        raise FirmError(f"console key is invalid or not private: {path}")
    return existing


def console_scope(store_path: Path, firm_id: str) -> str:
    """Bind browser state to both a firm's durable ID and its current location."""
    identity = str(Path(store_path).resolve()) + "\0" + firm_id
    return hashlib.sha256(identity.encode()).hexdigest()[:24]


def level_view(role: dict, record: dict | None, config: dict) -> dict:
    """The owner-facing hire level: class, effective effort, decision state and reason."""
    return {
        **level_of(role, config),
        "state": record["state"] if record else "configured",
        "reason": record["reason"] if record else None,
    }


def error_response(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _local_host(allowed_host: str) -> bool:
    hostname = allowed_host
    if allowed_host.startswith("["):
        hostname = allowed_host.partition("]")[0] + "]"
    elif ":" in allowed_host:
        hostname = allowed_host.rsplit(":", 1)[0]
    return hostname in {"127.0.0.1", "localhost", "[::1]"}


@dataclass
class ConsoleContext:
    """Everything one console app's route handlers share."""

    runtime: Runtime
    allowed_host: str
    sandbox: Any
    control: Any
    key: str
    cookie_name: str
    host_epoch: str
    workers: anyio.CapacityLimiter
    # Guest-bound file calls can each wait minutes on the guest or the lifecycle lock; their
    # own pool keeps them from starving the snapshot, control and session routes.
    files: anyio.CapacityLimiter
    quota_observer: QuotaObserver
    assets: dict[str, str]

    async def run(self, function, *args, **kwargs):
        return await anyio.to_thread.run_sync(
            partial(function, *args, **kwargs), limiter=self.workers
        )

    async def run_files(self, function, *args, **kwargs):
        return await anyio.to_thread.run_sync(
            partial(function, *args, **kwargs), limiter=self.files
        )

    def read(self):
        return self.runtime.store.read()

    def authenticated(self, request: Request) -> bool:
        supplied = request.cookies.get(self.cookie_name)
        return (
            isinstance(supplied, str)
            and supplied.isascii()
            and secrets.compare_digest(supplied, self.key)
        )

    async def parse_mutation(self, request: Request) -> dict | Response:
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            return error_response(415, "json_required", "Send a JSON request body.")
        try:
            body = await request.body()
            if len(body) > MAX_MUTATION_BYTES:
                return error_response(413, "request_too_large", "Request body is too large.")
            # Only the owner's keyed page posts here, but whatever it sends is refused
            # as invalid JSON, never raised: deep nesting included.
            value = json_value(body)
        except ValueError:
            return error_response(400, "invalid_json", "Request body must be valid JSON.")
        if not isinstance(value, dict):
            return error_response(400, "invalid_json", "Request body must be a JSON object.")
        operation_id = value.get("operation_id")
        if (
            not isinstance(operation_id, str)
            or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", operation_id) is None
        ):
            return error_response(
                400,
                "invalid_operation_id",
                "operation_id must be a nonempty browser operation key.",
            )
        return value


def local_security_middleware(ctx: ConsoleContext) -> Middleware:
    """Host, origin, fetch-site and session checks plus the console's security headers."""
    allowed_host = ctx.allowed_host

    async def local_security(request: Request, call_next):
        host = request.headers.get("host", "")
        origin = request.headers.get("origin")
        fetch_site = request.headers.get("sec-fetch-site")
        if host != allowed_host:
            response: Response = error_response(421, "invalid_host", "Host is not allowed.")
        elif request.method == "POST" and (
            origin != f"http://{allowed_host}" or fetch_site != "same-origin"
        ):
            response = error_response(
                403, "cross_origin_refused", "Same-origin console request required."
            )
        elif (
            origin is not None and origin != f"http://{allowed_host}"
        ) or fetch_site == "cross-site":
            response = error_response(403, "cross_origin_refused", "Cross-origin request refused.")
        elif not request.url.path.startswith("/unlock/") and not ctx.authenticated(request):
            # Every route but the unlock link needs the session, so no handler can forget it.
            response = error_response(
                401, "authentication_required", "Open the owner-console unlock URL once."
            )
        else:
            try:
                response = await call_next(request)
            except Exception:
                LOGGER.exception("owner console request failed")
                response = error_response(
                    503, "unavailable", "Owner service is temporarily unavailable."
                )
        response.headers["Cache-Control"] = "no-store"
        # Only a successful preview carries its own policy; its frame-ancestors names this
        # console, so the legacy header must allow the same origin rather than deny it.
        framed = (
            request.url.path == "/api/files/preview"
            and response.status_code == 200
            and "Content-Security-Policy" in response.headers
        )
        if "Content-Security-Policy" not in response.headers:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
                f"form-action 'self'; frame-src http://{allowed_host}/api/files/preview"
            )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN" if framed else "DENY"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
        )
        return response

    return Middleware(BaseHTTPMiddleware, dispatch=local_security)


def lifespan_factory(ctx: ConsoleContext):
    """The app lifespan: run the quota observer while the console serves."""

    @asynccontextmanager
    async def lifespan(app):
        ctx.quota_observer.start()
        try:
            yield
        finally:
            await anyio.to_thread.run_sync(ctx.quota_observer.stop)

    return lifespan
