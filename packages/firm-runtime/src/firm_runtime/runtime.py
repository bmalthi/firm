"""Durable admission and execution transitions, independent of a provider process."""

import hashlib
import json
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

from firm_sandbox.firm_paths import FirmDirectory

from . import analysis_history, guidance
from .accounts import Accounts
from .discovery import Discovery, identity
from .errors import AuthError, FirmError
from .execution_activity import record_activity
from .github import GitHubAccess
from .hosts import NetworkHosts
from .levels import Levels
from .lifecycle import Lifecycle
from .llm_service import LlmService
from .mac_lease import MacLease
from .messaging import Messaging
from .orientation import orientation_for_admission
from .owner import OwnerControls
from .prompt_resources import render
from .provider_contract import Invocation
from .reminders import Reminders
from .requests import OwnerRequests
from .scheduling import IDLE_REVIEW_SOURCE, acknowledge_opportunities
from .store import CONTROL_PRIORITY, OPERATIONS, ORDINARY_PRIORITY, OWNER, Store, encoded
from .summaries import SummaryService
from .telemetry import ContextTelemetry, handoff_checklist
from .tools import RoleTools

ACTIVE = ("admitted", "running")
RETRY_DELAYS = (60, 300, 1800)
WAKE_REASONS = {
    "idle_inbox_review",
    "message",
    "owner_resume",
    "owner_fresh_route",
    "renew_temporary",
    "promote",
    "authorized_retry",
    "dependency_recovery",
}


def _next_recovery(role: dict) -> str:
    revision = int(role["recovery_episode"].rsplit(":", 1)[1]) + 1
    return f"{role['employee_id']}:{revision}"


