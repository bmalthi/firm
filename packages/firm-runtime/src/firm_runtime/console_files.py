"""Owner-console bounded file browsing, downloads and sandboxed previews."""

from __future__ import annotations

import base64
import html
import re
from pathlib import Path
from urllib.parse import quote

from markdown_it import MarkdownIt
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .console_context import ConsoleContext, error_response

PREVIEW_LIMIT = 2 * 1024 * 1024


def _preview_status(sandbox, path: str, name: str) -> str:
    """Classify a preview from the directory listing's stat, without reading the file."""
    sandbox.file_server.validate_browse_file(path, name)
    listing = sandbox.file_server.browse_list(path)
    entry = next((item for item in listing["entries"] if item.get("name") == name), None)
    if entry is None and listing["truncated"]:
        # The listing is capped; only a bounded read can say whether the file exists.
        return sandbox.file_server.browse_read(path, name, limit=PREVIEW_LIMIT)["status"]
    if entry is None:
        return "missing"
    if entry.get("type") != "file":
        return "unsupported"
    size = entry.get("size")
    return "too_large" if type(size) is int and size > PREVIEW_LIMIT else "available"


def _render_preview(name: str, extension: str, data: bytes) -> bytes:
    text = data.decode("utf-8", errors="replace")
    content = (
        f"<pre>{html.escape(text)}</pre>"
        if extension == ".txt"
        else MarkdownIt("commonmark", {"html": False}).enable("table").render(text)
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{html.escape(name)}</title><style>"
        "body{margin:0;padding:24px;color:#14181d;background:#fff;"
        "font:16px/1.6 system-ui,sans-serif;overflow-wrap:anywhere}"
        "h1,h2,h3{line-height:1.3}h1{font-size:26px}"
        "pre{white-space:pre-wrap}code{font-size:.9em}"
        "table{border-collapse:collapse;width:100%;table-layout:fixed;font-size:14px}"
        "td,th{border-bottom:1px solid #dce0e5;padding:8px;text-align:left}"
        "img{max-width:100%;height:auto}a{color:#1d4ed8}"
        "blockquote{border-left:3px solid #dce0e5;margin-left:0;padding-left:16px}"
        f"</style></head><body>{content}</body></html>"
    ).encode()


def routes(ctx: ConsoleContext) -> list[Route]:
    sandbox = ctx.sandbox
    allowed_host = ctx.allowed_host

    async def file_roots(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        if sandbox is None:
            return JSONResponse({"available": False, "roots": []})
        try:

            def read_roots():
                sandbox.file_server.require_ready()
                return {"available": True, "roots": sandbox.file_server.browse_roots()}

            result = await ctx.run(read_roots)
        except (OSError, RuntimeError, ValueError) as exc:
            return JSONResponse({"available": False, "roots": [], "reason": str(exc)})
        return JSONResponse(result)

    async def file_list(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        if sandbox is None:
            return error_response(503, "files_unavailable", "File browser is unavailable.")
        path = request.query_params.get("path", "")
        try:
            result = await ctx.run(sandbox.file_server.browse_list, path)
        except ValueError as exc:
            return error_response(400, "invalid_path", str(exc))
        except (OSError, RuntimeError) as exc:
            return error_response(503, "files_unavailable", str(exc))
        return JSONResponse(result)

    async def file_read(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        if sandbox is None:
            return error_response(503, "files_unavailable", "File browser is unavailable.")
        path, name = request.query_params.get("path", ""), request.query_params.get("name", "")
        try:
            result = await ctx.run(sandbox.file_server.browse_read, path, name)
        except ValueError as exc:
            return error_response(400, "invalid_path", str(exc))
        except (OSError, RuntimeError) as exc:
            return error_response(503, "files_unavailable", str(exc))
        if result["status"] != "available":
            return error_response(
                404 if result["status"] == "missing" else 413,
                f"file_{result['status']}",
                "File is unavailable or exceeds the download limit.",
            )
        data = base64.b64decode(result["data"], validate=True)
        filename = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip(" .") or "download"
        return Response(
            data,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
                "Content-Length": str(len(data)),
                "X-Firm-File-Name": filename,
            },
        )

    async def file_preview(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        if sandbox is None:
            return error_response(503, "files_unavailable", "File browser is unavailable.")
        path, name = request.query_params.get("path", ""), request.query_params.get("name", "")
        extension = Path(name).suffix.lower()
        if extension not in {".html", ".md", ".markdown", ".txt"}:
            return error_response(
                415, "preview_type_unsupported", "Preview supports HTML, Markdown and text files."
            )
        try:
            if request.method == "HEAD":
                status = await ctx.run(_preview_status, sandbox, path, name)
            else:
                result = await ctx.run(
                    sandbox.file_server.browse_read,
                    path,
                    name,
                    limit=PREVIEW_LIMIT,
                )
                status = result["status"]
        except ValueError as exc:
            return error_response(400, "invalid_path", str(exc))
        except (OSError, RuntimeError) as exc:
            return error_response(503, "files_unavailable", str(exc))
        if status != "available":
            # A directory or other non-regular entry is not previewable, whatever its size.
            return error_response(
                {"missing": 404, "unsupported": 415}.get(status, 413),
                f"file_{status}",
                "Preview is unavailable or exceeds the 2 MiB preview limit.",
            )
        policy = (
            "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; "
            "connect-src 'none'; form-action 'none'; object-src 'none'; base-uri 'none'; "
            "frame-src 'none'; "
            f"frame-ancestors http://{allowed_host}"
        )
        if extension != ".html":
            policy = (
                "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                f"frame-ancestors http://{allowed_host}"
            )
        headers = {
            "Content-Security-Policy": policy,
            "Content-Disposition": "inline",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        }
        if request.method == "HEAD":
            # A preflight for the reader: the file fits, without transferring it.
            return Response(None, media_type="text/html; charset=utf-8", headers=headers)
        data = base64.b64decode(result["data"], validate=True)
        if extension != ".html":
            data = await ctx.run(_render_preview, name, extension, data)
        return Response(data, media_type="text/html; charset=utf-8", headers=headers)

    return [
        Route("/api/files/roots", file_roots, methods=["GET"]),
        Route("/api/files/list", file_list, methods=["GET"]),
        Route("/api/files/read", file_read, methods=["GET"]),
        Route("/api/files/preview", file_preview, methods=["GET", "HEAD"]),
    ]
