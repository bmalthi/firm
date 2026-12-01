"""Owner-console mail, results, incidents and owner-request routes."""

from __future__ import annotations

import json
import re
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .accounts import incident_recovery, incident_resolution
from .analysis import AnalysisReader
from .console_context import ConsoleContext, error_response
from .errors import FirmError
from .messaging import MAX_BODY_BYTES, MAX_PARTICIPANTS
from .requests import normalize_denial_reason
from .store import OWNER


def regarding_value(db, message, now):
    kind, reference = message["regarding_kind"], message["regarding_id"]
    if kind is None:
        return None
    if kind == "incident":
        row = db.execute(
            "SELECT * FROM execution_incidents WHERE incident_id=?", (reference,)
        ).fetchone()
        resolution = (
            incident_resolution(row, now)
            if row
            else {
                "resolved_at": None,
                "resolved_by": None,
            }
        )
        status = (
            ("resolved" if resolution["resolved_at"] is not None else "open") if row else None
        )
    else:
        row = db.execute(
            "SELECT status,decided_at,decided_by FROM owner_requests WHERE request_id=?",
            (reference,),
        ).fetchone()
        status = row["status"] if row else None
        resolution = {
            "resolved_at": row["decided_at"] if row else None,
            "resolved_by": row["decided_by"] if row else None,
        }
    return {"kind": kind, "id": reference, "status": status, **resolution}


def messages_value(
    ctx: ConsoleContext,
    before: int | None,
    limit: int,
    view: str | None = None,
    scope: str = "all",
) -> dict:
    runtime = ctx.runtime
    with ctx.read() as db:
        conditions = []
        parameters: list[Any] = []
        join = ""
        columns = "m.*,c.audience_json"
        if scope == "between_roles":
            conditions.append(
                "NOT EXISTS (SELECT 1 FROM message_deliveries owner_delivery "
                "WHERE owner_delivery.message_id=m.message_id "
                "AND owner_delivery.employee_id=?)"
            )
            parameters.append(OWNER)
        if view is not None:
            join = " JOIN message_deliveries d ON d.message_id=m.message_id"
            columns += ",d.disposition,d.disposition_at"
            conditions.append("d.employee_id=?")
            parameters.append(OWNER)
            if view != "all":
                conditions.append("d.disposition=?")
                parameters.append("pending" if view == "new" else "dismissed")
        if before is not None:
            conditions.append("m.sequence<?")
            parameters.append(before)
        parameters.append(limit + 1)
        rows = list(
            db.execute(
                "SELECT "
                + columns
                + " FROM messages m JOIN conversations c USING(conversation_id)"
                + join
                + (" WHERE " + " AND ".join(conditions) if conditions else "")
                + " ORDER BY m.sequence DESC LIMIT ?",
                parameters,
            )
        )
        shown = rows[:limit]
        now = runtime.store.clock()
        envelopes = []
        for row in shown:
            envelope = runtime.messaging.envelope(row)
            envelope["reply_audience"] = json.loads(row["audience_json"])
            envelope["regarding"] = regarding_value(db, row, now)
            if view is not None:
                envelope["owner_delivery"] = {
                    "disposition": row["disposition"],
                    "disposition_at": row["disposition_at"],
                }
            envelopes.append(envelope)
    return {
        "messages": envelopes,
        "next_cursor": str(shown[-1]["sequence"]) if len(rows) > limit else None,
    }


def message_pagination(request: Request) -> tuple[int | None, int]:
    limit = int(request.query_params.get("limit", "50"))
    before_text = request.query_params.get("before")
    before = int(before_text) if before_text is not None else None
    if not 1 <= limit <= 100 or (before is not None and before <= 0):
        raise ValueError
    return before, limit


def results_value(ctx: ConsoleContext, limit: int) -> dict:
    runtime = ctx.runtime
    with ctx.read() as db:
        rows = db.execute(
            "SELECT m.*,c.audience_json,a.value AS attachment FROM messages m "
            "JOIN conversations c USING(conversation_id) "
            "JOIN message_deliveries d USING(message_id) "
            "JOIN json_each(m.attachments_json) a "
            "WHERE d.employee_id=? ORDER BY m.sequence DESC,CAST(a.key AS INTEGER) "
            "LIMIT ?",
            (OWNER, limit + 1),
        ).fetchall()
        return {
            "results": [
                {
                    **json.loads(row["attachment"]),
                    "message_id": row["message_id"],
                    "conversation_id": row["conversation_id"],
                    "subject": row["subject"],
                    **({"preview": " ".join(row["body"].split())[:80]}
                       if row["subject"] is None else {}),
                    "reply_audience": json.loads(row["audience_json"]),
                    "author": {
                        "employee_id": row["author_id"],
                        "address": row["author_address"],
                        "identity": row["author_identity"],
                    },
                    "created_at": row["created_at"],
                }
                for row in rows[:limit]
            ],
            "truncated": len(rows) > limit,
            "sampled_at": runtime.store.clock(),
        }


