"""Owner-console session, snapshot and role views."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import guidance
from .accounts import credentials_path
from .analysis_readiness import console_readiness
from .console_context import (
    MAX_DIAGNOSTIC_HISTORY,
    ConsoleContext,
    console_scope,
    error_response,
    level_view,
)
from .errors import FirmError
from .requests import pending_requests
from .store import OWNER
from .telemetry import context_policy


def hydrate_owner_facts(ctx: ConsoleContext, value):
    """Add current execution facts and measured usage to compact role pages."""
    runtime = ctx.runtime
    roles = value if isinstance(value, list) else [value.get("root"), *value.get("nodes", [])]
    roles = [role for role in roles if role is not None]
    if not roles:
        return value
    ids = [role["employee_id"] for role in roles]
    with ctx.read() as db:
        config = runtime.store.config(db)
        facts = _owner_facts(db, ids, config)
    enriched = []
    for role in roles:
        row = facts.rows.get(role["employee_id"])
        if row is None:
            enriched.append(role)
            continue
        execution = _execution_view(row, facts, config)
        enriched.append(
            {
                **role,
                "execution_profile": row["execution_profile"],
                "execution": execution,
                "level": level_view(row, facts.levels.get(role["employee_id"]), config),
                "guidance": facts.guidance_views[role["employee_id"]],
                "created_at": row["created_at"],
                "mandate_revision": facts.mandate_revisions.get(role["employee_id"]),
                "tokens": facts.tokens.get(role["employee_id"], {}),
                "context": facts.contexts.get(row["session_id"]),
                "hold_reason": row["hold_reason"],
                "recovery_episode": row["recovery_episode"],
                "retry_at": row["retry_at"],
                "pending_messages": facts.pending_messages.get(role["employee_id"], 0),
                "activation": facts.activations.get(role["employee_id"]),
            }
        )
    if isinstance(value, list):
        return enriched
    return {**value, "root": enriched[0], "nodes": enriched[1:]}


def _owner_facts(db, ids, config) -> SimpleNamespace:
    """Read the roles' rows and every per-role fact the owner's pages add, by employee ID."""
    placeholders = ",".join("?" for _ in ids)
    rows = {
        row["employee_id"]: row
        for row in db.execute(
            "SELECT * "
            f"FROM roles WHERE employee_id IN ({placeholders})",
            ids,
        )
    }
    levels = {
        row["employee_id"]: dict(row)
        for row in db.execute(
            "SELECT employee_id,state,reason FROM hire_levels "
            f"WHERE employee_id IN ({placeholders})",
            ids,
        )
    }
    guidance_rows = {
        row["employee_id"]: dict(row)
        for row in db.execute(
            f"SELECT * FROM role_guidance WHERE employee_id IN ({placeholders})",
            ids,
        )
    }
    guidance_views = {
        eid: guidance.view(db, row, config, guidance_rows.get(eid))
        for eid, row in rows.items()
    }
    mandate_revisions = {
        row["employee_id"]: row["revision"]
        for row in db.execute(
            "SELECT employee_id,MAX(revision) AS revision FROM mandates "
            f"WHERE employee_id IN ({placeholders}) GROUP BY employee_id",
            ids,
        )
    }
    activations = {
        row["employee_id"]: dict(row)
        for row in db.execute(
            "SELECT employee_id,activation_id,state,started_at,finished_at "
            "FROM activations "
            f"WHERE employee_id IN ({placeholders}) AND state IN ('admitted','running')",
            ids,
        )
    }
    pending_messages = {
        row["employee_id"]: row["count"]
        for row in db.execute(
            f"SELECT employee_id,COUNT(*) AS count FROM message_deliveries "
            f"WHERE employee_id IN ({placeholders}) AND disposition='pending' "
            "GROUP BY employee_id",
            ids,
        )
    }
    tokens = {
        row["employee_id"]: dict(row)
        for row in db.execute(
            "SELECT employee_id,SUM(input_tokens) AS input_tokens,"
            "SUM(output_tokens) AS output_tokens,"
            "SUM(cached_input_tokens) AS cached_input_tokens "
            f"FROM activation_usage WHERE employee_id IN ({placeholders}) "
            "GROUP BY employee_id",
            ids,
        )
    }
    native_models = {
        row["session_id"]: row["resolved_model"]
        for row in db.execute(
            "SELECT u.session_id,u.resolved_model FROM activation_usage u "
            "JOIN roles r ON r.session_id=u.session_id "
            f"WHERE r.employee_id IN ({placeholders}) AND u.resolved_model IS NOT NULL "
            "ORDER BY u.observed_at,u.rowid",
            ids,
        )
    }
    contexts = {
        row["session_id"]: dict(row)
        for row in db.execute(
            f"SELECT * FROM context_sessions WHERE employee_id IN ({placeholders})", ids
        )
    }
    bindings = {
        row["session_id"]: dict(row)
        for row in db.execute(
            "SELECT b.session_id,b.profile,b.provider,b.settings_json "
            "FROM execution_bindings b JOIN roles r ON r.session_id=b.session_id "
            f"WHERE r.employee_id IN ({placeholders})",
            ids,
        )
    }
    return SimpleNamespace(
        rows=rows,
        levels=levels,
        guidance_views=guidance_views,
        mandate_revisions=mandate_revisions,
        activations=activations,
        pending_messages=pending_messages,
        tokens=tokens,
        native_models=native_models,
        contexts=contexts,
        bindings=bindings,
    )


def _execution_view(row, facts, config) -> dict:
    """How the role runs: its retained session's settings, or its configured profile."""
    binding = facts.bindings.get(row["session_id"])
    settings = (
        json.loads(binding["settings_json"])
        if binding
        else config["profiles"].get(row["execution_profile"], {})
        if row["session_id"] is None
        else {}
    )
    if not binding and row["effort"] and settings:
        settings = {**settings, "effort": row["effort"]}
    window, fraction, reserve = context_policy(settings)
    context = facts.contexts.get(row["session_id"])
    return {
        "source": "retained_session"
        if binding
        else ("configured_profile" if row["session_id"] is None else "unavailable"),
        "profile": binding["profile"] if binding else row["execution_profile"],
        "provider": binding["provider"] if binding else settings.get("provider"),
        "model": settings.get("model"),
        "resolved_model": facts.native_models.get(row["session_id"]),
        "effort": settings.get("effort"),
        "context_window": context["soft_context_window"] if context else window,
        "context_advisory_fraction": context["advisory_fraction"] if context else fraction,
        "handoff_reserve": context["handoff_reserve"] if context else reserve,
    }


