"""One SQLite database per firm, with short transactions for state transitions."""

import json
import logging
import os
import secrets
import sqlite3
import stat
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import AuthError, FirmError

LOGGER = logging.getLogger(__name__)

OWNER = "owner"
OPERATIONS = "runtime"
ORDINARY_PRIORITY = 0
OWNER_PRIORITY = 1
CONTROL_PRIORITY = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS firm (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    firm_id TEXT NOT NULL UNIQUE,
    config_json TEXT NOT NULL,
    initial_mandate TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'stopped'
        CHECK(state IN ('stopped','running','draining','stopping')),
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS roles (
    employee_id TEXT PRIMARY KEY,
    address TEXT NOT NULL,
    manager_id TEXT NOT NULL,
    identity TEXT NOT NULL,
    public_profile TEXT NOT NULL DEFAULT '',
    public_profile_status TEXT NOT NULL DEFAULT 'missing',
    public_profile_digest TEXT,
    employment TEXT NOT NULL DEFAULT 'active'
        CHECK(employment IN ('active','paused','retired')),
    execution_profile TEXT NOT NULL,
    effort TEXT,
    session_id TEXT,
    session_mandate_revision INTEGER NOT NULL DEFAULT 0 CHECK(session_mandate_revision >= 0),
    scope_guidance TEXT,
    functional_guidance TEXT NOT NULL DEFAULT '[]',
    session_guidance TEXT,
    birth_delivered INTEGER NOT NULL DEFAULT 0 CHECK(birth_delivered IN (0, 1)),
    last_offered_message_sequence INTEGER NOT NULL DEFAULT 0
        CHECK(last_offered_message_sequence >= 0),
    handoff_notes TEXT,
    recovery_json TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
    recovery_episode TEXT NOT NULL,
    hold_reason TEXT,
    retry_at REAL,
    created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS current_address ON roles(address)
    WHERE employment != 'retired';
CREATE TABLE IF NOT EXISTS mandates (
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    revision INTEGER NOT NULL,
    author_id TEXT NOT NULL,
    body TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY(employee_id, revision)
);
CREATE TABLE IF NOT EXISTS activations (
    activation_id TEXT PRIMARY KEY,
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    session_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('admitted','running','completed','failed','interrupted')),
    token_hash TEXT UNIQUE,
    wake_snapshot TEXT NOT NULL,
    context_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    launch_attempted_at REAL,
    started_at REAL,
    mcp_catalog_listed_at REAL,
    finished_at REAL,
    handoff_notes TEXT,
    next_intent TEXT CHECK(next_intent IN ('continue','wait')),
    drain_requested_at REAL,
    drain_presented_at REAL,
    handoff_presented_compactions INTEGER,
    mail_presented_sequence INTEGER,
    clean_up INTEGER NOT NULL DEFAULT 0 CHECK(clean_up IN (0, 1)),
    cleaned_up_at REAL,
    fresh_session INTEGER NOT NULL DEFAULT 0 CHECK(fresh_session IN (0, 1)),
    inbox_frontier_before INTEGER NOT NULL DEFAULT 0,
    failure_category TEXT,
    failure TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_execution ON activations(employee_id)
    WHERE state IN ('admitted','running');
CREATE INDEX IF NOT EXISTS activations_by_role_start ON activations(employee_id, started_at);
CREATE TABLE IF NOT EXISTS discovery_continuations (
    number INTEGER PRIMARY KEY AUTOINCREMENT,
    activation_id TEXT NOT NULL REFERENCES activations(activation_id),
    cursor TEXT NOT NULL,
    UNIQUE(activation_id,cursor)
);
CREATE TABLE IF NOT EXISTS execution_requests (
    request_id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    reason TEXT NOT NULL CHECK(reason != 'message'),
    priority INTEGER NOT NULL,
    ready_at REAL NOT NULL,
    created_at REAL NOT NULL,
    source_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS execution_request_by_employee
    ON execution_requests(employee_id, ready_at);
CREATE TABLE IF NOT EXISTS requests (
    actor_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    activation_id TEXT REFERENCES activations(activation_id),
    created_at REAL NOT NULL,
    PRIMARY KEY(actor_id, request_id)
);
CREATE INDEX IF NOT EXISTS requests_by_activation ON requests(activation_id);
CREATE TABLE IF NOT EXISTS sandbox_runs (
    activation_id TEXT PRIMARY KEY REFERENCES activations(activation_id),
    role_id TEXT NOT NULL,
    run_id TEXT NOT NULL UNIQUE,
    vm_generation TEXT,
    execution_profile TEXT NOT NULL,
    deadline REAL NOT NULL,
    idle_timeout REAL NOT NULL CHECK(idle_timeout > 0),
    output_digest TEXT,
    stop_cause TEXT,
    memory_peak_bytes INTEGER,
    cpu_usec INTEGER,
    oom_kills INTEGER
);
CREATE TABLE IF NOT EXISTS sandbox_run_settlements (
    run_id TEXT PRIMARY KEY,
    role_id TEXT NOT NULL,
    vm_generation TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    usage_json TEXT
);
CREATE TABLE IF NOT EXISTS provider_sessions (
    session_id TEXT PRIMARY KEY,
    execution_profile TEXT NOT NULL,
    native_session_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS execution_host (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    sandbox_root TEXT NOT NULL,
    sandbox_firm_id TEXT NOT NULL,
    sandbox_identity TEXT NOT NULL,
    infrastructure_state TEXT NOT NULL DEFAULT 'unknown'
);
CREATE TABLE IF NOT EXISTS runtime_secrets (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS employee_sequence (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    next_number INTEGER NOT NULL CHECK(next_number>0)
);
INSERT OR IGNORE INTO employee_sequence VALUES(1,1);
"""


def schema_modules():
    """Ordered runtime schema modules (core tables first, views after base tables)."""
    from . import (
        accounts,
        analysis_history,
        appointments,
        github,
        guidance,
        hosts,
        levels,
        mac_lease,
        messaging,
        reminders,
        requests,
        scheduling,
        summaries,
        telemetry,
    )

    return (
        sys.modules[__name__],
        messaging,
        scheduling,
        accounts,
        telemetry,
        reminders,
        appointments,
        analysis_history,
        summaries,
        levels,
        guidance,
        mac_lease,
        github,
        requests,
        hosts,
    )


def encoded(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def read_employee_sequence(path: Path) -> int | None:
    """Read and validate the high-water sequence sidecar without blocking on special files."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("invalid employee sequence")
        stream = os.fdopen(descriptor)
    except BaseException:
        os.close(descriptor)
        raise
    with stream:
        raw = stream.read(32)
    saved = raw.strip()
    if len(raw) == 32 or not saved.isascii() or not saved.isdecimal():
        raise ValueError("invalid employee sequence")
    value = int(saved)
    if value >= 2**63 - 1:
        raise ValueError("employee sequence is exhausted")
    return value


@dataclass(frozen=True)
class _TxState:
    """One scope frame; nested scopes push a new frame instead of mutating the caller's.

    Context copies (``asyncio.to_thread``, anyio workers) therefore never observe a
    depth or connection change made by another context. ``after_commit_hooks`` is
    the outermost write transaction's list, shared by every nested frame, and is
    ``None`` for read snapshots.
    """

    db: sqlite3.Connection
    writable: bool
    depth: int
    after_commit_hooks: list[Callable[[], None]] | None


class Store:
    def allocate_employee_id(self, db: sqlite3.Connection) -> str:
        """Reserve outside rollback; the caller's IMMEDIATE transaction serializes writers.

        Published filesystem ownership can outlive a failed hire transaction. Keep
        the high-water mark beside the database so that identity is never reused.
        Whole-firm backup/restore must include this file; failed hires may leave gaps.
        """
        active = self._connection.get()
        if active is None or active.db is not db or not active.writable or not db.in_transaction:
            raise RuntimeError("employee allocation requires the registration transaction")
        sequence = self.path.with_name(self.path.name + ".employee-sequence")
        temporary = sequence.with_name("." + sequence.name + "." + secrets.token_hex(8))
        try:
            saved = read_employee_sequence(sequence)
            high_water = 0 if saved is None else saved
            floor = db.execute(
                "SELECT next_number FROM employee_sequence WHERE singleton=1"
            ).fetchone()[0]
            number = max(floor, high_water + 1)
            if number >= 2**63 - 1:
                raise ValueError("employee sequence is exhausted")
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(f"{number}\n")
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(sequence)
            directory = os.open(sequence.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except (OSError, ValueError) as exc:
            raise FirmError("Operations could not reserve an employee identity") from exc
        finally:
            temporary.unlink(missing_ok=True)
        db.execute("UPDATE employee_sequence SET next_number=? WHERE singleton=1", (number + 1,))
        return f"e{number}"

    def __init__(
        self,
        path: str | Path,
        *,
        clock: Callable[[], float] = time.time,
    ):
        absolute = Path(path).expanduser().absolute()
        # Firm databases live in durable/. Standalone runtime stores use their
        # containing directory as the firm root. Ownership checks run
        # before mkdir, SQLite, WAL, schema, or secret writes below.
        firm_directory = (
            absolute.parent.parent if absolute.parent.name == "durable" else absolute.parent
        )
        from firm_sandbox.firm_paths import validate_firm_directories

        validate_firm_directories(firm_directory)
        self._require_regular_database_path(absolute)
        self._initialize(absolute, clock)

    @staticmethod
    def _require_regular_database_path(path: Path) -> None:
        try:
            details = path.lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise ValueError("Firm database path cannot be inspected safely") from exc
        if not stat.S_ISREG(details.st_mode):
            raise ValueError("Firm database path must be a regular file")

    def _initialize(self, absolute: Path, clock: Callable[[], float]) -> None:
        self.path = absolute.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._connection: ContextVar[_TxState | None] = ContextVar(
            f"firm_connection_{id(self)}", default=None
        )
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            for module in schema_modules():
                db.executescript(module.SCHEMA)
            # The file server binds its ledgers to this value; only a new database draws it.
            db.execute(
                "INSERT OR IGNORE INTO runtime_secrets VALUES('file_server_identity',?)",
                (secrets.token_hex(32),),
            )

    @classmethod
    def scratch(
        cls, path: str | Path, *, clock: Callable[[], float] = time.time
    ) -> "Store":
        """Open disposable standalone state for tests and developer examples."""
        absolute = Path(path).expanduser().absolute()
        cls._require_regular_database_path(absolute)
        store = cls.__new__(cls)
        store._initialize(absolute, clock)
        return store

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """Share one snapshot across nested observations; reuse an owned write if present."""
        current = self._connection.get()
        if current is not None:
            yield current.db
            return
        with self._connect() as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            token = self._connection.set(_TxState(db, False, 0, None))
            try:
                yield db
            finally:
                self._connection.reset(token)
                db.rollback()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """One IMMEDIATE write transaction; nested scopes are savepoints inside it.

        A nested scope shares the caller's connection, authorization, and final
        commit, but an exception leaving it undoes only that scope's writes (and the
        post-commit work it queued), so a caller that catches the error keeps a
        consistent transaction.
        """
        current = self._connection.get()
        if current is not None:
            if not current.writable:
                raise RuntimeError("cannot upgrade a read snapshot to a write transaction")
            with self._savepoint(current) as db:
                yield db
            return
        hooks: list[Callable[[], None]] = []
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            token = self._connection.set(_TxState(db, True, 0, hooks))
            try:
                yield db
            except BaseException:
                db.rollback()
                hooks.clear()
                raise
            else:
                db.commit()
            finally:
                self._connection.reset(token)
        # Committed, unbound from this context, and closed: hooks may open fresh scopes.
        self._run_after_commit(hooks)

    @contextmanager
    def _savepoint(self, current: _TxState) -> Iterator[sqlite3.Connection]:
        db, hooks = current.db, current.after_commit_hooks
        assert hooks is not None
        depth = current.depth + 1
        name = f"firm_tx_sp_{depth}"
        queued = len(hooks)
        db.execute(f"SAVEPOINT {name}")
        token = self._connection.set(_TxState(db, True, depth, hooks))
        try:
            yield db
        except BaseException:
            # SQLite may already have abandoned the whole transaction (for example
            # SQLITE_FULL); the outer scope then sees and reports that state itself.
            if db.in_transaction:
                db.execute(f"ROLLBACK TO {name}")
                db.execute(f"RELEASE {name}")
            del hooks[queued:]
            raise
        else:
            db.execute(f"RELEASE {name}")
        finally:
            self._connection.reset(token)

    def after_commit(self, hook: Callable[[], None]) -> None:
        """Run ``hook`` once the outermost write transaction commits; drop it on rollback.

        Hooks run in order after the connection is closed and unbound, so they may
        open their own transactions. Outside a write transaction it runs now.
        """
        current = self._connection.get()
        if current is None or current.after_commit_hooks is None:
            self._run_after_commit([hook])
            return
        current.after_commit_hooks.append(hook)

    @staticmethod
    def _run_after_commit(hooks: list[Callable[[], None]]) -> None:
        for hook in hooks:
            try:
                hook()
            except Exception:
                # The transaction is already durable; a failed side effect must not
                # report the committed operation as failed.
                LOGGER.exception("Post-commit work failed")

    def firm(self, db: sqlite3.Connection) -> dict:
        row = db.execute("SELECT * FROM firm WHERE singleton=1").fetchone()
        if row is None:
            raise FirmError("firm is not initialized")
        return dict(row)

    @staticmethod
    def config(db: sqlite3.Connection) -> dict:
        """The firm's decoded configuration; works on a live or a snapshot connection."""
        row = db.execute("SELECT config_json FROM firm WHERE singleton=1").fetchone()
        if row is None:
            raise FirmError("firm is not initialized")
        return json.loads(row[0])

    def role(self, db: sqlite3.Connection, employee_id: str) -> dict:
        row = db.execute("SELECT * FROM roles WHERE employee_id=?", (employee_id,)).fetchone()
        if row is None:
            raise FirmError("unknown employee identity")
        return dict(row)

    def resolve(self, db: sqlite3.Connection, reference: str) -> dict | None:
        if reference in {OWNER, OPERATIONS}:
            return {
                "employee_id": reference,
                "address": reference,
                "identity": "Owner" if reference == OWNER else "Operations",
                "employment": "active",
            }
        row = db.execute("SELECT * FROM roles WHERE employee_id=?", (reference,)).fetchone()
        if row is None:
            row = db.execute(
                "SELECT * FROM roles WHERE address=? AND employment!='retired'", (reference,)
            ).fetchone()
        return dict(row) if row is not None else None

    def require_actor(self, db: sqlite3.Connection, actor_id: str) -> dict:
        self.firm(db)
        role = self.resolve(db, actor_id)
        if role is None or role["employee_id"] != actor_id or role["employment"] != "active":
            raise FirmError("actor is not an active employee")
        return role

    def live_activation(
        self,
        db: sqlite3.Connection,
        activation_id: str,
        employee_id: str,
        *,
        allow_admitted: bool = False,
    ) -> dict:
        """The activation, if it still authorizes its active employee's operations.

        Tools that release their authorizing transaction before slow work call this
        again in each later transaction. ``allow_admitted`` serves admission's own
        first inbox read, before the work period starts.
        """
        row = db.execute(
            "SELECT a.* FROM activations a JOIN roles r USING(employee_id) "
            "WHERE a.activation_id=? AND a.employee_id=? AND r.employment='active'",
            (activation_id, employee_id),
        ).fetchone()
        states = {"admitted", "running"} if allow_admitted else {"running"}
        if row is None or row["state"] not in states or self.firm(db)["state"] == "stopping":
            raise AuthError("activation does not authorize this operation")
        return dict(row)

    def request_execution(
        self,
        db: sqlite3.Connection,
        employee_id: str,
        reason: str,
        priority: int = ORDINARY_PRIORITY,
        *,
        ready_at: float | None = None,
        source_id: str = "",
    ) -> None:
        if employee_id in {OWNER, OPERATIONS}:
            return
        now = self.clock()
        db.execute(
            "INSERT INTO execution_requests(employee_id,reason,priority,ready_at,created_at,"
            "source_id) VALUES(?,?,?,?,?,?)",
            (employee_id, reason, priority, now if ready_at is None else ready_at, now, source_id),
        )

    def replay(
        self,
        db: sqlite3.Connection,
        actor_id: str,
        request_id: str,
        operation: str,
        payload: Any,
    ) -> dict | None:
        """The stored result of an identical earlier request, or None for a new one."""
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
            raise FirmError("request_id must contain 1–200 characters")
        prior = db.execute(
            "SELECT * FROM requests WHERE actor_id=? AND request_id=?", (actor_id, request_id)
        ).fetchone()
        if not prior:
            return None
        if prior["operation"] != operation or prior["payload_json"] != encoded(payload):
            raise FirmError("request_id already used with a different operation or payload")
        return json.loads(prior["result_json"])

    def operation_result(
        self, db: sqlite3.Connection, actor_id: str, request_id: str
    ) -> dict | None:
        """Return a durable mutation receipt without replaying its side effect."""
        row = db.execute(
            "SELECT operation,result_json FROM requests WHERE actor_id=? AND request_id=?",
            (actor_id, request_id),
        ).fetchone()
        if row is None:
            return None
        return {"operation": row["operation"], "result": json.loads(row["result_json"])}

    def request(
        self,
        db: sqlite3.Connection,
        actor_id: str,
        request_id: str,
        operation: str,
        payload: Any,
        action: Callable[[], dict],
        *,
        activation_id: str | None = None,
        report_replay: bool = False,
    ) -> dict:
        """Run ``action`` once per request ID; ``report_replay`` marks a stored answer."""
        prior = self.replay(db, actor_id, request_id, operation, payload)
        if prior is not None:
            return {**prior, "replayed": True} if report_replay else prior
        body = encoded(payload)
        result = action()
        if activation_id is None:
            # The one_active_execution index allows an employee one open work period, so
            # its own mutating operations attribute to that period; the owner's and
            # operations' have none.
            row = db.execute(
                "SELECT activation_id FROM activations WHERE employee_id=? "
                "AND state IN ('admitted','running')",
                (actor_id,),
            ).fetchone()
            activation_id = row["activation_id"] if row else None
        db.execute(
            "INSERT INTO requests VALUES(?,?,?,?,?,?,?)",
            (actor_id, request_id, operation, body, encoded(result), activation_id, self.clock()),
        )
        return result