class Runtime:
    def __init__(self, store: Store):
        self.store = store
        self.accounts = Accounts(self)
        self.llm_service = LlmService(self)
        self.summary_service = SummaryService(store=store, capacity=self.accounts)
        self.messaging = Messaging(store, summary_service=self.summary_service)
        self.lifecycle = Lifecycle(store, self.messaging)
        self.appointments = self.lifecycle.appointments
        self.context = ContextTelemetry(self)
        self.discovery = Discovery(store)
        self.levels = Levels(self)
        self.reminders = Reminders(store, self.messaging)
        self.owner = OwnerControls(self)
        self.mac = MacLease(self)
        self.github = GitHubAccess(self)
        self.hosts = NetworkHosts(self)
        self.requests = OwnerRequests(self, [self.hosts, self.github, self.mac])

    def status(self) -> dict:
        with self.store.read() as db:
            firm = self.store.firm(db)
            return {
                "firm_id": firm["firm_id"],
                "state": firm["state"],
                "active": [
                    dict(r)
                    for r in db.execute(
                        "SELECT activation_id,employee_id,state,drain_requested_at,"
                        "drain_presented_at,next_intent FROM activations "
                        "WHERE state IN ('admitted','running') ORDER BY created_at"
                    )
                ],
                "waiting": db.execute(
                    "SELECT COUNT(DISTINCT o.employee_id) FROM scheduling_opportunities o "
                    "WHERE NOT EXISTS(SELECT 1 FROM activations a WHERE "
                    "a.employee_id=o.employee_id AND a.state IN ('admitted','running'))"
                ).fetchone()[0],
                "temporary_appointments": [
                    dict(r)
                    for r in db.execute(
                        "SELECT t.* FROM appointments t JOIN roles r USING(employee_id) "
                        "WHERE t.kind='temporary' AND r.employment!='retired' ORDER BY r.address"
                    )
                ],
                "held": [
                    dict(r)
                    for r in db.execute(
                        "SELECT employee_id,hold_reason,recovery_episode,attempt_count,retry_at "
                        "FROM roles WHERE hold_reason IS NOT NULL OR retry_at IS NOT NULL"
                    )
                ],
            }

    def request_start(self, *, launching: bool = False) -> dict:
        """Ask the firm's execution host to start the stopped firm; the one start request.

        The request is a durable row. Every start the host makes answers one, taking it in
        the transaction that opens the start (``take_start_request``), and a stop before
        then cancels it, so the console's Resume, ``firm start`` in another process and a
        launching host's own first start are all asked, and cancelled, the same way.
        Asking again while a request waits changes nothing. Returns ``requested`` once the
        row is recorded or while one waits, ``starting`` while a start is under way and
        ``running`` for a running firm.

        Refuses while a stop is still draining, and for a firm directory other users could
        write, since that is the firm the host would start. Unless ``launching``, it also
        refuses while VM shutdown after a failed start is unconfirmed; a launching host
        starts from whatever state the last host left its VMs in.
        """
        if self.store.directory is None:
            raise FirmError("scratch state has no firm directory for a host to start")
        FirmDirectory(self.store.directory.root)
        with self.store.transaction() as db:
            state = self.store.firm(db)["state"]
            # A launching host boots a firm left running by a host that ended.
            if state == "running" and not launching:
                return {"status": "running"}
            if state in {"draining", "stopping"}:
                raise FirmError(
                    "the firm is still stopping; wait until `firm status` shows it stopped, "
                    "or end its runs now with `firm stop --force`, then start it again"
                )
            if db.execute("SELECT 1 FROM start_request").fetchone() is not None:
                return {"status": "requested"}
            if not launching:
                host = db.execute(
                    "SELECT infrastructure_state FROM execution_host WHERE singleton=1"
                ).fetchone()
                infrastructure = host["infrastructure_state"] if host is not None else "stopped"
                if infrastructure == "starting":
                    return {"status": "starting"}
                if infrastructure != "stopped":
                    raise FirmError(
                        "the firm's VMs have not confirmed shutdown after a failed start; "
                        "wait until `firm status` shows the sandbox stopped, or use "
                        "`firm stop --force`, then start it again"
                    )
            db.execute("INSERT INTO start_request VALUES(1,?)", (self.store.clock(),))
        return {"status": "requested"}

    def start_requested(self) -> bool:
        """Whether a start request waits for the host."""
        with self.store.read() as db:
            return db.execute("SELECT 1 FROM start_request").fetchone() is not None

    def take_start_request(self, db) -> bool:
        """Remove the waiting start request in the transaction that opens the start."""
        return db.execute("DELETE FROM start_request").rowcount > 0

    def start(self) -> dict:
        with self.store.transaction() as db:
            firm = self.store.firm(db)
            if firm["state"] in {"draining", "stopping"}:
                raise FirmError("finish stopping existing execution before starting")
            host = db.execute(
                "SELECT infrastructure_state FROM execution_host WHERE singleton=1"
            ).fetchone()
            if host is not None and host["infrastructure_state"] != "running":
                raise FirmError("firm VMs are not ready")
            guidance.reconcile(db, self)
            db.execute("UPDATE firm SET state='running'")
            analysis_history.firm_changed(db, self.store.clock(), firm["state"])
        # Background services open only for a firm that actually started.
        self.summary_service.open()
        self.levels.open()
        return self.status()

    def stop(self, force: bool = False) -> dict:
        """Close admission. Dispatcher must separately verify actual execution exit."""
        self.levels.close()
        self.summary_service.close()
        with self.store.transaction() as db:
            firm = self.store.firm(db)
            active = list(
                db.execute(
                    "SELECT employee_id FROM activations WHERE state IN ('admitted','running')"
                )
            )
            state = "stopping" if force or firm["state"] == "stopping" else "draining"
            host = db.execute(
                "SELECT infrastructure_state FROM execution_host WHERE singleton=1"
            ).fetchone()
            stopping = active or (host is not None and host["infrastructure_state"] != "stopped")
            # A stop cancels a start the host has not taken yet.
            db.execute("DELETE FROM start_request")
            db.execute("UPDATE firm SET state=?", (state if stopping else "stopped",))
            analysis_history.firm_changed(db, self.store.clock(), firm["state"])
            if active and not force:
                db.execute(
                    "UPDATE activations SET drain_requested_at=COALESCE(drain_requested_at,?) "
                    "WHERE state IN ('admitted','running')",
                    (self.store.clock(),),
                )
            return self.status()

    def _mail_waiting(
        self, db, activation: dict, *, observed_sequence: int | None = None
    ) -> dict | None:
        """Mail after the last observed sequence, preserving arrivals beyond a peek watermark."""
        employee_id = activation["employee_id"]
        seen = activation["mail_presented_sequence"] or 0
        if observed_sequence is not None:
            seen = max(seen, observed_sequence)
            db.execute(
                "UPDATE activations SET mail_presented_sequence=? WHERE activation_id=?",
                (seen, activation["activation_id"]),
            )
        arrivals = self.messaging.pending_after(db, employee_id, seen)
        if not arrivals:
            return None
        db.execute(
            "UPDATE activations SET mail_presented_sequence=? WHERE activation_id=?",
            (arrivals[-1]["sequence"], activation["activation_id"]),
        )
        manager_id = self.store.role(db, employee_id)["manager_id"]
        senders: dict[str, dict] = {}
        for row in arrivals:
            sender = senders.setdefault(
                row["author_id"],
                {
                    "sender": {
                        "employee_id": row["author_id"],
                        "address": row["author_address"],
                        "identity": row["author_identity"],
                    },
                    "count": 0,
                    "oldest": row["sequence"],
                },
            )
            sender["count"] += 1
        def rank(author_id: str) -> int:
            if author_id == OWNER:
                return 0
            if author_id == OPERATIONS:
                return 1
            return 2 if author_id == manager_id else 3

        ordered = sorted(senders.items(), key=lambda item: (rank(item[0]), item[1]["oldest"]))
        # Order carries the priority: owner, Operations, manager, then oldest arrival.
        # The sequence range says which mail this notice covered, so a later read of it is
        # measurable as a reaction to the notice rather than to the arrival.
        analysis_history.record(
            db,
            self.store.clock(),
            "mail.presented",
            employee_id,
            activation["activation_id"],
            previous=seen,
            value=arrivals[-1]["sequence"],
            messages=len(arrivals),
            senders=len(senders),
        )
        return {"senders": [[item["sender"], item["count"]] for _, item in ordered]}

    def present_controls(
        self, activation_id: str, result: dict, *, observed_inbox: bool = False
    ) -> dict:
        """Attach only controls targeting this call's activation; presentation isn't reading."""
        with self.store.transaction() as db:
            activation = self.activation(db, activation_id)
            presented = dict(result)
            if activation["state"] not in ACTIVE:
                # The work period ended while the operation ran; it has no controls left.
                return presented
            observed_sequence = result.get("observed_sequence") if observed_inbox else None
            mail = self._mail_waiting(db, activation, observed_sequence=observed_sequence)
            if mail is not None:
                presented["mail_waiting"] = mail
            pressure = self.context.guidance(db, activation)
            if pressure is not None:
                presented["context_pressure"] = pressure
            drain = activation["drain_requested_at"] is not None
            saved = activation["next_intent"] is not None
            if drain:
                db.execute(
                    "UPDATE activations SET drain_presented_at=COALESCE(drain_presented_at,?) "
                    "WHERE activation_id=?",
                    (self.store.clock(), activation_id),
                )
                presented["operations_control"] = {
                    "kind": "drain",
                    "activation_id": activation_id,
                    "requested_at": activation["drain_requested_at"],
                    "instruction": render("controls", "saved" if saved else "drain"),
                }
            required = pressure is not None and pressure["level"] == "handoff_required"
            if (required or drain) and not saved:
                # One presentation per work period and observed memory compaction.
                # This is best-effort presentation history, independent of read gating.
                session = db.execute(
                    "SELECT native_compactions FROM context_sessions WHERE session_id=?",
                    (activation["session_id"],),
                ).fetchone()
                compactions = (session["native_compactions"] if session else None) or 0
                if activation["handoff_presented_compactions"] != compactions:
                    control = pressure if required else presented["operations_control"]
                    control["handoff_checklist"] = handoff_checklist()
                    db.execute(
                        "UPDATE activations SET handoff_presented_compactions=? "
                        "WHERE activation_id=?",
                        (compactions, activation_id),
                    )
            return presented

    def admission_candidates(self, db, *, now=None, idle=False):
        """Runnable employees in admission order."""
        if now is None:
            now = self.store.clock()
        wait_guidance = (self.store.config(db).get("staffing") is not False
                         and self.levels.can_select())
        source = (
            IDLE_REVIEW_SOURCE
            if idle else "SELECT employee_id,priority,ready_at FROM scheduling_opportunities "
            "WHERE ready_at<=?"
        )
        parameters = (now, now, now, wait_guidance) if idle else (now, now, wait_guidance)
        return db.execute(
            "WITH source AS (" + source + "), due AS (SELECT *,MAX(priority) "
            "OVER (PARTITION BY employee_id) "
            "AS top_priority FROM source) "
            "SELECT r.employee_id,w.priority,MIN(w.ready_at) AS oldest "
            "FROM roles r JOIN due w USING(employee_id) "
            "WHERE r.employment='active' AND r.hold_reason IS NULL "
            "AND (r.retry_at IS NULL OR r.retry_at<=?) AND w.priority=w.top_priority "
            "AND NOT EXISTS(SELECT 1 FROM hire_levels h WHERE h.employee_id=r.employee_id "
            "AND h.state='pending') "
            "AND NOT (? AND r.birth_delivered=0 AND EXISTS("
            "SELECT 1 FROM role_guidance g WHERE g.employee_id=r.employee_id "
            "AND g.state='pending')) "
            "AND NOT EXISTS(SELECT 1 FROM activations a WHERE a.employee_id=r.employee_id "
            "AND a.state IN ('admitted','running')) GROUP BY r.employee_id "
            "ORDER BY priority DESC,oldest,r.employee_id",
            parameters,
        ).fetchall()

    def admit(self) -> Invocation | None:
        """Reserve a slot atomically; only a dispatcher owning execution may call this."""
        with self.store.transaction() as db:
            firm = self.store.firm(db)
            if firm["state"] != "running":
                return None
            self.reminders.release_due(db)
            active = db.execute(
                "SELECT COUNT(*) FROM activations WHERE state IN ('admitted','running')"
            ).fetchone()[0]
            if active >= self.store.config(db)["max_active"]:
                return None
            now = self.store.clock()
            self.llm_service.sweep_expired(db, now)
            managed = self.accounts.enabled(db)
            role, selected, idle_review = self._select_role(db, now, active, managed)
            if role is None:
                return None
            reasons = ([{"reason": "idle_inbox_review"}] if idle_review else [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM scheduling_opportunities WHERE employee_id=? AND ready_at<=? "
                    "ORDER BY ready_at,created_at,reason,source_id,execution_request_id",
                    (role["employee_id"], now),
                )
            ])
            context, fresh = self._wake_context(db, role, reasons, idle_review)
            session_id = role["session_id"] or str(uuid4())
            if managed:
                self.accounts.bind(db, role, session_id, selected)
            self.context.ensure_session(db, role, session_id)
            activation_id, token = str(uuid4()), secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO activations(activation_id,employee_id,session_id,state,token_hash,"
                "wake_snapshot,context_json,created_at,fresh_session,inbox_frontier_before) "
                "VALUES(?,?,?,'admitted',?,?,?,?,?,?)",
                (
                    activation_id,
                    role["employee_id"],
                    session_id,
                    self._hash(token),
                    encoded(reasons),
                    encoded(context),
                    now,
                    int(fresh),
                    role["last_offered_message_sequence"],
                ),
            )
            db.execute(
                "UPDATE roles SET session_id=?,retry_at=NULL WHERE employee_id=?",
                (session_id, role["employee_id"]),
            )
            acknowledge_opportunities(db, role["employee_id"], now)
            if idle_review:
                context["inbox"] = self.messaging.idle_snapshot(db, role["employee_id"], now)
                frontier = self.messaging.advance_offered(
                    db, role["employee_id"], self.messaging.offered_ids(
                        db, role["employee_id"], context["inbox"],
                    )
                )
                assert frontier > context["inbox_frontier_before"]
            else:
                context["inbox"] = self.messaging.peek(
                    role["employee_id"], activation_id=activation_id, allow_admitted=True
                )
            inbox_observation = db.execute(
                "SELECT COALESCE(MAX(sequence),0) FROM message_sequence"
            ).fetchone()[0]
            db.execute(
                "UPDATE activations SET context_json=?,mail_presented_sequence=? "
                "WHERE activation_id=?",
                (encoded(context), inbox_observation, activation_id),
            )
            return Invocation(activation_id, role["employee_id"], token, session_id, context)

    def _select_role(self, db, now, active, managed):
        """Choose the next role and its account: normal work first, else an idle review.

        Returns ``(role, account, idle_review)``, with ``role`` None when nothing is runnable.
        """
        def select(candidates):
            for candidate in candidates:
                if not self.appointments.eligible(db, candidate["employee_id"]):
                    continue
                candidate_role = self.store.role(db, candidate["employee_id"])
                account = self.accounts.select(db, candidate_role) if managed else None
                if not managed or account is not None:
                    return candidate_role, account
            return None, None

        attempted_normal = set()

        def select_normal():
            # A blocked account may notify its manager, whose own failed selection
            # may notify another manager. Refresh until every newly runnable role
            # has been considered, attempting each identity only once.
            while True:
                candidate = next((candidate for candidate in
                                  self.admission_candidates(db, now=now)
                                  if candidate["employee_id"] not in attempted_normal), None)
                if candidate is None:
                    return None, None
                attempted_normal.add(candidate["employee_id"])
                chosen, account = select([candidate])
                if chosen is not None:
                    return chosen, account

        role, selected = select_normal()
        idle_review = False
        if role is None and active == 0:
            role, selected = select(self.admission_candidates(db, now=now, idle=True))
            idle_review = role is not None
            # Even failed account selection can create actionable Operations mail.
            normal_role, normal_account = select_normal()
            if normal_role is not None:
                role, selected, idle_review = normal_role, normal_account, False
        return role, selected, idle_review

    def _wake_context(self, db, role, reasons, idle_review):
        """Build the admitted role's launch context, before its inbox is attached.

        Returns ``(context, fresh)``, where ``fresh`` means the role has no retained session.
        """
        public = self.lifecycle.get_role(role["employee_id"], role["employee_id"])
        author = self.store.resolve(db, public["mandate"]["author_id"])
        if author:
            public["mandate"]["author_address"] = author["address"]
        fresh = role["session_id"] is None
        manager = self.store.resolve(db, role["manager_id"])
        selection = guidance.encoded(
            guidance.effective(db, role, self.store.config(db))
        )
        context = {
            "guidance": selection,
            "guidance_changed": not fresh and guidance.encoded(
                json.loads(role["session_guidance"]) if role["session_guidance"] else None
            ) != selection,
            "employee_id": role["employee_id"],
            "address": role["address"],
            "identity": identity(role),
            "manager_id": role["manager_id"],
            "manager_address": manager["address"] if manager else role["manager_id"],
            "mandate_revision": public["mandate"]["revision"],
            "mandate": public["mandate"],
            "mandate_changed": not fresh
            and role["session_mandate_revision"] != public["mandate"]["revision"],
            "birth": not bool(role["birth_delivered"]),
            "fresh_session": fresh,
            "wake_reason": " ".join(
                dict.fromkeys(
                    render("wake", item["reason"])
                    for item in reasons
                    if item["reason"] in WAKE_REASONS
                )
            )
            or render("wake", "default"),
        }
        context["inbox_frontier_before"] = role["last_offered_message_sequence"]
        if idle_review:
            context["idle_inbox_review"] = True
        terms = self.appointments.terms(db, role["employee_id"])
        if terms["kind"] == "temporary":
            context["temporary_appointment"] = terms
        if fresh and role["handoff_notes"] is not None:
            context["handoff_notes"] = role["handoff_notes"]
        if role["recovery_json"] is not None:
            context["recovery"] = json.loads(role["recovery_json"])
        orientation = orientation_for_admission(
            self.store,
            db,
            role["employee_id"],
            birth=context["birth"],
            fresh_session=fresh,
        )
        if orientation is not None:
            context["orientation"] = orientation
        return context, fresh

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def _authenticate(self, db, token: str) -> dict:
        if not isinstance(token, str) or not token:
            raise AuthError("invalid activation token")
        row = db.execute(
            "SELECT a.* FROM activations a JOIN roles r USING(employee_id) "
            "WHERE a.token_hash=? AND a.state='running' AND r.employment='active'",
            (self._hash(token),),
        ).fetchone()
        if row is None or self.store.firm(db)["state"] == "stopping":
            raise AuthError("invalid or expired activation token")
        return dict(row)

    def authenticate(self, token: str) -> dict:
        with self.store.read() as db:
            return self._authenticate(db, token)

    def require_live_activation(self, db, activation_id: str, employee_id: str) -> dict:
        """Re-check, in the caller's transaction, a running activation authorized earlier.

        A tool that leaves ``authorized()`` for slow work (GitHub, the owner, a summary)
        calls this before acting outside the firm and again where it commits, so a
        stopped firm, a retired or paused role or an ended work period acts no further.
        """
        return self.store.live_activation(db, activation_id, employee_id)

    def record_mcp_catalog(self, token: str) -> None:
        """A successful authenticated tools/list belongs to this activation only."""
        with self.authorized(token) as activation:
            with self.store.transaction() as db:
                db.execute(
                    "UPDATE activations SET mcp_catalog_listed_at=COALESCE("
                    "mcp_catalog_listed_at,?) WHERE activation_id=?",
                    (self.store.clock(), activation["activation_id"]),
                )

    def begin_execution(self, token: str) -> dict:
        """Guest launcher handshake: gate-checked release of one admitted activation."""
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT * FROM activations WHERE token_hash=?", (self._hash(token),)
            ).fetchone()
            if row is None or row["state"] not in ACTIVE:
                raise AuthError("invalid or expired activation token")
            if row["state"] == "admitted":
                if row["launch_attempted_at"] is None:
                    raise AuthError("execution launch was not authorized")
                self.mark_started(row["activation_id"])
            else:
                self._authenticate(db, token)
            record_activity(self.store, row["activation_id"])
            return {
                "status": "ready",
                "activation_id": row["activation_id"],
                "employee_id": row["employee_id"],
            }

    @contextmanager
    def authorized(self, token: str):
        # Authorization and every nested domain mutation share a single write transaction.
        with self.store.transaction() as db:
            actor = self._authenticate(db, token)
            record_activity(self.store, actor["activation_id"])
            yield actor

    def mark_launch_attempted(self, activation_id: str) -> None:
        """Count actual launch attempts, never mere capacity reservations."""
        with self.store.transaction() as db:
            row = self.activation(db, activation_id)
            if row["state"] != "admitted":
                raise FirmError("activation is not awaiting launch")
            if self.store.firm(db)["state"] != "running":
                raise FirmError("firm admission is closed")
            if self.store.role(db, row["employee_id"])["employment"] != "active":
                raise FirmError("employee is no longer active")
            if row["launch_attempted_at"] is None:
                db.execute(
                    "UPDATE activations SET launch_attempted_at=? WHERE activation_id=?",
                    (self.store.clock(), activation_id),
                )
                db.execute(
                    "UPDATE roles SET attempt_count=attempt_count+1 WHERE employee_id=?",
                    (row["employee_id"],),
                )

    def mark_started(self, activation_id: str) -> None:
        with self.store.transaction() as db:
            self.mark_launch_attempted(activation_id)
            row = self.activation(db, activation_id)
            context = json.loads(row["context_json"])
            if row["started_at"] is None:
                self.appointments.consume(db, row["employee_id"])
            db.execute(
                "UPDATE activations SET state='running',started_at=? WHERE activation_id=?",
                (self.store.clock(), activation_id),
            )
            db.execute(
                "UPDATE roles SET birth_delivered=1,handoff_notes=NULL,recovery_json=NULL,"
                "session_mandate_revision=?,session_guidance=? WHERE employee_id=?",
                (context["mandate_revision"], context["guidance"], row["employee_id"]),
            )

    def activation(self, db, activation_id: str) -> dict:
        row = db.execute("SELECT * FROM activations WHERE activation_id=?", (activation_id,))
        result = row.fetchone()
        if result is None:
            raise FirmError("unknown activation")
        return dict(result)

    def handoff(
        self, token: str, notes: str, next: str, request_id: str, clean_up: bool = False
    ) -> dict:
        if type(clean_up) is not bool:
            raise FirmError("clean_up must be a boolean")
        if next not in {"continue", "wait"}:
            raise FirmError("next must be continue or wait")
        if not isinstance(notes, str) or len(notes.encode()) > 128 * 1024:
            raise FirmError("handoff notes must fit in 128 KiB")
        with self.authorized(token) as activation:
            with self.store.transaction() as db:

                def action():
                    if activation["next_intent"] is not None:
                        raise FirmError("this activation already has a handoff")
                    db.execute(
                        "UPDATE activations SET handoff_notes=?,next_intent=?,clean_up=? "
                        "WHERE activation_id=?",
                        (notes, next, int(clean_up), activation["activation_id"]),
                    )
                    analysis_history.record(
                        db,
                        self.store.clock(),
                        "activation.handoff_saved",
                        activation["employee_id"],
                        activation["activation_id"],
                        next=next,
                    )
                    return {"status": "saved", "next": next, "execution_still_active": True}

                return self.store.request(
                    db,
                    # A handoff saves this work period, unlike durable employee operations.
                    # A retry after recovery must not reuse another period's saved result.
                    f"activation:{activation['activation_id']}",
                    request_id,
                    "handoff",
                    {"notes": notes, "next": next, "clean_up": clean_up},
                    action,
                    activation_id=activation["activation_id"],
                )

    def finish(
        self,
        activation_id: str,
        outcome: str = "completed",
        *,
        failure: str | None = None,
        failure_code: str | None = None,
        category: str = "unknown",
        retry_after: float | None = None,
        require_mcp_catalog: bool = False,
        check_provider_session: bool = False,
        discard_session: bool = False,
    ) -> None:
        """Called only after the executor confirms exit (or launch never occurred)."""
        if outcome not in {"completed", "failed", "interrupted"}:
            raise FirmError("invalid execution outcome")
        if category not in {
            "unknown",
            "transient",
            "refusal",
            "owner_stop",
            "host_restart",
            "auth",
            "config",
            "quota",
        }:
            raise FirmError("failure category requires a provider/account adapter")
        with self.store.transaction() as db:
            activation = self.activation(db, activation_id)
            if activation["state"] not in ACTIVE:
                return
            if outcome == "completed" and category != "unknown":
                raise FirmError("completed execution cannot have a failure category")
            if (outcome == "completed" and require_mcp_catalog
                    and activation["mcp_catalog_listed_at"] is None):
                # Receipt recording and completion share the transaction boundary:
                # a stale bearer cannot satisfy this or another activation later.
                outcome, category = "failed", "transient"
                failure_code = "mcp_connection_unavailable"
                failure = "provider: mcp_connection_unavailable"
            if outcome == "failed" and activation["launch_attempted_at"] is None:
                raise FirmError("a failed launch must have a recorded attempt")
            # After the catalog downgrade, which turns an unstarted completion into a failure.
            if outcome == "completed" and activation["state"] != "running":
                raise FirmError("unstarted execution cannot complete")
            role = self.store.role(db, activation["employee_id"])
            now = self.store.clock()
            session_resumable = not discard_session and (
                not check_provider_session
                or (
                    db.execute(
                        "SELECT 1 FROM provider_sessions WHERE session_id=?",
                        (activation["session_id"],),
                    ).fetchone()
                    is not None
                )
            )
            # Only admit writes the snapshot. Its idle_inbox_review item has no priority.
            snapshot_items = json.loads(activation["wake_snapshot"])
            wake_priority = max(
                (
                    item.get("priority", ORDINARY_PRIORITY)
                    for item in snapshot_items
                    if type(item.get("priority")) is int
                ),
                default=ORDINARY_PRIORITY,
            )
            category, retry_after = self._record_account_failure(
                db, activation, category, retry_after, failure_code
            )
            db.execute(
                "UPDATE activations SET state=?,token_hash=NULL,finished_at=?,failure_category=?,"
                "failure=? WHERE activation_id=?",
                (outcome, now, category, failure, activation_id),
            )
            self.llm_service.settle_activation(db, activation_id, reason="cancelled")
            db.execute(
                "DELETE FROM discovery_continuations WHERE activation_id=?", (activation_id,)
            )
            if outcome == "completed":
                self._settle_completed(db, activation, role, session_resumable)
            else:
                self._record_interruption(db, activation, role, now, category, session_resumable)
                self._schedule_followup(
                    db,
                    activation,
                    role,
                    now,
                    outcome=outcome,
                    category=category,
                    failure_code=failure_code,
                    retry_after=retry_after,
                    snapshot_items=snapshot_items,
                    wake_priority=wake_priority,
                )
            analysis_history.role_changed(
                db,
                now,
                role,
                role["employee_id"],
                activation_id=activation_id,
                category=category,
            )
            self.settle_stop(db)

    def _record_account_failure(self, db, activation, category, retry_after, failure_code):
        """Hold the bound account for an account failure; return the category and retry time.

        A model quota with no bound account becomes the role's own failure.
        """
        if category in {"auth", "config", "quota"}:
            if (
                self.accounts.record_failure(
                    db, activation["session_id"], category, retry_after, code=failure_code
                )
                is None
            ):
                if failure_code != "model_quota_reached":
                    raise FirmError(
                        "an account failure with no bound account requires a "
                        "provider/account adapter"
                    )
                # Nothing shared stands for this session's model, so it is this role's
                # own failure: the ordinary bounded retries and, if they run out, a
                # role hold its manager is told about.
                category, retry_after = "unknown", None
        return category, retry_after

    def _settle_completed(self, db, activation, role, session_resumable):
        """Start a new recovery episode and apply any handoff the completed period made."""
        db.execute(
            "UPDATE roles SET attempt_count=0,recovery_episode=?,retry_at=NULL "
            "WHERE employee_id=?",
            (_next_recovery(role), role["employee_id"]),
        )
        if activation["next_intent"] is not None:
            db.execute(
                "UPDATE roles SET session_id=NULL,handoff_notes=? WHERE employee_id=?",
                (activation["handoff_notes"], role["employee_id"]),
            )
            if activation["next_intent"] == "continue" and role["employment"] != "retired":
                self.store.request_execution(db, role["employee_id"], "handoff")
        elif not session_resumable:
            db.execute(
                "UPDATE roles SET session_id=NULL WHERE employee_id=?",
                (role["employee_id"],),
            )

    def _record_interruption(self, db, activation, role, now, category, session_resumable):
        """Roll back an unstarted period's inbox frontier, or save a started one's recovery."""
        if activation["started_at"] is None:
            db.execute(
                "UPDATE roles SET last_offered_message_sequence=? WHERE employee_id=?",
                (activation["inbox_frontier_before"], role["employee_id"]),
            )
            if not session_resumable and role["recovery_json"]:
                recovery = json.loads(role["recovery_json"])
                recovery["context_retained"] = False
                db.execute(
                    "UPDATE roles SET session_id=NULL,recovery_json=? WHERE employee_id=?",
                    (encoded(recovery), role["employee_id"]),
                )
            elif activation["fresh_session"] or not session_resumable:
                db.execute(
                    "UPDATE roles SET session_id=NULL WHERE employee_id=?",
                    (role["employee_id"],),
                )
        if activation["started_at"] is not None:
            recovery = {
                "cause": category,
                "time_utc": datetime.fromtimestamp(now, UTC).isoformat(),
                "time_is_detection": True,
                "context_retained": session_resumable,
                "recent_reads": self.messaging.recent_reads(
                    db, role["employee_id"], activation["session_id"]
                ),
            }
            if session_resumable:
                db.execute(
                    "UPDATE roles SET recovery_json=?,handoff_notes=NULL "
                    "WHERE employee_id=?",
                    (encoded(recovery), role["employee_id"]),
                )
            else:
                db.execute(
                    "UPDATE roles SET session_id=NULL,recovery_json=?,handoff_notes=NULL "
                    "WHERE employee_id=?",
                    (encoded(recovery), role["employee_id"]),
                )

    def _schedule_followup(
        self,
        db,
        activation,
        role,
        now,
        *,
        outcome,
        category,
        failure_code,
        retry_after,
        snapshot_items,
        wake_priority,
    ):
        """After an unfinished period: re-request the work, wait on a dependency, back off
        and retry, or hold the role and tell its manager. ``role`` is the pre-update row."""
        setup_retry = category == "transient" and activation["launch_attempted_at"] is None
        attempts = role["attempt_count"] + int(setup_retry)
        if setup_retry:
            db.execute(
                "UPDATE roles SET attempt_count=? WHERE employee_id=?",
                (attempts, role["employee_id"]),
            )
        unstarted_idle_review = (
            activation["started_at"] is None
            and bool(snapshot_items)
            and all(item["reason"] == "idle_inbox_review" for item in snapshot_items)
        )

        def restore_unstarted_reasons(ready_at: float | None = None) -> None:
            if activation["started_at"] is not None:
                return
            for item in snapshot_items:
                # These came from execution_requests, so priority and source are set.
                if item["reason"] in WAKE_REASONS - {"message", "idle_inbox_review"}:
                    self.store.request_execution(
                        db,
                        role["employee_id"],
                        item["reason"],
                        item["priority"],
                        ready_at=ready_at,
                        source_id=item["source_id"],
                    )

        if (category == "owner_stop"
                or (activation["launch_attempted_at"] is None and not setup_retry)
                or (outcome == "interrupted"
                    and category == "transient" and not setup_retry)):
            if activation["launch_attempted_at"] is not None:
                db.execute(
                    "UPDATE roles SET attempt_count=MAX(0,attempt_count-1) "
                    "WHERE employee_id=?",
                    (role["employee_id"],),
                )
            if role["employment"] != "retired" and not unstarted_idle_review:
                self.store.request_execution(
                    db, role["employee_id"], "interrupted_work", wake_priority
                )
                restore_unstarted_reasons()
        elif category in {"auth", "config", "quota"}:
            db.execute(
                "UPDATE roles SET attempt_count=MAX(0,attempt_count-1) WHERE employee_id=?",
                (role["employee_id"],),
            )
            if role["employment"] != "retired" and not unstarted_idle_review:
                self.store.request_execution(
                    db, role["employee_id"], "dependency_recovery", wake_priority
                )
                restore_unstarted_reasons()
        elif role["employment"] != "retired":
            if category == "refusal" or attempts >= 4:
                reason = "refusal" if category == "refusal" else "attempts_exhausted"
                db.execute(
                    "UPDATE roles SET hold_reason=?,retry_at=NULL WHERE employee_id=?",
                    (reason, role["employee_id"]),
                )
                if role["manager_id"] == OWNER:
                    notice = render(
                        "notices",
                        "held_owner",
                        address=role["address"],
                        reason=reason,
                        episode=role["recovery_episode"],
                        detail=(
                            render("notices", "held_mcp_connection")
                            if failure_code == "mcp_connection_unavailable"
                            else ""
                        ),
                    )
                else:
                    notice = render(
                        "notices",
                        "held",
                        address=role["address"],
                        reason=reason,
                        episode=role["recovery_episode"],
                    )
                self.messaging.notice(
                    db,
                    [role["manager_id"]],
                    notice,
                    subject=render("notices", "held_subject"),
                    priority=CONTROL_PRIORITY,
                )
            else:
                config = self.store.config(db)
                delays = config.get("retry_delays", RETRY_DELAYS)
                ready = max(now + delays[attempts - 1], retry_after or 0)
                db.execute(
                    "UPDATE roles SET retry_at=? WHERE employee_id=?",
                    (ready, role["employee_id"]),
                )
                if not unstarted_idle_review:
                    self.store.request_execution(
                        db, role["employee_id"], "recovery", wake_priority, ready_at=ready
                    )
                    restore_unstarted_reasons(ready_at=ready)

    def settle_stop(self, db):
        if not db.execute(
            "SELECT 1 FROM activations WHERE state IN ('admitted','running')"
        ).fetchone():
            live_host = db.execute(
                "SELECT infrastructure_state FROM execution_host WHERE singleton=1"
            ).fetchone()
            if live_host is None or live_host["infrastructure_state"] == "stopped":
                changed = db.execute(
                    "UPDATE firm SET state='stopped' WHERE state IN ('draining','stopping')"
                )
                self.llm_service.settle_all(db, reason="cancelled")
                if changed.rowcount:
                    analysis_history.record(
                        db,
                        self.store.clock(),
                        "firm.state_changed",
                        after="stopped",
                    )

    def retry(
        self, actor_id: str, employee_id: str | None, episode: str, request_id: str,
        *, address: str | None = None, immediate: bool = False,
    ) -> dict:
        if (address is None) == (employee_id is None):
            raise FirmError("supply exactly one of address or employee_id")
        if type(immediate) is not bool:
            raise FirmError("immediate must be a boolean")
        if immediate and actor_id != OWNER:
            raise FirmError("only the owner may retry during timed backoff")
        payload = {
            **({"role": address} if address is not None else {"employee_id": employee_id}),
            "episode": episode,
            **({"immediate": True} if immediate else {}),
        }
        with self.store.transaction() as db:
            self.store.require_actor(db, actor_id)

            def action():
                role = (
                    self.store.current_role(db, address)
                    if address is not None
                    else self.store.role(db, employee_id)
                )
                target_id = role["employee_id"]
                if actor_id != OWNER and role["manager_id"] != actor_id:
                    raise FirmError("only the current direct manager or owner can retry this role")
                if role["employment"] == "retired":
                    raise FirmError("retired employees cannot be retried")
                if role["recovery_episode"] != episode:
                    raise FirmError("stale recovery episode")
                if immediate:
                    if role["hold_reason"] is not None or role["retry_at"] is None:
                        raise FirmError("role is not waiting for a timed retry")
                    if db.execute(
                        "SELECT 1 FROM activations WHERE employee_id=? "
                        "AND state IN ('admitted','running')", (target_id,),
                    ).fetchone():
                        raise FirmError("role already has an active execution")
                elif role["hold_reason"] not in {"attempts_exhausted", "refusal"}:
                    raise FirmError("role is not held for an isolated execution failure")
                new_episode = _next_recovery(role)
                db.execute(
                    "UPDATE roles SET hold_reason=NULL,retry_at=NULL,attempt_count=?,"
                    "recovery_episode=? WHERE employee_id=?",
                    (role["attempt_count"] if immediate else 0, new_episode, target_id),
                )
                db.execute(
                    "DELETE FROM execution_requests WHERE employee_id=? AND reason='recovery'",
                    (target_id,),
                )
                self.store.request_execution(db, target_id, "authorized_retry")
                analysis_history.record(
                    db,
                    self.store.clock(),
                    "role.retry_authorized",
                    target_id,
                    previous_episode=episode,
                    recovery_episode=new_episode,
                    immediate=immediate,
                )
                return {
                    "status": "queued",
                    "employee_id": target_id,
                    "address": role["address"],
                    "recovery_episode": new_episode,
                    # Read-only: answering a retry must not change account routing.
                    "execution_dependency_blocked": self.accounts.enabled(db)
                    and self.accounts.is_role_blocked(db, self.store.role(db, target_id)),
                }

            return self.store.request(db, actor_id, request_id, "retry", payload, action)

    def tools(self, token: str):
        return RoleTools(self, token)

    def record_usage(self, activation_id: str, usage, *, historical: bool = False) -> bool:
        """Historical usage updates the activation without refreshing live session telemetry."""
        return self.context.record(activation_id, usage, historical=historical)

    def record_tool_calls(self, activation_id: str, tally: dict) -> None:
        self.context.record_tool_calls(activation_id, tally)

    def usage_diagnostics(
        self,
        actor_id: str = OWNER,
        *,
        employee_id: str | None = None,
        limit: int = 100,
    ) -> dict:
        return self.context.diagnostics(actor_id, employee_id=employee_id, limit=limit)