def snapshot_value(ctx: ConsoleContext) -> dict:
    runtime = ctx.runtime
    with ctx.read() as db:
        status = runtime.status()
        firm = runtime.store.firm(db)
        host = db.execute(
            "SELECT infrastructure_state FROM execution_host WHERE singleton=1"
        ).fetchone()
        tree = runtime.discovery.org_tree(OWNER, depth=2, max_nodes=50)
        tree_roles = [tree["root"], *tree["nodes"]]
        roles = hydrate_owner_facts(ctx, tree_roles)
        drain_outcomes = _drain_outcomes(db)
        failure_history = _failure_history(db)
        usage = runtime.usage_diagnostics(OWNER, employee_id=None, limit=100)
        names = {
            row["employee_id"]: row["address"]
            for row in db.execute("SELECT employee_id,address FROM roles")
        }
        for item in usage["sessions"]:
            item["address"] = names.get(item.get("employee_id"), "Runtime")
        github = _github_view(db)
        needs_you = {
            "owner_mail": db.execute(
                "SELECT COUNT(*) FROM message_deliveries "
                "WHERE employee_id=? AND disposition='pending'",
                (OWNER,),
            ).fetchone()[0],
            "requests": pending_requests(db, runtime.store.clock()),
        }
        accounts = _account_views(ctx, db)
        value = {
            "firm": {
                "firm_id": firm["firm_id"],
                "console_scope": console_scope(runtime.store.path, firm["firm_id"]),
                "state": firm["state"],
                "created_at": firm["created_at"],
            },
            "host_epoch": ctx.host_epoch,
            "console": {"state": "available"},
            "needs_you": needs_you,
            "readiness": console_readiness(
                db, runtime.store.clock(), can_select=runtime.levels.can_select()
            ),
            "infrastructure_state": host["infrastructure_state"] if host is not None else None,
            "github": github,
            "active": status["active"],
            "waiting_roles": status["waiting"],
            "held": status["held"],
            "roles": roles,
            "role_tree": {
                "remaining": tree["remaining"],
                "continuation": tree["continuation"],
            },
            "drain_outcomes": drain_outcomes,
            "failure_history": failure_history,
            "usage": usage,
            "accounts": accounts,
        }
    # Mac stations are probed outside the database, so the read snapshot is not
    # held open across that external work.
    value["mac"] = runtime.mac.summary()
    return value