def incidents_value(ctx: ConsoleContext, recent):
    runtime = ctx.runtime
    with ctx.read() as db:
        now = runtime.store.clock()
        readiness = AnalysisReader.console_readiness(db, now)
        blocked = {}
        for role in readiness["rows"]:
            if role["activity"] in {"admitted", "running", "retired"}:
                continue
            for blocker in role["blockers"]:
                if "incident_id" in blocker and not blocker["alternative_account_usable"]:
                    blocked.setdefault(blocker["incident_id"], []).append(
                        {key: role[key] for key in ("employee_id", "address", "identity")}
                    )
        result = {}
        configured = runtime.accounts.config(db).get("accounts", {})
        for name, predicate, order, parameters in (
            (
                "open",
                "resolved_at IS NULL AND (until_at IS NULL OR until_at>?)",
                "created_at,incident_id",
                (now,),
            ),
            (
                "recent",
                "resolved_at IS NOT NULL OR until_at<=?",
                "COALESCE(resolved_at,until_at) DESC,created_at DESC,incident_id DESC LIMIT ?",
                (now, recent),
            ),
        ):
            result[name] = [
                {
                    **dict(row),
                    **incident_resolution(row, now),
                    **incident_recovery(row, configured),
                    "blocked_roles": blocked.get(row["incident_id"], []),
                }
                for row in db.execute(
                    "SELECT * FROM execution_incidents WHERE "
                    + predicate
                    + " ORDER BY "
                    + order,
                    parameters,
                )
            ]
        return result


def clear_incident_value(ctx: ConsoleContext, incident_id, operation_id):
    runtime = ctx.runtime
    with runtime.store.transaction() as db:
        return runtime.store.request(
            db, OWNER, operation_id, "clear_incident", {"incident_id": incident_id},
            lambda: runtime.accounts.clear(OWNER, incident_id),
        )


