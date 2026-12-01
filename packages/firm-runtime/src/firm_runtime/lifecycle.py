"""Durable role registration, employment, and mandate authority."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from firm_sandbox import Layout
from firm_sandbox.firm_paths import firm_identifier

from . import analysis_history, github, github_app, guidance
from .accounts import validate_accounts
from .addresses import require_address, require_slug
from .appointments import Appointments, validate_periods
from .discovery import identity
from .errors import ConfigurationError, FirmError
from .github import validate_github
from .levels import founder_execution, hire_execution, validate_staffing, with_staffing_defaults
from .levels import register as register_level
from .notify import validate_owner
from .prompt_resources import render
from .reminders import cancel_for_role
from .requests import withdraw_role
from .store import CONTROL_PRIORITY, OPERATIONS, OWNER, Store, encoded
from .telemetry import validate_context_policy
from .workspaces import grants_for, sandbox_role_id

FOUNDER_ID = "founder"
MAX_REASON_BYTES = 8 * 1024
MAX_MANDATE_BYTES = 128 * 1024


def require_firm_id(firm_id) -> str:
    """``firm_id`` if it is one under the sandbox's firm ID grammar, else a FirmError."""
    try:
        return firm_identifier(firm_id)
    except ValueError:
        raise FirmError(f"invalid firm_id: {firm_id!r}") from None