def _drain_outcomes(db) -> list[dict]:
    """The latest drain requests and whether each work period exited with notes."""
    return [
        {
            "activation_id": row["activation_id"],
            "employee_id": row["employee_id"],
            "address": row["address"],
            "requested": row["drain_requested_at"] is not None,
            "requested_at": row["drain_requested_at"],
            "request_presented": row["drain_presented_at"] is not None,
            "handoff_saved": row["handoff_notes"] is not None,
            "confirmed_exit": row["state"] not in {"admitted", "running"}
            and row["finished_at"] is not None,
            "exit_without_notes": row["state"] not in {"admitted", "running"}
            and row["finished_at"] is not None
            and row["handoff_notes"] is None,
            "state": row["state"],
            "finished_at": row["finished_at"],
        }
        for row in db.execute(
            "SELECT a.*,r.address FROM activations a JOIN roles r USING(employee_id) "
            "WHERE drain_requested_at IS NOT NULL ORDER BY a.created_at DESC LIMIT ?",
            (MAX_DIAGNOSTIC_HISTORY,),
        )
    ]


def _failure_history(db) -> list[dict]:
    """The latest failed and interrupted work periods."""
    return [
        {
            "activation_id": row["activation_id"],
            "employee_id": row["employee_id"],
            "address": row["address"],
            "state": row["state"],
            "failure_category": row["failure_category"],
            "failure": row["failure"],
            "finished_at": row["finished_at"],
        }
        for row in db.execute(
            "SELECT a.*,r.address FROM activations a JOIN roles r USING(employee_id) "
            "WHERE state IN ('failed','interrupted') "
            "ORDER BY finished_at DESC LIMIT ?",
            (MAX_DIAGNOSTIC_HISTORY,),
        )
    ]


def _github_view(db) -> dict:
    """Role repositories, grants and revocations recorded for the firm's GitHub App."""
    return {
        "repositories": [
            dict(row)
            for row in db.execute(
                "SELECT g.repository,g.employee_id,r.address,g.purpose,g.created_at "
                "FROM github_repositories g JOIN roles r USING(employee_id) "
                "ORDER BY g.created_at"
            )
        ],
        "grants": [
            dict(row)
            for row in db.execute(
                "SELECT repository,address,access,source,created_at FROM github_grants "
                "ORDER BY repository,address"
            )
        ],
        "revocations": [
            dict(row)
            for row in db.execute(
                "SELECT repository,address,revoked_at FROM github_revocations "
                "ORDER BY repository,address"
            )
        ],
    }


def _account_views(ctx: ConsoleContext, db) -> dict:
    """Account status with each account's auth file, last admission and subscription quota."""
    runtime = ctx.runtime
    accounts = runtime.accounts.status()
    configured_accounts = runtime.store.config(db).get("accounts", {})
    last_started = {
        row["account_id"]: row["last_started_at"]
        for row in db.execute(
            "SELECT b.account_id,MAX(a.created_at) AS last_started_at "
            "FROM activations a JOIN execution_bindings b USING(session_id) "
            "GROUP BY b.account_id"
        )
    }
    for account in accounts["accounts"]:
        account_id = account["account_id"]
        auth_file = Path(configured_accounts[account_id]["auth_file"]).expanduser()
        account["auth_file"] = str(auth_file)
        account["default_auth_file"] = auth_file == credentials_path(
            account_id, account["provider"]
        )
        # Admission is the durable evidence, even if work finishes between polls.
        account["last_started_at"] = last_started.get(account_id)
        if account["provider"] in {"claude", "codex", "agy"}:
            account["subscription_quota"] = ctx.quota_observer.snapshot(
                account["account_id"],
                runtime.accounts.subscription_reading(db, account["account_id"]),
                provider=account["provider"],
            )
    return accounts


