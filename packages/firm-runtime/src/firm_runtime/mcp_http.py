"""Authenticated Streamable HTTP MCP endpoint for sandboxed role executions.

Every SQLite, filesystem and network call leaves the ASGI event loop. Database work
(token checks, catalog receipts, launch gates, credential binding) shares one
limiter; slow outside calls (credential refresh, GitHub minting) use another, so a
stalled provider or GitHub never starves authentication. Role tool calls run in the
default thread pool, which is bounded, and use neither limiter, so a slow tool (a
summarized read can take 30 seconds) cannot starve token checks either.
"""

import json
from collections.abc import Sequence
from functools import partial

import anyio
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp

from .credential_store import CredentialStore
from .errors import AuthError, FirmError
from .github import GitHubRefused
from .github_app import GitHubUnavailable
from .mcp_server import register_tools
from .provider_contract import ProviderSetupError
from .runtime import Runtime
from .store import OWNER

ROLE_SCOPE = "firm:role"
MAX_BEARER_TOKEN_LEN = 256
LIMITER_TOKENS = 16
NO_STORE = {"Cache-Control": "no-store"}


def _token_in_bounds(token: object) -> bool:
    return isinstance(token, str) and 1 <= len(token) <= MAX_BEARER_TOKEN_LEN


class ActivationTokenVerifier:
    """Resolve a live activation on every HTTP request without caching credentials."""

    def __init__(self, runtime: Runtime, limiter: anyio.CapacityLimiter | None = None):
        self.runtime = runtime
        self.limiter = limiter

    async def verify_token(self, token: str) -> AccessToken | None:
        if not _token_in_bounds(token):
            return None
        try:
            activation = await anyio.to_thread.run_sync(
                self.runtime.authenticate, token, limiter=self.limiter
            )
        except AuthError:
            return None
        return AccessToken(
            token=token,
            client_id=activation["activation_id"],
            subject=activation["employee_id"],
            scopes=[ROLE_SCOPE],
        )


def _request_token() -> str:
    access_token = get_access_token()
    if access_token is None:
        raise AuthError("invalid or expired activation token")
    return access_token.token


def _bearer_token(request: Request) -> str | None:
    parts = request.headers.get("authorization", "").split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not _token_in_bounds(parts[1]):
        return None
    return parts[1]


def _auth_error() -> JSONResponse:
    return JSONResponse(
        {"error": "invalid_token", "error_description": "Authentication required"},
        status_code=401,
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"', **NO_STORE},
    )


def _invalid_request(message: str | None = None) -> JSONResponse:
    body = {"error": "invalid_request"}
    if message is not None:
        body["message"] = message
    return JSONResponse(body, status_code=400, headers=NO_STORE)


async def _read_json_body(request: Request, max_bytes: int) -> dict | None:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                return None
        except ValueError:
            return None
    chunks = bytearray()
    async for chunk in request.stream():
        if len(chunks) + len(chunk) > max_bytes:
            return None
        chunks.extend(chunk)
    if not chunks:
        return {}
    try:
        parsed = json.loads(chunks.decode("utf-8"))
    except (ValueError, RecursionError):
        # ValueError covers bad UTF-8, bad JSON and an integer past the digit limit.
        return None
    return parsed if isinstance(parsed, dict) else None