class Lifecycle:
    """Own the small, trusted lifecycle domain API for one firm's store."""

    def __init__(
        self,
        store: Store,
        messaging: Any,
    ) -> None:
        self.store = store
        self.appointments = Appointments(store, messaging)
        self.messaging = messaging
        self.provision_role: Callable[[str], None] | None = None
        # The execution host replaces this with its sandbox's per-role layout on entry;
        # offline previews use the same pure function.
        self.layout_for: Callable[[str], Layout] = lambda employee_id: Layout.for_role(
            sandbox_role_id(employee_id)
        )

    def initialize(self, firm_id: str, mandate: str, config: dict) -> dict:
        """Create a stopped firm and its one founder birth opportunity."""
        require_firm_id(firm_id)
        _require_mandate(mandate)
        normalized_config = validate_config(config)
        config_json = encoded(normalized_config)
        app = None
        if "github" in normalized_config:
            with self.store.read() as db:
                initialized = db.execute("SELECT 1 FROM firm").fetchone() is not None
            if not initialized:
                app = github_app.connect(normalized_config["github"])

        with self.store.transaction() as db:
            existing = db.execute("SELECT * FROM firm WHERE singleton=1").fetchone()
            if existing is not None:
                if (
                    existing["firm_id"] != firm_id
                    or existing["initial_mandate"] != mandate
                    or existing["config_json"] != config_json
                ):
                    raise FirmError("firm is already initialized with different inputs")
                founder = self.store.role(db, FOUNDER_ID)
                return {
                    "firm": _firm_view(dict(existing)),
                    "founder": self._role_view(db, founder, include_execution=True),
                }

            now = self.store.clock()
            db.execute(
                "INSERT INTO firm(singleton,firm_id,config_json,initial_mandate,state,created_at) "
                "VALUES(1,?,?,?,'stopped',?)",
                (firm_id, config_json, mandate, now),
            )
            founder_profile, founder_effort = founder_execution(normalized_config)
            _insert_role(
                db, FOUNDER_ID, "founder", OWNER, "founder", founder_profile, founder_effort, now
            )
            _insert_first_mandate(db, FOUNDER_ID, OWNER, mandate, "Initial owner mandate", now)
            if normalized_config.get("staffing"):
                guidance.register(db, FOUNDER_ID)
            if app is not None:
                github.record_app(db, app)
            self.store.request_execution(
                db,
                FOUNDER_ID,
                "birth",
                CONTROL_PRIORITY,
                source_id=FOUNDER_ID,
            )
            firm = self.store.firm(db)
            founder = self.store.role(db, FOUNDER_ID)
            analysis_history.role_changed(db, now, None, FOUNDER_ID)
            return {
                "firm": _firm_view(firm),
                "founder": self._role_view(db, founder, include_execution=True),
            }

    def hire(
        self,
        actor_id: str,
        slug: str,
        mandate: str,
        execution_profile: str | None = None,
        *,
        request_id: str,
        temporary_periods: int | None = None,
    ) -> dict:
        """Durably hire one direct report and queue its first work period."""
        if temporary_periods is not None:
            validate_periods(temporary_periods)
        require_slug(slug, "role slug")
        if slug == "work":
            raise FirmError("role slug is reserved for workspace structure")
        _require_mandate(mandate)
        if execution_profile is not None and (
            not isinstance(execution_profile, str) or not execution_profile
        ):
            raise FirmError("execution_profile must be a non-empty string")

        payload = {
            "slug": slug,
            "mandate": mandate,
            "execution_profile": execution_profile,
            "temporary_periods": temporary_periods,
        }
        with self.store.transaction() as db:
            if actor_id in {OWNER, OPERATIONS}:
                raise FirmError("only an active employee may hire a direct report")
            actor = self.store.require_actor(db, actor_id)
            if self.appointments.terms(db, actor_id)["kind"] == "temporary":
                raise FirmError("temporary employees cannot hire direct reports")
            config = self.store.config(db)
            address = f"{actor['address']}/{slug}"
            require_address(address)

            def create() -> dict:
                if execution_profile is None:
                    selected_profile, effort = hire_execution(config)
                else:
                    selected_profile, effort = execution_profile, None
                if selected_profile not in config["profiles"]:
                    raise ConfigurationError("execution_profile is not configured for this firm")
                occupied = db.execute(
                    "SELECT 1 FROM roles WHERE address=? AND employment!='retired'",
                    (address,),
                ).fetchone()
                if occupied is not None:
                    raise FirmError("role address is already in use")
                employee_id = self.store.allocate_employee_id(db)
                now = self.store.clock()
                try:
                    _insert_role(
                        db, employee_id, address, actor_id, address, selected_profile, effort, now
                    )
                except sqlite3.IntegrityError as exc:
                    raise FirmError("employee identity or role address is already in use") from exc
                _insert_first_mandate(
                    db, employee_id, actor_id, mandate, "Initial delegated mandate", now
                )
                if config.get("staffing"):
                    guidance.register(db, employee_id)
                if self.provision_role is not None:
                    self.provision_role(employee_id)
                self.store.request_execution(
                    db,
                    employee_id,
                    "birth",
                    CONTROL_PRIORITY,
                    source_id=employee_id,
                )
                if temporary_periods is not None:
                    db.execute(
                        "INSERT INTO appointments VALUES(?, 'temporary', ?, 0)",
                        (employee_id, temporary_periods),
                    )
                if execution_profile is None and config.get("staffing"):
                    # The chooser decides the level before the first work period.
                    register_level(db, employee_id, now)
                role = self.store.role(db, employee_id)
                analysis_history.role_changed(db, now, None, employee_id)
                return self._hire_result(db, role, temporary_periods)

            return self.store.request(db, actor_id, request_id, "hire", payload, create)

    def _hire_result(self, db: sqlite3.Connection, role: dict, temporary_periods) -> dict:
        """The new hire's view, appointment terms and the access its first period gets."""
        employee_id = role["employee_id"]
        access = grants_for(
            self.store, employee_id, self.layout_for(employee_id)
        ).references
        return {
            **self._role_view(db, role, include_execution=True, include_public_text=False),
            "status": "pending",
            "appointment": self.appointments.terms(db, employee_id),
            "access_on_activation": access,
            "related_actions": ["send", "revise_mandate", "fire"]
            + (["renew_temporary", "promote"] if temporary_periods is not None else []),
        }

    def revise_mandate(
        self,
        actor_id: str,
        employee_id: str | None,
        expected_revision: int,
        mandate: str,
        *,
        address: str | None = None,
        reason: str = "",
        request_id: str,
    ) -> dict:
        """Append an authorized mandate revision with optimistic concurrency."""
        if (address is None) == (employee_id is None):
            raise FirmError("supply exactly one of address or employee_id")
        _require_revision(expected_revision)
        _require_mandate(mandate)
        _require_reason(reason, required=False)
        payload = {
            **({"role": address} if address is not None else {"employee_id": employee_id}),
            "expected_revision": expected_revision,
            "mandate": mandate,
            "reason": reason,
        }
        with self.store.transaction() as db:
            self.store.require_actor(db, actor_id)

            def revise() -> dict:
                target = (
                    self.store.current_role(db, address)
                    if address is not None
                    else self.store.role(db, employee_id)
                )
                target_id = target["employee_id"]
                if target["employment"] == "retired":
                    raise FirmError("cannot revise a retired employee's mandate")
                owner_revision = actor_id == OWNER and target_id == FOUNDER_ID
                manager_revision = target["manager_id"] == actor_id and actor_id != OWNER
                if not owner_revision and not manager_revision:
                    raise FirmError("only the direct manager may revise this mandate")
                current = _mandate(db, target_id)
                if current["revision"] != expected_revision:
                    raise FirmError(
                        "mandate revision conflict: "
                        f"expected {expected_revision}, current is {current['revision']}"
                    )
                revision = expected_revision + 1
                db.execute(
                    "INSERT INTO mandates(employee_id,revision,author_id,body,reason,created_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (target_id, revision, actor_id, mandate, reason, self.store.clock()),
                )
                if self.store.config(db).get("staffing"):
                    guidance.request_reassessment(db, target_id, revision)
                role = self.store.role(db, target_id)
                result = {
                    **self._role_view(db, role, include_public_text=False),
                    "status": "updated",
                }
                if owner_revision:
                    explanation = reason or render(
                        "notices", "owner_mandate_revision_default_explanation"
                    )
                    self.messaging.notice(
                        db,
                        [target_id],
                        render(
                            "notices",
                            "owner_mandate_revision_body",
                            revision=revision,
                            explanation=explanation,
                        ),
                        subject=render(
                            "notices", "owner_mandate_revision_subject", revision=revision
                        ),
                        priority=CONTROL_PRIORITY,
                        wake=True,
                    )
                return result

            return self.store.request(db, actor_id, request_id, "revise_mandate", payload, revise)

    def get_role(self, actor_id: str, employee_id: str) -> dict:
        """Return public role facts and the current authoritative mandate."""
        with self.store.read() as db:
            self.store.require_actor(db, actor_id)
            return self._role_view(db, self.store.role(db, employee_id))

    def fire(
        self,
        actor_id: str,
        employee_id: str | None = None,
        *,
        address: str | None = None,
        reason: str,
        request_id: str,
    ) -> dict:
        """Retire one direct report while preserving its execution and drive workspace.

        Retirement stops new admissions and stops a work period already running, as the
        owner's stop-role does; pending reminders and requests end now.
        """
        if (address is None) == (employee_id is None):
            raise FirmError("supply exactly one of address or employee_id")
        _require_reason(reason, required=True)
        payload = {
            **({"role": address} if address is not None else {"employee_id": employee_id}),
            "reason": reason,
        }
        with self.store.transaction() as db:
            self.store.require_actor(db, actor_id)

            def retire() -> dict:
                target = (
                    self.store.current_role(db, address)
                    if address is not None
                    else self.store.role(db, employee_id)
                )
                target_id = target["employee_id"]
                if target_id == FOUNDER_ID:
                    raise FirmError("the founder cannot be fired")
                if target["manager_id"] != actor_id:
                    raise FirmError("only the direct manager may fire this employee")
                if target["employment"] != "retired":
                    descendant = db.execute(
                        """WITH RECURSIVE descendants(employee_id,employment) AS (
                               SELECT employee_id,employment FROM roles WHERE manager_id=?
                               UNION ALL
                               SELECT r.employee_id,r.employment FROM roles AS r
                               JOIN descendants AS d ON r.manager_id=d.employee_id
                           )
                           SELECT employee_id FROM descendants
                           WHERE employment!='retired' LIMIT 1""",
                        (target_id,),
                    ).fetchone()
                    if descendant is not None:
                        raise FirmError("cannot fire an employee with live descendants")
                    db.execute(
                        "UPDATE roles SET employment='retired',hold_reason=NULL,retry_at=NULL "
                        "WHERE employee_id=?",
                        (target_id,),
                    )
                    # A retired role has no Firm tools or credential refresh, so its open
                    # run is stopped the way stop-role stops one; the dispatcher ends it.
                    for (activation_id,) in db.execute(
                        "SELECT activation_id FROM activations WHERE employee_id=? "
                        "AND state IN ('admitted','running')",
                        (target_id,),
                    ).fetchall():
                        db.execute(
                            "UPDATE activations SET token_hash=NULL WHERE activation_id=?",
                            (activation_id,),
                        )
                        db.execute(
                            "UPDATE sandbox_runs SET stop_cause='owner_stop' "
                            "WHERE activation_id=? AND stop_cause IS NULL",
                            (activation_id,),
                        )
                    db.execute("DELETE FROM execution_requests WHERE employee_id=?", (target_id,))
                    db.execute("DELETE FROM role_dependencies WHERE employee_id=?", (target_id,))
                    db.execute(
                        "DELETE FROM hire_levels WHERE employee_id=? AND state='pending'",
                        (target_id,),
                    )
                    db.execute(
                        "DELETE FROM role_guidance WHERE employee_id=? AND state='pending'",
                        (target_id,),
                    )
                    db.execute("DELETE FROM github_grants WHERE address=?", (target["address"],))
                    cancel_for_role(db, target_id, self.store.clock())
                    self.messaging.retire(db, target_id)
                    withdraw_role(db, self.store.clock(), target_id)
                    analysis_history.role_changed(db, self.store.clock(), target, target_id)
                role = self.store.role(db, target_id)
                return {
                    "employee_id": role["employee_id"],
                    "address": role["address"],
                    "employment": role["employment"],
                    "status": "retired",
                    "files": "preserved",
                    "reason": reason,
                }

            return self.store.request(db, actor_id, request_id, "fire", payload, retire)

    def _role_view(
        self,
        db: sqlite3.Connection,
        role: dict,
        *,
        include_execution: bool = False,
        include_public_text: bool = True,
    ) -> dict:
        profile = role["public_profile"]
        mandate = _mandate(db, role["employee_id"])
        result = {
            "employee_id": role["employee_id"],
            "address": role["address"],
            "identity": identity(role),
            "manager_id": role["manager_id"],
            "employment": role["employment"],
            "accepts_mail": role["employment"] != "retired",
            "profile": profile if include_public_text else None,
            "mandate": mandate,
        }
        if not include_public_text:
            result["mandate"] = {key: value for key, value in mandate.items() if key != "body"}
            result["mandate"]["digest"] = hashlib.sha256(
                mandate["body"].encode("utf-8")
            ).hexdigest()
        if include_execution:
            result["execution_profile"] = role["execution_profile"]
        return result


