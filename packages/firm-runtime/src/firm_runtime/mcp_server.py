"""MCP role tools shared by the trusted stdio and authenticated HTTP transports."""

import argparse
import asyncio
import inspect
import os
from collections.abc import Callable
from functools import wraps

from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent, ToolAnnotations

from .errors import ConfigurationError, FirmError
from .prompt_resources import render
from .role_output import render_tool_result
from .runtime import Runtime
from .store import Store

MANDATE_GUIDANCE = render("tools", "mandate_guidance")

TOOL_DESCRIPTIONS = {
    "send": render("tools", "send"),
    "reply": render("tools", "reply"),
    "peek": render("tools", "peek"),
    "introduce": render("tools", "introduce"),
    "read": render("tools", "read"),
    "dismiss": render("tools", "dismiss"),
    "clear": render("tools", "clear"),
    "set_reminder": render("tools", "set_reminder"),
    "list_reminders": render("tools", "list_reminders"),
    "cancel_reminder": render("tools", "cancel_reminder"),
    "hire": render("tools", "hire", mandate_guidance=MANDATE_GUIDANCE),
    "renew_temporary": render("tools", "renew_temporary"),
    "promote": render("tools", "promote"),
    "get_role": render("tools", "get_role"),
    "find_roles": render("tools", "find_roles"),
    "org_tree": render("tools", "org_tree"),
    "revise_mandate": render("tools", "revise_mandate", mandate_guidance=MANDATE_GUIDANCE),
    "fire": render("tools", "fire"),
    "retry": render("tools", "retry"),
    "handoff": render("tools", "handoff"),
    "create_repository": render("tools", "create_repository"),
    "request_access": render("tools", "request_access"),
    **{
        name: render("tools", name)
        for name in (
            "mac_acquire",
            "mac_release",
            "mac_status",
            "desktop_status",
            "desktop_apps",
            "desktop_windows",
            "desktop_inspect",
            "desktop_launch",
            "desktop_action",
            "desktop_focus",
            "desktop_type",
            "desktop_press_key",
            "desktop_capture",
            "desktop_click",
            "desktop_drag",
            "desktop_scroll",
            "desktop_tap_sequence",
            "desktop_close_apps",
        )
    },
}


def registered_tools(server: FastMCP) -> list:
    """The registered tool definitions, in registration order."""
    return server._tool_manager.list_tools()


def _forbid_extra_arguments(server: FastMCP, name: str) -> None:
    """FastMCP otherwise silently drops unknown arguments and offers no public switch.

    Fail closed so a guessed actor/resource selector is never mistaken for an
    accepted choice; the advertised schema then says ``additionalProperties: false``.
    """
    registered = server._tool_manager.get_tool(name)
    registered.fn_metadata.arg_model.model_config["extra"] = "forbid"
    registered.fn_metadata.arg_model.model_rebuild(force=True)
    registered.parameters = registered.fn_metadata.arg_model.model_json_schema()


def _rendered(method, name):
    @wraps(method)
    def call(*args, **kwargs):
        try:
            result = method(*args, **kwargs)
        except ConfigurationError:
            raise FirmError(render("tools", "configuration_error")) from None
        if name == "desktop_capture":
            result = dict(result)
            png = result.pop("png_base64", None)
            content = [TextContent(type="text", text=render_tool_result(name, result))]
            if png is not None:
                content.append(ImageContent(type="image", data=png, mimeType="image/png"))
            return content
        return render_tool_result(name, result)

    return call


def register_tools(server: FastMCP, runtime: Runtime, token: str | Callable[[], str]) -> None:
    """Register role-only tools, resolving dynamic HTTP credentials at call time."""

    signature_facade = runtime.tools("")
    # Clients run in bypass mode, so this hint never suppresses an approval. ``peek``
    # does advance the offered-mail watermark, but that is monotonic and idempotent:
    # repeating it changes nothing a role or the owner can observe.
    readonly = {
        "peek",
        "get_role",
        "find_roles",
        "org_tree",
        "list_reminders",
        "mac_status",
        "desktop_status",
        "desktop_apps",
        "desktop_windows",
        "desktop_inspect",
    }
    for name, description in TOOL_DESCRIPTIONS.items():
        signature_method = getattr(signature_facade, name)
        if inspect.iscoroutinefunction(signature_method):
            # Every tool runs in a worker thread below; an async tool would need its own path.
            raise TypeError(f"role tool {name} must be synchronous")

        if callable(token):

            @wraps(signature_method)
            def invoke(*args, _name=name, **kwargs):
                return getattr(runtime.tools(token()), _name)(*args, **kwargs)

            method = invoke
        else:
            method = getattr(runtime.tools(token), name)

        rendered = _rendered(method, name)

        @wraps(rendered)
        async def threaded(*args, _fn=rendered, **kwargs):
            return await asyncio.to_thread(_fn, *args, **kwargs)

        server.tool(
            name=name,
            description=description,
            annotations=ToolAnnotations(
                readOnlyHint=name in readonly,
                destructiveHint=name
                in {
                    "fire",
                    "mac_release",
                    "desktop_action",
                    "desktop_type",
                    "desktop_press_key",
                    "desktop_close_apps",
                    "desktop_click",
                    "desktop_drag",
                    "desktop_scroll",
                    "desktop_tap_sequence",
                },
                idempotentHint=name
                not in {
                    "read",
                    "desktop_launch",
                    "desktop_action",
                    "desktop_type",
                    "desktop_press_key",
                    "desktop_capture",
                    "desktop_click",
                    "desktop_drag",
                    "desktop_scroll",
                    "desktop_tap_sequence",
                },
                openWorldHint=(name.startswith("desktop_") and name != "desktop_status")
                or name
                in {
                    "mac_acquire",
                    "mac_release",
                    "create_repository",
                    "request_access",
                },
            ),
            structured_output=False,
        )(threaded)
        _forbid_extra_arguments(server, name)


def build_server(runtime: Runtime, token: str) -> FastMCP:
    server = FastMCP("firm-role-tools")
    register_tools(server, runtime, token)
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database")
    args = parser.parse_args()
    token = os.environ.get("FIRM_ACTIVATION_TOKEN")
    if not token:
        parser.error("FIRM_ACTIVATION_TOKEN is required")
    try:
        # Store checks directory ownership before it creates or opens anything.
        store = Store(args.database)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    runtime = Runtime(store)
    runtime.authenticate(token)
    build_server(runtime, token).run(transport="stdio")
