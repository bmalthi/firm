"""Owner-console lifecycle control and read-only analysis routes."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .analysis import SECTIONS, AnalysisNotFound, AnalysisQueryError, AnalysisReader
from .console_context import ConsoleContext, error_response
from .errors import FirmError
from .store import OWNER


def control_status_value(ctx: ConsoleContext) -> dict:
    """Firm and VM state from one read snapshot.

    No execution-host row means no VM was ever provisioned, which reads as stopped.
    """
    with ctx.read() as db:
        firm_state = ctx.runtime.status()["state"]
        host = db.execute(
            "SELECT infrastructure_state FROM execution_host WHERE singleton=1"
        ).fetchone()
    return {
        "firm_state": firm_state,
        "infrastructure_state": host["infrastructure_state"] if host else "stopped",
    }


def routes(ctx: ConsoleContext) -> list[Route]:
    runtime = ctx.runtime
    control = ctx.control

    async def control_status(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        state = await ctx.run(control_status_value, ctx)
        settled = (
            state["firm_state"] == "stopped" and state["infrastructure_state"] == "stopped"
        )
        return JSONResponse(
            {
                **state,
                "can_resume": settled,
                "can_close": settled,
                "startup_error": (
                    control.startup_error()
                    if control is not None and hasattr(control, "startup_error")
                    else None
                ),
            }
        )

    async def control_action(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        action = request.path_params["action"]
        if action not in {"resume", "stop", "force-stop", "close"}:
            return error_response(404, "unknown_control_action", "Control action does not exist.")
        if control is None:
            return error_response(503, "control_unavailable", "Lifecycle control is unavailable.")
        value = await ctx.parse_mutation(request)
        if isinstance(value, Response):
            return value
        operation_id = value["operation_id"]

        def mutate(operation: str, payload: dict, action_fn):
            with runtime.store.transaction() as db:
                runtime.store.require_actor(db, OWNER)
                return runtime.store.request(db, OWNER, operation_id, operation, payload, action_fn)

        def replay(operation: str, payload: dict):
            with ctx.read() as db:
                return runtime.store.replay(db, OWNER, operation_id, operation, payload)

        async def prior(operation: str, payload: dict):
            try:
                return await ctx.run(replay, operation, payload)
            except FirmError as exc:
                return error_response(409, "operation_conflict", str(exc))

        async def apply(operation: str, payload: dict, action_fn):
            try:
                return await ctx.run(mutate, operation, payload, action_fn)
            except FirmError as exc:
                return error_response(409, "operation_conflict", str(exc))

        if action == "resume":
            payload = {"action": action}
            prior_result = await prior("console_control.resume", payload)
            if isinstance(prior_result, Response):
                return prior_result
            if prior_result is not None:
                return JSONResponse(prior_result, status_code=202)
            state = await ctx.run(control_status_value, ctx)
            if state["firm_state"] != "stopped":
                return error_response(409, "not_stopped", "Stop execution fully before resuming.")
            if state["infrastructure_state"] != "stopped":
                return error_response(
                    409, "infrastructure_not_stopped", "VM shutdown is not confirmed."
                )
            try:
                from firm_sandbox.firm_paths import validate_firm_directories

                await ctx.run(validate_firm_directories, runtime.store.path.parent.parent)
            except (FirmError, OSError, ValueError, RuntimeError) as exc:
                return error_response(409, "unsafe_firm_directory", str(exc))
            result = await apply(
                "console_control.resume",
                payload,
                lambda: control.request_start() or {"status": "starting"},
            )
            if isinstance(result, Response):
                return result
            return JSONResponse(result, status_code=202)
        if action == "stop":
            result = await apply(
                "console_control.stop",
                {"action": action},
                lambda: control.stop(False),
            )
            if isinstance(result, Response):
                return result
            return JSONResponse(result)
        if action == "force-stop":
            if value.get("confirmed") is not True:
                return error_response(
                    400, "force_confirmation_required", "Force stop requires explicit confirmation."
                )
            result = await apply(
                "console_control.force_stop",
                {"action": action, "confirmed": True},
                lambda: control.stop(True),
            )
            if isinstance(result, Response):
                return result
            return JSONResponse(result)
        if action == "close":
            payload = {"action": action}
            prior_result = await prior("console_control.close", payload)
            if isinstance(prior_result, Response):
                return prior_result
            if prior_result is not None:
                return JSONResponse(prior_result, status_code=202)
            state = await ctx.run(control_status_value, ctx)
            if state["firm_state"] != "stopped" or state["infrastructure_state"] != "stopped":
                return error_response(
                    409,
                    "firm_running",
                    "Stop the firm and confirm VM shutdown before closing the host.",
                )
            result = await apply(
                "console_control.close",
                payload,
                lambda: control.request_close() or {"status": "closing"},
            )
            if isinstance(result, Response):
                return result
            return JSONResponse(result, status_code=202)
        return error_response(404, "unknown_control_action", "Control action does not exist.")

    async def analysis(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        section = request.path_params.get(
            "section",
            "conversations" if "conversation_id" in request.path_params else "readiness",
        )
        if section not in SECTIONS:
            return error_response(404, "not_found", "Analysis section does not exist")
        try:
            result = await ctx.run(
                AnalysisReader(
                    runtime.store.path, network_status=runtime.hosts.network_status
                ).read,
                section,
                from_at=request.query_params.get("from"),
                until=request.query_params.get("until"),
                employee_id=request.path_params.get("employee_id")
                or request.query_params.get("employee_id"),
                conversation_id=request.path_params.get("conversation_id"),
                limit=int(request.query_params.get("limit", "100")),
                cursor=request.query_params.get("cursor"),
                row_type=request.query_params.get("row_type"),
            )
            return JSONResponse(result)
        except AnalysisNotFound as exc:
            return error_response(404, "not_found", str(exc))
        except (AnalysisQueryError, ValueError) as exc:
            return error_response(400, "invalid_query", str(exc))
        except FirmError as exc:
            return error_response(503, "analysis_unavailable", str(exc))

    return [
        Route("/api/control/status", control_status, methods=["GET"]),
        Route("/api/control/{action}", control_action, methods=["POST"]),
        Route("/api/analysis/roles/{employee_id}/readiness", analysis, methods=["GET"]),
        Route("/api/analysis/conversations/{conversation_id}", analysis, methods=["GET"]),
        Route("/api/analysis/{section}", analysis, methods=["GET"]),
    ]