def validate_config(config: dict) -> dict:
    if not isinstance(config, dict):
        raise FirmError("config must be a mapping")
    # Normalization adds generated staffing profiles and default credential paths.
    # Keep validation free of surprising mutations to the caller's parsed config.
    config = deepcopy(config)
    max_active = config.get("max_active")
    if type(max_active) is not int or max_active <= 0:
        raise FirmError("config.max_active must be a positive integer")
    profiles = config.get("profiles")
    if not isinstance(profiles, dict):
        raise FirmError("config.profiles must be a mapping")
    if any(not isinstance(name, str) or not name for name in profiles):
        raise FirmError("config profile names must be non-empty strings")
    # With a staffing chooser, the founder defaults to the high class and hires
    # take the chooser's decision; explicit profiles remain valid when given.
    config = with_staffing_defaults(config)
    profiles = config["profiles"]
    validate_staffing(config)
    chooser = config["staffing"] is not False
    founder_profile = config.get("founder_profile")
    if founder_profile is None and chooser:
        pass
    elif not isinstance(founder_profile, str) or not founder_profile:
        raise FirmError("config.founder_profile must be a non-empty string")
    elif founder_profile not in profiles:
        raise FirmError("config.founder_profile must name a configured profile")
    default_profile = config.get("default_profile", founder_profile)
    if (default_profile is not None or not chooser) and (
        not isinstance(default_profile, str) or default_profile not in profiles
    ):
        raise FirmError("config.default_profile must name a configured profile")
    retry_delays = config.get("retry_delays", [60, 300, 1800])
    if (
        not isinstance(retry_delays, list)
        or len(retry_delays) != 3
        or any(
            isinstance(delay, bool)
            or not isinstance(delay, (int, float))
            or not math.isfinite(delay)
            or delay <= 0
            for delay in retry_delays
        )
    ):
        raise FirmError("config.retry_delays must contain exactly three positive finite delays")
    for name, profile in profiles.items():
        if not isinstance(profile, dict):
            raise FirmError(f"invalid execution profile {name}")
        provider = profile.get("provider")
        if provider is not None and not isinstance(provider, str):
            raise FirmError(f"invalid execution profile provider for {name}")
        validate_context_policy(profile, name)
    validate_accounts(config)
    validate_github(config)
    validate_owner(config)
    try:
        encoded(config)
    except (TypeError, ValueError) as exc:
        raise FirmError("config must be JSON serializable") from exc
    return config


