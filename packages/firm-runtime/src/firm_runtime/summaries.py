"""Bounded, read-only correspondence summaries.

The context operation deliberately has two phases.  It takes an authorized
SQLite snapshot, releases the database, and only then calls a provider.  This
keeps a slow provider turn from blocking writers or making a stale activation
look live for the duration of the call.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import uuid4

from . import analysis_history
from .errors import AuthError
from .provider_contract import model_name
from .schema import MAX_SUMMARY_CONCURRENCY
from .summary_context import MAX_CONTEXT_BYTES, ContextSnapshot

SUMMARY_TIMEOUT_SECONDS = 30.0
MAX_SUMMARY_TEXT_BYTES = 16 * 1024
SUMMARY_TRUNCATION_MARKER = "[THIS SUMMARY WAS CUT OFF at 16 KiB; the rest was not delivered.]"
MAX_SUMMARY_PROMPT_BYTES = MAX_CONTEXT_BYTES + 4 * 1024
PROVIDER_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")


class SummaryInputTooLarge(ValueError):
    """Input validation failed before any provider launch was attempted."""


def summary_role_id(run_id: str, stateless_slot: int | None = None) -> str:
    """Stateless calls lease reusable accounts; stateful runs retain identities."""
    if stateless_slot is not None:
        if type(stateless_slot) is not int or not 0 <= stateless_slot < MAX_SUMMARY_CONCURRENCY:
            raise ValueError("invalid stateless slot")
        return f"s-slot-{stateless_slot}"
    return "s-" + run_id[-32:]


def check_prompt_size(prompt: str, max_input_bytes: int) -> int:
    size = len(prompt.encode("utf-8"))
    if size > max_input_bytes:
        raise SummaryInputTooLarge(
            f"prompt is {size} UTF-8 bytes; the input limit is {max_input_bytes} bytes"
        )
    return size


@dataclass(frozen=True)
class SummaryLaunch:
    """The complete input to an isolated, no-authority summary process."""

    run_id: str
    prompt: str
    timeout: float
    account_id: str | None = None
    profile: str | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    start_url: str | None = None
    start_token: str | None = None
    # The workload this turn serves and its standing instructions; a summary uses
    # the provider's summary instructions when none are supplied.
    kind: str = "summary"
    instructions: str | None = None
    max_input_bytes: int = MAX_SUMMARY_PROMPT_BYTES
    # These are contract fields consumed by a real sandbox adapter.  A summary
    # process must never receive role workspaces, MCP authority, or tools.
    tools_enabled: bool = False
    workspace_grants: tuple[str, ...] = ()
    mcp_url: str | None = None
    stateless_slot: int | None = None


class SummaryRunner(Protocol):
    """Sandbox runner with explicit start, wait, and confirmed cancellation."""

    def start(self, request: SummaryLaunch) -> Any: ...

    def wait(self, handle: Any, timeout: float) -> str | SummaryOutput: ...

    def stop(self, handle: Any) -> bool:
        """Stop and return True only after the process is confirmed exited."""
        ...


class SummaryCapacity(Protocol):
    """Durably reserve one configured provider account for a summary run."""

    def reserve_summary(
        self, db: Any, run_id: str, *, caller_session_id: str | None = None
    ) -> dict[str, Any] | None: ...


class SummaryUnavailable(Exception):
    """A provider cannot accept this attempt without retrying it here."""


class SummaryTimedOut(Exception):
    """The provider exceeded the one-turn deadline."""


@dataclass(frozen=True)
class SummaryOutput:
    text: str
    output_tokens: int | None = None
    usage: dict[str, Any] | None = None
    error: str | None = None


class _Slots(threading.BoundedSemaphore):
    """The in-process run slots, with a count a background scheduler can pace against."""

    def available(self) -> int:
        with self._cond:
            return self._value


class SummaryService:
    """Run at most MAX_SUMMARY_CONCURRENCY independent, non-retried summary turns."""

    def __init__(
        self,
        provider: SummaryRunner | None = None,
        *,
        store,
        capacity: SummaryCapacity | None = None,
    ):
        self.provider = provider
        self.store = store
        self.capacity = capacity
        self._slots = _Slots(MAX_SUMMARY_CONCURRENCY)
        self._launch_lock = threading.RLock()
        self._accepting = True
        self._inflight: set[str] = set()

    def open(self) -> None:
        with self._launch_lock:
            self._accepting = True

    def close(self) -> None:
        """Close admission to new isolated runs; runs already started finish on their own."""
        with self._launch_lock:
            self._accepting = False

    def available_slots(self) -> int:
        """Isolated runs this service could start now without a ``slot_busy`` refusal."""
        return self._slots.available()

    def _summary_reservation(self, caller_session_id: str | None):
        """The bound-account reservation for a summary; None keeps provider-free callers usable."""
        if self.capacity is None:
            return None
        return lambda db, run_id: self.capacity.reserve_summary(
            db, run_id, caller_session_id=caller_session_id
        )

    def _reserve_run(
        self,
        input_bytes: int,
        reserve,
        kind: str,
        caller_session_id: str | None,
        timeout: float = SUMMARY_TIMEOUT_SECONDS,
    ) -> tuple[str, dict[str, Any]] | str:
        """Durably reserve a run, or return why not.

        ``slot_busy`` means every stateless slot is taken: that clears as runs end.
        ``busy`` means the workload's account reservation refused the run.
        """
        run_id = "run-" + uuid4().hex
        start_token = secrets.token_urlsafe(32)
        now = self.store.clock()
        with self.store.transaction() as db:
            occupied = {row[0] for row in db.execute(
                "SELECT stateless_slot FROM summary_runs WHERE state='running' AND kind!='llm'"
            )}
            available = sorted(set(range(MAX_SUMMARY_CONCURRENCY)) - occupied)
            if not available:
                return "slot_busy"
            stateless_slot = available[0]
            reservation = {} if reserve is None else reserve(db, run_id)
            if reservation is None:
                return "busy"
            db.execute(
                "INSERT INTO summary_runs(run_id,started_at,state,input_bytes,account_id,profile,"
                "provider,model,deadline,token_hash,kind,stateless_slot) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    now,
                    "running",
                    input_bytes,
                    reservation.get("account_id"),
                    reservation.get("profile"),
                    reservation.get("provider"),
                    reservation.get("model"),
                    now + timeout,
                    hashlib.sha256(start_token.encode()).hexdigest(),
                    kind,
                    stateless_slot,
                ),
            )
            analysis_history.summary_bound(db, now, run_id, caller_session_id, reservation)
        # Only a committed reservation is in flight; reconciliation shares this lock.
        with self._launch_lock:
            self._inflight.add(run_id)
        return run_id, {**reservation, "start_token": start_token, "stateless_slot": stateless_slot}

    def resolve_credential_account(self, runtime, token: str) -> tuple[str, str, str]:
        """The (account, provider, auth file) a live caller's credential token is bound to.

        A running role activation answers with its execution binding; a started,
        unexpired summary or LLM CLI run answers with its reserved account, an LLM
        run only while its parent activation is still live. Anything else is an
        ``AuthError``.
        """
        with self.store.read() as db:
            try:
                activation = runtime._authenticate(db, token)
            except AuthError:
                activation = None
            binding = activation and runtime.accounts.binding(db, activation["session_id"])
            if binding:
                account_id, provider = binding["account_id"], binding["provider"]
            else:
                account_id, provider = self._credential_run(db, token)
            account = runtime.store.config(db).get("accounts", {}).get(account_id)
            if not account or account["provider"] != provider:
                raise AuthError("account binding changed")
        return account_id, provider, account["auth_file"]

    def _credential_run(self, db, token: str) -> tuple[str, str]:
        now = self.store.clock()
        run = db.execute(
            "SELECT account_id,provider,kind,caller_activation_id FROM summary_runs "
            "WHERE token_hash=? AND state='running' AND provider_started_at IS NOT NULL "
            "AND deadline>? AND (lease_until IS NULL OR lease_until>?)",
            (hashlib.sha256(token.encode()).hexdigest(), now, now),
        ).fetchone()
        if run is None or self.store.firm(db)["state"] not in {"running", "draining"}:
            raise AuthError("invalid credential token")
        if run["kind"] == "llm":
            parent = db.execute(
                "SELECT a.state,s.stop_cause,s.deadline FROM activations a "
                "LEFT JOIN sandbox_runs s USING(activation_id) WHERE a.activation_id=?",
                (run["caller_activation_id"],),
            ).fetchone()
            if (
                not parent
                or parent["state"] != "running"
                or parent["stop_cause"] is not None
                or (parent["deadline"] is not None and parent["deadline"] <= now)
            ):
                raise AuthError("LLM CLI parent is no longer live")
        return run["account_id"], run["provider"]

    def begin_execution(self, token: str) -> dict:
        """One-use launch permission; this token grants no role or MCP access."""
        if not isinstance(token, str) or not 1 <= len(token) <= 256:
            raise AuthError("invalid summary launch token")
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self._launch_lock, self.store.transaction() as db:
            row = db.execute("SELECT * FROM summary_runs WHERE token_hash=?", (digest,)).fetchone()
            now = self.store.clock()
            if (
                not self._accepting
                or row is None
                or row["state"] != "running"
                or row["deadline"] <= now
                or row["provider_started_at"] is not None
                or self.store.firm(db)["state"] != "running"
            ):
                raise AuthError("summary launch is no longer admitted")
            db.execute(
                "UPDATE summary_runs SET provider_started_at=? WHERE run_id=?", (now, row["run_id"])
            )
            return {"run_id": row["run_id"], "state": "running"}

    def _finish(self, run_id: str, result: dict[str, Any], started: float) -> None:
        now = self.store.clock()
        usage = self._safe_usage(result.get("usage"))
        with self.store.transaction() as db:
            db.execute(
                "UPDATE summary_runs SET finished_at=?,state=?,output_tokens=?,"
                "latency_ms=?,reason=?,"
                "input_tokens=?,cached_input_tokens=?,output_token_usage=?,reasoning_output_tokens=?,"
                "provider_context_window=?,native_compactions=?,resolved_model=? "
                "WHERE run_id=?",
                (
                    now,
                    "summarized" if result["status"] == "completed" else result["status"],
                    result.get("output_tokens"),
                    max(0, round((now - started) * 1000)),
                    result.get("reason"),
                    usage.get("input_tokens") if usage else None,
                    usage.get("cached_input_tokens") if usage else None,
                    usage.get("output_tokens") if usage else None,
                    usage.get("reasoning_output_tokens") if usage else None,
                    usage.get("provider_context_window") if usage else None,
                    usage.get("native_compactions") if usage else None,
                    usage.get("resolved_model") if usage else None,
                    run_id,
                ),
            )

    def inflight(self) -> set[str]:
        with self._launch_lock:
            return set(self._inflight)

    def reconcile(self, active_run_ids: set[str], *, host_stopped=False, candidate_ids=None) -> int:
        """Release durable summary slots only for runs absent from live inventory."""
        if not isinstance(active_run_ids, set) or any(
            not isinstance(run_id, str) or not run_id for run_id in active_run_ids
        ):
            raise TypeError("active_run_ids must be a set of non-empty strings")
        if candidate_ids is not None and not candidate_ids:
            return 0
        now = self.store.clock()
        with self._launch_lock, self.store.transaction() as db:
            active_run_ids = active_run_ids | (set() if host_stopped else self._inflight)
            if active_run_ids:
                marks = ",".join("?" for _ in active_run_ids)
                query = (
                    "UPDATE summary_runs SET state='unavailable',finished_at=?,reason=? "
                    f"WHERE state='running' AND kind!='llm' AND run_id NOT IN ({marks})"
                )
                params = (now, "host_restart", *sorted(active_run_ids))
            else:
                query = (
                    "UPDATE summary_runs SET state='unavailable',finished_at=?,reason=? "
                    "WHERE state='running' AND kind!='llm'"
                )
                params = (now, "host_restart")
            if candidate_ids is not None:
                query += " AND run_id IN (" + ",".join("?" for _ in candidate_ids) + ")"
                params += tuple(candidate_ids)
            if host_stopped:
                # Power-off proves process death, not erasure of persistent slot
                # homes. Healthy guest inventory must confirm their cleanup.
                query += " AND stateless_slot IS NULL"
            return db.execute(query, params).rowcount

    @staticmethod
    def _safe_usage(usage: dict[str, Any] | None) -> dict[str, Any] | None:
        if usage is None:
            return None
        if not isinstance(usage, dict):
            return None
        allowed = {
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "reasoning_output_tokens",
            "provider_context_window",
            "native_compactions",
            "source",
        }
        result = {}
        if model := model_name(usage.get("resolved_model")):
            result["resolved_model"] = model
        for key in allowed:
            value = usage.get(key)
            if type(value) is int and 0 <= value <= 10_000_000:
                result[key] = value
            elif key == "source" and isinstance(value, str) and 0 < len(value) <= 64:
                result[key] = value
        return result or None

    def _isolated_output(self, request: SummaryLaunch) -> tuple[str | SummaryOutput, str | None]:
        """Run a strict runner and return output plus a terminal failure reason."""
        handle = None
        deadline = time.monotonic() + request.timeout

        def confirmed_stop() -> bool:
            if handle is None:
                return True
            try:
                return self.provider.stop(handle)
            except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired):
                return False

        try:
            with self._launch_lock:
                if not self._accepting:
                    raise SummaryUnavailable("summary host is not accepting new work")
                handle = self.provider.start(request)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SummaryTimedOut
            output = self.provider.wait(handle, remaining)
            return output, None
        except (SummaryTimedOut, TimeoutError):
            if handle is not None and confirmed_stop():
                return "", "timeout"
            return "", "timeout_unconfirmed"
        except SummaryInputTooLarge:
            if handle is None:
                return "", "input_limit"
            if confirmed_stop():
                return "", "provider_error"
            return "", "provider_exit_unconfirmed"
        except SummaryUnavailable as exc:
            if handle is None or confirmed_stop():
                return "", "output_limit" if str(exc) == "output_limit" else "provider_unavailable"
            return "", "provider_exit_unconfirmed"
        except Exception:
            if handle is None:
                # Sandbox.start can create a guest process before reporting an
                # error. Without a returned Run there is no proof of
                # exit; retain the durable reservation until inventory recovery.
                return "", "provider_exit_unconfirmed"
            if confirmed_stop():
                return "", "provider_error"
            return "", "provider_exit_unconfirmed"

    def run_isolated(
        self,
        prompt: str,
        *,
        kind: str = "summary",
        instructions: str | None = None,
        reserve=None,
        max_input_bytes: int = MAX_SUMMARY_PROMPT_BYTES,
        caller_session_id: str | None = None,
        input_bytes: int | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Run one bounded, no-authority provider turn and return its text.

        ``reserve(db, run_id)`` returns the account reservation for this workload, ``{}``
        when the firm has no named accounts, or ``None`` when nothing is available.
        The result carries ``status`` ``completed`` with ``text``, or
        ``unavailable`` with a ``reason``; usage is included when reported.
        """
        run_timeout = SUMMARY_TIMEOUT_SECONDS if timeout is None else timeout
        try:
            prompt_bytes = check_prompt_size(prompt, max_input_bytes)
        except SummaryInputTooLarge:
            return {"status": "unavailable", "reason": "input_limit"}
        if self.provider is None:
            return {"status": "unavailable", "reason": "provider_unavailable"}
        if not self._slots.acquire(blocking=False):
            # Transient: a background caller can wait for a slot without charging work.
            return {"status": "unavailable", "reason": "slot_busy"}
        run_id = None
        try:
            with self._launch_lock:
                reserved = (
                    self._reserve_run(
                        prompt_bytes if input_bytes is None else input_bytes,
                        reserve,
                        kind,
                        caller_session_id,
                        run_timeout,
                    )
                    if self._accepting
                    else "busy"
                )
            if isinstance(reserved, str):
                return {"status": "unavailable", "reason": reserved}
            run_id, reservation = reserved
            started = self.store.clock()
            request = SummaryLaunch(
                run_id=run_id,
                prompt=prompt,
                timeout=run_timeout,
                account_id=reservation.get("account_id"),
                profile=reservation.get("profile"),
                provider=reservation.get("provider"),
                model=reservation.get("model"),
                effort=reservation.get("effort"),
                start_token=reservation.get("start_token"),
                kind=kind,
                instructions=instructions,
                max_input_bytes=max_input_bytes,
                stateless_slot=reservation.get("stateless_slot"),
            )
            return self._settle(request, started)
        finally:
            if run_id is not None:
                with self._launch_lock:
                    self._inflight.discard(run_id)
            self._slots.release()

    def _settle(self, request: SummaryLaunch, started: float) -> dict[str, Any]:
        """Run a reserved launch and record its outcome against the reservation."""
        run_id = request.run_id
        output, terminal_reason = self._isolated_output(request)
        if terminal_reason is not None:
            result = {"status": "unavailable", "reason": terminal_reason}
            if terminal_reason.endswith("unconfirmed"):
                # The run keeps its durable slot until inventory confirms the exit.
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE summary_runs SET reason=?,latency_ms=? WHERE run_id=?",
                        (
                            terminal_reason,
                            max(0, round((self.store.clock() - started) * 1000)),
                            run_id,
                        ),
                    )
                return result
            self._finish(run_id, result, started)
            return result
        if isinstance(output, str):
            output = SummaryOutput(output)
        if isinstance(output, SummaryOutput):
            text, output_tokens, usage = output.text, output.output_tokens, output.usage
        else:
            text, output_tokens, usage = "", None, None
        safe_usage = self._safe_usage(usage)

        def unavailable(reason: str) -> dict[str, Any]:
            result = {"status": "unavailable", "reason": reason}
            if safe_usage is not None:
                result["usage"] = safe_usage
            self._finish(run_id, result, started)
            return result

        if isinstance(output, SummaryOutput) and output.error:
            # Keep the provider's short failure kind (process_exit, result_error,
            # ...) so the run record says why; anything else is provider_error.
            error = output.error
            known = isinstance(error, str) and PROVIDER_REASON.fullmatch(error)
            return unavailable(error if known else "provider_error")
        if not isinstance(text, str) or not text.strip():
            return unavailable("empty_summary")
        raw = text.encode("utf-8")
        truncated = len(raw) > MAX_SUMMARY_TEXT_BYTES
        if truncated:
            if request.kind != "summary":
                return unavailable("output_limit")
            suffix = "\n" + SUMMARY_TRUNCATION_MARKER
            kept_bytes = MAX_SUMMARY_TEXT_BYTES - len(suffix.encode("utf-8"))
            text = raw[:kept_bytes].decode("utf-8", errors="ignore") + suffix
        result = {"status": "completed", "text": text}
        if truncated:
            result["truncated"] = True
        if output_tokens is not None:
            result["output_tokens"] = output_tokens
        if safe_usage is not None:
            result["usage"] = safe_usage
        self._finish(run_id, result, started)
        return result

    def summarize(
        self, snapshot: ContextSnapshot, *, caller_session_id: str | None = None
    ) -> dict[str, Any]:
        result_base = {
            "derived": True,
            "attribution": "derived from the listed source messages",
            "source_message_ids": list(snapshot.source_message_ids),
            "omissions": list(snapshot.omissions),
            "coverage": {
                "matching_messages": snapshot.matching_count,
                "selected_messages": len(snapshot.messages),
                "input_bytes": snapshot.input_bytes,
                "omitted_messages": max(0, snapshot.matching_count - len(snapshot.messages)),
                "oldest_selected_message_id": (
                    snapshot.source_message_ids[0] if snapshot.source_message_ids else None
                ),
                "newest_selected_message_id": (
                    snapshot.source_message_ids[-1] if snapshot.source_message_ids else None
                ),
            },
        }
        outcome = self.run_isolated(
            snapshot.prompt(),
            reserve=self._summary_reservation(caller_session_id),
            caller_session_id=caller_session_id,
            input_bytes=snapshot.input_bytes,
        )
        if outcome["status"] != "completed":
            # A role's summary never waits for a slot: any refusal is plainly busy.
            reason = "busy" if outcome["reason"] == "slot_busy" else outcome["reason"]
            result = {**result_base, "status": "unavailable", "reason": reason}
        else:
            result = {**result_base, "status": "summarized", "summary": outcome["text"]}
            if outcome.get("truncated"):
                result["truncated"] = True
            if "output_tokens" in outcome:
                result["output_tokens"] = outcome["output_tokens"]
        if "usage" in outcome:
            result["usage"] = outcome["usage"]
        return result