def build_http_app(
    runtime: Runtime,
    *,
    allowed_hosts: Sequence[str],
    allowed_origins: Sequence[str],
    json_response: bool = True,
    stateless_http: bool = True,
) -> ASGIApp:
    """Build the authenticated `/mcp` app and admitted-token launch handshake."""
    if not allowed_hosts:
        raise ValueError("allowed_hosts must explicitly name at least one address")
    if not allowed_origins:
        raise ValueError("allowed_origins must explicitly name at least one origin")

    security_settings = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(allowed_hosts),
        allowed_origins=list(allowed_origins),
    )
    security = TransportSecurityMiddleware(security_settings)
    db_limiter = anyio.CapacityLimiter(LIMITER_TOKENS)
    net_limiter = anyio.CapacityLimiter(LIMITER_TOKENS)

    async def offloaded(limiter, function, *args, **kwargs):
        return await anyio.to_thread.run_sync(partial(function, *args, **kwargs), limiter=limiter)

    in_db = partial(offloaded, db_limiter)
    in_net = partial(offloaded, net_limiter)

    class RoleMCP(FastMCP):
        async def list_tools(self):
            tools = await super().list_tools()
            if tools:
                await in_db(runtime.record_mcp_catalog, _request_token())
            return tools

    server = RoleMCP(
        "firm-role-tools",
        token_verifier=ActivationTokenVerifier(runtime, db_limiter),
        auth=AuthSettings(
            issuer_url="http://firm.local",
            resource_server_url=None,
            required_scopes=[ROLE_SCOPE],
        ),
        json_response=json_response,
        stateless_http=stateless_http,
        transport_security=security_settings,
    )
    register_tools(server, runtime, _request_token)

    async def admitted(request: Request) -> tuple[str | None, JSONResponse | None]:
        rejection = await security.validate_request(request)
        if rejection is not None:
            return None, rejection
        token = _bearer_token(request)
        if token is None:
            return None, _auth_error()
        return token, None

    async def respond(call) -> JSONResponse:
        """Run one route's work: auth failures are 401, other contract errors 400."""
        try:
            result = await call()
        except AuthError:
            return _auth_error()
        except FirmError as exc:
            return _invalid_request(str(exc))
        return JSONResponse(result, headers=NO_STORE)

    @server.custom_route("/activation/start", methods=["POST"])
    async def activation_start(request: Request):
        token, rejection = await admitted(request)
        if rejection is not None:
            return rejection
        return await respond(lambda: in_db(runtime.begin_execution, token))

    @server.custom_route("/summary/start", methods=["POST"])
    async def summary_start(request: Request):
        token, rejection = await admitted(request)
        if rejection is not None:
            return rejection
        return await respond(lambda: in_db(runtime.summary_service.begin_execution, token))

    def credential_account(token):
        return runtime.summary_service.resolve_credential_account(runtime, token)

    def reverify_and_pause(token, identity, failure: ProviderSetupError) -> bool:
        """Open the auth hold only while the caller is still bound to the same account."""
        if credential_account(token) != identity:
            return False
        if failure.category == "auth":
            runtime.accounts.pause(OWNER, "account", identity[0], "auth", code=failure.code)
        return True

    @server.custom_route("/credentials", methods=["GET"])
    async def credentials(request: Request):
        """Access-only credentials for the caller's bound account, never arbitrary paths."""
        token, rejection = await admitted(request)
        if rejection is not None:
            return rejection
        try:
            identity = await in_db(credential_account, token)
            _account_id, provider, auth_file = identity
            try:
                snapshot = await in_net(CredentialStore(provider, auth_file).snapshot)
            except ProviderSetupError as exc:
                if not await in_db(reverify_and_pause, token, identity, exc):
                    return _auth_error()
                return JSONResponse(
                    {
                        "error": "authentication_failed"
                        if exc.category == "auth"
                        else "service_unavailable"
                    },
                    status_code=403 if exc.category == "auth" else 503,
                    headers=NO_STORE,
                )
            if await in_db(credential_account, token) != identity:
                return _auth_error()
        except AuthError:
            return _auth_error()
        except FirmError as exc:
            return _invalid_request(str(exc))
        return JSONResponse(snapshot, headers=NO_STORE)

    @server.custom_route("/github/token", methods=["GET"])
    async def github_token(request: Request):
        """An installation token scoped to the caller's grant, for its running activation."""
        token, rejection = await admitted(request)
        if rejection is not None:
            return rejection
        repo = request.query_params.get("repo")
        try:
            issued = await in_net(runtime.github.issue, token, repo)
        except AuthError:
            return _auth_error()
        except FirmError as exc:
            return _invalid_request(str(exc))
        except GitHubRefused as refusal:
            status, body = 403, {"error": refusal.code, "repo": repo}
        except GitHubUnavailable:
            status, body = 503, {"error": "github_unavailable"}
        else:
            status, body = 200, issued
        return JSONResponse(body, status_code=status, headers=NO_STORE)

    @server.custom_route("/llm/start", methods=["POST"])
    async def llm_start(request: Request):
        token, rejection = await admitted(request)
        if rejection is not None:
            return rejection
        payload = await _read_json_body(request, 64 * 1024)
        if payload is None or not isinstance(payload.get("provider"), str):
            return _invalid_request()
        return await respond(
            lambda: in_net(
                runtime.llm_service.start,
                token,
                payload["provider"],
                effort=payload.get("effort"),
                resumed=payload.get("resumed", False),
            )
        )

    @server.custom_route("/llm/heartbeat", methods=["POST"])
    async def llm_heartbeat(request: Request):
        token, rejection = await admitted(request)
        if rejection is not None:
            return rejection
        payload = await _read_json_body(request, 16 * 1024)
        if payload is None:
            return _invalid_request()
        return await respond(
            lambda: in_db(
                runtime.llm_service.heartbeat, token, progress=payload.get("progress", False)
            )
        )

    @server.custom_route("/llm/finish", methods=["POST"])
    async def llm_finish(request: Request):
        token, rejection = await admitted(request)
        if rejection is not None:
            return rejection
        payload = await _read_json_body(request, 1024 * 1024)
        if payload is None:
            return _invalid_request()
        return await respond(
            lambda: in_db(
                runtime.llm_service.finish,
                token,
                exit_code=payload.get("exit_code"),
                logs=payload.get("logs"),
                reason=payload.get("reason"),
                resumed=payload.get("resumed", False),
            )
        )

    return server.streamable_http_app()