def _firm_view(firm: dict) -> dict:
    return {
        "firm_id": firm["firm_id"],
        "state": firm["state"],
        "config": json.loads(firm["config_json"]),
    }


def _insert_role(
    db: sqlite3.Connection,
    employee_id: str,
    address: str,
    manager_id: str,
    role_identity: str,
    profile: str,
    effort: str | None,
    now: float,
) -> None:
    """Insert an active role with no public profile, in its first recovery episode."""
    db.execute(
        """INSERT INTO roles(
               employee_id,address,manager_id,identity,public_profile,employment,
               execution_profile,effort,recovery_episode,created_at
           ) VALUES(?,?,?,?,?,'active',?,?,?,?)""",
        (
            employee_id,
            address,
            manager_id,
            role_identity,
            "",
            profile,
            effort,
            f"{employee_id}:1",
            now,
        ),
    )


def _insert_first_mandate(
    db: sqlite3.Connection, employee_id: str, author_id: str, body: str, reason: str, now: float
) -> None:
    """Insert a role's revision-0 mandate."""
    db.execute(
        "INSERT INTO mandates(employee_id,revision,author_id,body,reason,created_at) "
        "VALUES(?,0,?,?,?,?)",
        (employee_id, author_id, body, reason, now),
    )


def _mandate(db: sqlite3.Connection, employee_id: str) -> dict:
    row = db.execute(
        "SELECT revision,author_id,body,reason FROM mandates "
        "WHERE employee_id=? ORDER BY revision DESC LIMIT 1",
        (employee_id,),
    ).fetchone()
    if row is None:
        raise FirmError("employee has no authoritative mandate")
    return dict(row)


def _require_mandate(mandate: str) -> None:
    if not isinstance(mandate, str) or not mandate.strip():
        raise FirmError("mandate must be a non-empty string")
    if len(mandate.encode()) > MAX_MANDATE_BYTES:
        raise FirmError(f"mandate must be at most {MAX_MANDATE_BYTES // 1024} KiB")


def _require_revision(revision: int) -> None:
    if type(revision) is not int or revision < 0:
        raise FirmError("expected_revision must be a non-negative integer")


def _require_reason(reason: str, *, required: bool) -> None:
    if not isinstance(reason, str) or (required and not reason.strip()):
        requirement = "non-empty " if required else ""
        raise FirmError(f"reason must be a {requirement}string")
    if len(reason.encode("utf-8")) > MAX_REASON_BYTES:
        raise FirmError(f"reason exceeds {MAX_REASON_BYTES} bytes")
