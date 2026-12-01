"""Authenticated loopback owner console, controls, and bounded file views."""

from __future__ import annotations

import secrets

import anyio
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from .console_context import (
    KEY_LIFETIME,
    STATIC_ASSETS,
    STATIC_ROOT,
    ConsoleContext,
    _local_host,
    console_cookie_name,
    console_key,
    error_response,
    lifespan_factory,
    local_security_middleware,
)
from .console_control import routes as control_routes
from .console_files import routes as files_routes
from .console_mail import routes as mail_routes
from .console_snapshot import routes as snapshot_routes
from .quota_observer import QuotaObserver
from .runtime import Runtime


def build_console_app(
    runtime: Runtime, *, allowed_host: str, sandbox=None, control=None
) -> Starlette:
    """Build the authenticated loopback owner console and its narrow service routes."""
    if not _local_host(allowed_host):
        raise ValueError("owner console allowed_host must be loopback")
    if sandbox is not None:
        runtime.messaging.files = sandbox.file_server
        runtime.hosts.sandbox = sandbox

    assets = {
        name: (STATIC_ROOT / name).read_text(encoding="utf-8")
        for name in STATIC_ASSETS
    }
    key = console_key(runtime.store.path.parent)

    def quota_accounts():
        with runtime.store.read() as db:
            return runtime.store.config(db).get("accounts", {})

    ctx = ConsoleContext(
        runtime=runtime,
        allowed_host=allowed_host,
        sandbox=sandbox,
        control=control,
        key=key,
        cookie_name=console_cookie_name(allowed_host),
        host_epoch=secrets.token_urlsafe(12),
        workers=anyio.CapacityLimiter(4),
        files=anyio.CapacityLimiter(2),
        # Looked up on this module at build time, so tests can substitute an observer.
        quota_observer=QuotaObserver(quota_accounts),
        assets=assets,
    )

    async def unlock(request: Request) -> Response:
        supplied = request.path_params["key"]
        if not supplied.isascii() or not secrets.compare_digest(supplied, ctx.key):
            return error_response(404, "unlock_failed", "Console key is not this firm's.")
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            ctx.cookie_name,
            ctx.key,
            max_age=KEY_LIFETIME,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return response

    async def asset(request: Request) -> Response:
        name = request.url.path.lstrip("/") or "index.html"
        return Response(ctx.assets[name], media_type=STATIC_ASSETS[name])

    async def missing(request: Request) -> Response:
        return error_response(404, "not_found", "Console route does not exist.")

    app = Starlette(
        debug=False,
        lifespan=lifespan_factory(ctx),
        middleware=[local_security_middleware(ctx)],
        routes=[
            Route("/unlock/{key}", unlock, methods=["GET"]),
            Route("/", asset, methods=["GET", "HEAD"]),
            *(Route(f"/{name}", asset, methods=["GET", "HEAD"], name=name)
              for name in STATIC_ASSETS),
            # The route groups' paths are disjoint, so their order does not change matching;
            # the catch-all must stay last.
            *snapshot_routes(ctx),
            *mail_routes(ctx),
            *files_routes(ctx),
            *control_routes(ctx),
            Route("/{path:path}", missing),
        ],
    )
    app.state.console_key = key
    return app