def role_tree_value(ctx: ConsoleContext, **kwargs):
    with ctx.read():
        return hydrate_owner_facts(ctx, ctx.runtime.discovery.org_tree(OWNER, **kwargs))


def role_search_value(ctx: ConsoleContext, **kwargs):
    with ctx.read():
        result = ctx.runtime.discovery.find_roles(OWNER, **kwargs)
        result["roles"] = hydrate_owner_facts(ctx, result["roles"])
        return result


def role_detail_value(
    ctx: ConsoleContext, employee_id: str, section: str, cursor: str | None
) -> dict:
    runtime = ctx.runtime
    with ctx.read() as db:
        result = runtime.discovery.get_role(
            OWNER,
            employee_id=employee_id,
            section=section,
            cursor=cursor,
            activation_id=None,
        )
        role = runtime.store.role(db, employee_id)
        activation = db.execute(
            "SELECT activation_id,state,started_at,finished_at FROM activations "
            "WHERE employee_id=? AND state IN ('admitted','running') "
            "ORDER BY created_at DESC LIMIT 1",
            (employee_id,),
        ).fetchone()
        pending_messages = db.execute(
            "SELECT COUNT(*) FROM message_deliveries "
            "WHERE employee_id=? AND disposition='pending'",
            (employee_id,),
        ).fetchone()[0]
        config = runtime.store.config(db)
        record = runtime.levels.record(db, employee_id)
        guidance_view = guidance.view(db, role, config)
    result["owner_facts"] = {
        "execution_profile": role["execution_profile"],
        "level": level_view(role, record, config),
        "guidance": guidance_view,
        "hold_reason": role["hold_reason"],
        "attempt_count": role["attempt_count"],
        "retry_at": role["retry_at"],
        "pending_messages": pending_messages,
        "activation": dict(activation) if activation is not None else None,
    }
    return result


def routes(ctx: ConsoleContext) -> list[Route]:
    runtime = ctx.runtime

    async def session_info(request: Request) -> Response:
        def firm_id_value():
            with ctx.read() as db:
                return runtime.store.firm(db)["firm_id"]

        firm_id = await ctx.run(firm_id_value)
        return JSONResponse(
            {
                "principal": OWNER,
                "firm_id": firm_id,
                "console_scope": console_scope(runtime.store.path, firm_id),
            }
        )

    async def snapshot(request: Request) -> Response:
        return JSONResponse(await ctx.run(snapshot_value, ctx))

    async def role_tree(request: Request) -> Response:
        try:
            depth = int(request.query_params.get("depth", "2"))
            limit = int(request.query_params.get("limit", "50"))
            root = request.query_params.get("root") or None
            cursor = request.query_params.get("cursor") or None
            result = await ctx.run(
                role_tree_value,
                ctx,
                root=root,
                depth=depth,
                max_nodes=limit,
                cursor=cursor,
            )
        except (FirmError, TypeError, ValueError) as exc:
            return error_response(400, "invalid_role_tree", str(exc))
        return JSONResponse(result)

    async def role_search(request: Request) -> Response:
        try:
            limit = int(request.query_params.get("limit", "20"))
            query = request.query_params.get("query", "")
            cursor = request.query_params.get("cursor") or None
            result = await ctx.run(
                role_search_value,
                ctx,
                query=query,
                limit=limit,
                cursor=cursor,
            )
        except (FirmError, TypeError, ValueError) as exc:
            return error_response(400, "invalid_role_search", str(exc))
        return JSONResponse(result)

    async def role_detail(request: Request) -> Response:
        try:
            section = request.query_params.get("section", "profile")
            if section not in {"profile", "mandate"}:
                raise ValueError("the console exposes profiles and mandates only")
            cursor = request.query_params.get("cursor") or None
            employee_id = request.path_params["employee_id"]
            result = await ctx.run(role_detail_value, ctx, employee_id, section, cursor)
            return JSONResponse(result)
        except (FirmError, TypeError, ValueError) as exc:
            return error_response(400, "invalid_role_detail", str(exc))

    return [
        Route("/api/session", session_info, methods=["GET"]),
        Route("/api/snapshot", snapshot, methods=["GET"]),
        Route("/api/roles/tree", role_tree, methods=["GET"]),
        Route("/api/roles/search", role_search, methods=["GET"]),
        Route("/api/roles/{employee_id}", role_detail, methods=["GET"]),
    ]