def routes(ctx: ConsoleContext) -> list[Route]:
    runtime = ctx.runtime

    async def messages(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        try:
            scope = request.query_params.get("scope", "all")
            if scope not in {"all", "between_roles"}:
                raise ValueError
            before, limit = message_pagination(request)
        except ValueError:
            return error_response(400, "invalid_query", "scope, limit or before cursor is invalid")
        return JSONResponse(await ctx.run(messages_value, ctx, before, limit, None, scope))

    async def inbox(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        try:
            view = request.query_params.get("view", "new")
            if view not in {"new", "all", "done"}:
                raise ValueError
            before, limit = message_pagination(request)
        except ValueError:
            return error_response(400, "invalid_query", "view, limit or before cursor is invalid")
        return JSONResponse(await ctx.run(messages_value, ctx, before, limit, view))

    async def results(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        try:
            limit = int(request.query_params.get("limit", "50"))
            if not 1 <= limit <= 200:
                raise ValueError
        except ValueError:
            return error_response(400, "invalid_query", "limit must be between 1 and 200")
        return JSONResponse(await ctx.run(results_value, ctx, limit))

    async def incidents(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        try:
            recent = int(request.query_params.get("recent", "50"))
            if not 0 <= recent <= 100:
                raise ValueError
        except ValueError:
            return error_response(400, "invalid_query", "recent must be between 0 and 100")
        return JSONResponse(await ctx.run(incidents_value, ctx, recent))

    async def request_list(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        return JSONResponse(await ctx.run(runtime.requests.listing, OWNER, recent=50))

    async def dismiss_messages(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        value = await ctx.parse_mutation(request)
        if isinstance(value, Response):
            return value
        try:
            result = await ctx.run(
                runtime.messaging.dismiss_exact, OWNER, value.get("message_ids"),
                request_id=value["operation_id"],
            )
        except FirmError as exc:
            return error_response(400, "message_refused", str(exc))
        return JSONResponse(result)

    async def clear_incident(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        value = await ctx.parse_mutation(request)
        if isinstance(value, Response):
            return value
        incident_id = value.get("incident_id")
        if not isinstance(incident_id, str) or not incident_id:
            return error_response(400, "invalid_incident", "Provide an incident_id.")
        try:
            result = await ctx.run(clear_incident_value, ctx, incident_id, value["operation_id"])
        except FirmError as exc:
            return error_response(400, "incident_refused", str(exc))
        return JSONResponse(result)

    async def send_message(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        value = await ctx.parse_mutation(request)
        if isinstance(value, Response):
            return value
        recipients, subject, body = value.get("recipients"), value.get("subject"), value.get("body")
        if (
            not isinstance(recipients, list)
            or not recipients
            or len(recipients) > MAX_PARTICIPANTS
            or any(not isinstance(item, str) or not item.strip() for item in recipients)
            or not isinstance(body, str)
            or len(body.encode("utf-8")) > MAX_BODY_BYTES
            or (subject is not None and not isinstance(subject, str))
        ):
            return error_response(
                400,
                "invalid_message",
                "Provide recipients and a message body within the service limits.",
            )
        try:
            result = await ctx.run(
                runtime.owner.send_mail,
                OWNER,
                recipients,
                body,
                subject=subject,
                attachments=value.get("attachments"),
                action_recipients=value.get("action_recipients"),
                request_id=value["operation_id"],
            )
        except FirmError as exc:
            return error_response(400, "message_refused", str(exc))
        return JSONResponse(result)

    async def reply_message(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        value = await ctx.parse_mutation(request)
        if isinstance(value, Response):
            return value
        message_id, body = value.get("message_id"), value.get("body")
        if (
            not isinstance(message_id, str)
            or not message_id
            or not isinstance(body, str)
            or len(body.encode("utf-8")) > MAX_BODY_BYTES
        ):
            return error_response(
                400, "invalid_message", "Provide a message id and a body within the service limit."
            )
        try:
            result = await ctx.run(
                runtime.owner.reply_mail,
                OWNER,
                message_id,
                body,
                attachments=value.get("attachments"),
                action_recipients=value.get("action_recipients"),
                request_id=value["operation_id"],
            )
        except FirmError as exc:
            return error_response(400, "reply_refused", str(exc))
        return JSONResponse(result)

    async def decide_request(request: Request) -> Response:
        denied = ctx.require_session(request)
        if denied is not None:
            return denied
        value = await ctx.parse_mutation(request)
        if isinstance(value, Response):
            return value
        request_id, action, reason = (
            value.get("request_id"),
            value.get("action"),
            value.get("reason"),
        )
        if not isinstance(request_id, str) or re.fullmatch(r"q[1-9][0-9]*", request_id) is None:
            return error_response(400, "invalid_request_id", "request_id is invalid.")
        if action not in {"grant", "deny"}:
            return error_response(400, "invalid_decision", "action must be grant or deny.")
        if action == "deny":
            try:
                reason = normalize_denial_reason(reason)
            except FirmError as exc:
                return error_response(400, "reason_required", str(exc))

        try:
            current = await ctx.run(runtime.requests.status, OWNER, request_id)
        except FirmError:
            return error_response(404, "request_not_found", "Owner request no longer exists.")
        expected = "granted" if action == "grant" else "denied"
        if current["status"] != "pending":
            if current["status"] == expected and (
                action != "deny" or current.get("decision_note") == reason
            ):
                return JSONResponse({"request_id": request_id, **current, "replayed": True})
            return error_response(
                409, "already_decided", f"Request is already {current['status']}."
            )
        if action == "grant" and ctx.sandbox is not None:
            runtime.hosts.sandbox = ctx.sandbox
        try:
            if action == "grant":
                result = await ctx.run(runtime.requests.grant, OWNER, request_id)
            else:
                result = await ctx.run(runtime.requests.deny, OWNER, request_id, reason)
        except (FirmError, OSError, RuntimeError, ValueError) as exc:
            # A service may have completed an external effect before its response was lost.
            # Prefer the durable request decision if it landed; otherwise force the owner
            # to inspect the refreshed request and service state before retrying.
            try:
                updated = await ctx.run(runtime.requests.status, OWNER, request_id)
            except FirmError:
                updated = None
            if updated and updated["status"] == expected and (
                action != "deny" or updated.get("decision_note") == reason
            ):
                return JSONResponse({"request_id": request_id, **updated, "replayed": True})
            if updated and updated["status"] in {"granted", "denied", "withdrawn"}:
                return error_response(
                    409, "already_decided", f"Request is now {updated['status']}."
                )
            message = (
                f"Decision outcome is not recorded: {exc}. Refresh and check the request "
                "and its resource before retrying."
            )
            return error_response(
                503,
                "decision_uncertain",
                message,
            )
        return JSONResponse({"request_id": request_id, "status": expected, "result": result})

    return [
        Route("/api/messages", messages, methods=["GET"]),
        Route("/api/inbox", inbox, methods=["GET"]),
        Route("/api/results", results, methods=["GET"]),
        Route("/api/incidents", incidents, methods=["GET"]),
        Route("/api/incidents/clear", clear_incident, methods=["POST"]),
        Route("/api/messages/send", send_message, methods=["POST"]),
        Route("/api/messages/reply", reply_message, methods=["POST"]),
        Route("/api/messages/dismiss", dismiss_messages, methods=["POST"]),
        Route("/api/requests", request_list, methods=["GET"]),
        Route("/api/requests/decide", decide_request, methods=["POST"]),
    ]
