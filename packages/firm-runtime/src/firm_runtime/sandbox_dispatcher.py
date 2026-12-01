"""Execution host for real sandbox invocations, with durable ownership and reconciliation."""

import json
import logging
import math
import os
import shlex
import sqlite3
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Protocol

from firm_sandbox import (
    RequestRefused,
    Run,
    RunUnsettled,
    Sandbox,
    SandboxError,
    SandboxUnavailable,
)
from firm_sandbox.firm_paths import HOST_LOCK
from firm_sandbox.locking import LockBusy, hold

from .errors import FirmError
from .execution_activity import DEFAULT_IDLE_TIMEOUT, record_activity
from .prompt_records import record_inputs, role_tool_catalog
from .provider_contract import (
    ExecutionProvider,
    ProviderError,
    ProviderResult,
    ProviderSetupError,
    RoleLaunchRequest,
)
from .provider_support import activation_url
from .public_profiles import ingest_public_profiles
from .runtime import Runtime
from .store import encoded
from .summaries import summary_role_id
from .summary_runner import SandboxSummaryRunner
from .workspaces import (
    ensure_runtime_role,
    grants_for,
    provision_runtime_role,
    sandbox_role_id,
    sandbox_run_id,
)

LOGGER = logging.getLogger(__name__)
RUN_JOURNAL_RETENTION = 7 * 24 * 60 * 60  # A week for postmortems; host history is permanent.
RUN_JOURNAL_SWEEP_INTERVAL = 60 * 60
# What recording a run's telemetry raises when the store refuses the reading (out of
# range, not encodable) or cannot write it.
STORE_REFUSALS = (TypeError, ValueError, OverflowError, sqlite3.Error)


class HostStepFailed(FirmError):
    """One of the host loop's steps failed; the subclass says which.

    Whatever a step meets (a sandbox that stops answering, a locked database, a run
    whose settlement raised) is the step's failure, never the host's: the loop reports
    it and goes on with the firm's VMs still under its control. The message is the
    step's failure, which is also its cause.
    """

    @classmethod
    def of(cls, failure: Exception):
        text = str(failure) if isinstance(failure, FirmError) else (
            f"{type(failure).__name__}: {failure}"
        )
        error = cls(text)
        for note in getattr(failure, "__notes__", ()):
            error.add_note(note)
        return error


class TickFailed(HostStepFailed):
    """One pass of the execution host failed; the next pass retries what it could not do.

    The only failure ``SandboxDispatcher.tick`` raises. The message is the pass's first
    failure; the note says how many more there were.
    """


class StartFailed(HostStepFailed):
    """The firm did not start; the only failure ``SandboxDispatcher.start`` raises.

    The firm's VMs may have booted before it failed, so the host forces a stop and
    waits for VM shutdown before it allows another start.
    """


class StopFailed(HostStepFailed):
    """A stop could not be recorded; the only failure ``SandboxDispatcher.stop`` raises.

    The firm's state is as it was, admission included, and the stop may be asked again.
    """


def _offered_catalog(catalog: list[dict], capabilities: dict) -> list[dict]:
    mac = capabilities.get("mac") is True
    github = capabilities.get("github") is True
    return [
        tool
        for tool in catalog
        if (mac or not tool["name"].startswith(("mac_", "desktop_")))
        and (github or tool["name"] != "create_repository")
    ]


class ProviderPool(Protocol):
    """Where the dispatcher gets provider adapters; production passes ``Providers``."""

    def preflight(self) -> dict:
        """Check local credentials, pausing what is broken; report the failures."""
        ...

    def for_session(self, session_id: str) -> ExecutionProvider: ...

    def summary_runner(self, sandbox: Sandbox, *, mcp_url: str) -> SandboxSummaryRunner | None:
        """The runner for no-authority summary and staffing turns, if this pool has one."""
        ...


class _MappingProviderPool:
    """Adapters keyed by execution profile, for controlled hosts and tests.

    It has no local credentials to check, and runs isolated turns only through a
    runner it is given.
    """

    def __init__(
        self,
        runtime: Runtime,
        providers: Mapping[str, ExecutionProvider],
        *,
        summary_runner: SandboxSummaryRunner | None = None,
    ):
        self.runtime, self.providers = runtime, dict(providers)
        self._summary_runner = summary_runner

    def preflight(self) -> dict:
        return {"checked_accounts": [], "failures": []}

    def for_session(self, session_id: str) -> ExecutionProvider:
        # The same profile the launch chose: the bound one, else the role's own.
        with self.runtime.store.read() as db:
            binding = self.runtime.accounts.binding(db, session_id)
            row = db.execute(
                "SELECT r.execution_profile FROM activations a JOIN roles r USING(employee_id) "
                "WHERE a.session_id=? ORDER BY a.rowid DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        profile = binding["profile"] if binding else row and row["execution_profile"]
        provider = self.providers.get(profile)
        if provider is None:
            raise FirmError("execution profile needed for reconciliation is not configured")
        return provider

    def summary_runner(self, sandbox: Sandbox, *, mcp_url: str) -> SandboxSummaryRunner | None:
        return self._summary_runner


class SandboxDispatcher:
    def __init__(
        self,
        runtime: Runtime,
        sandbox: Sandbox,
        providers: ProviderPool | Mapping[str, ExecutionProvider],
        *,
        mcp_url: str,
        execution_timeout: float = DEFAULT_IDLE_TIMEOUT,
    ):
        if not math.isfinite(execution_timeout) or execution_timeout <= 0:
            raise FirmError("execution inactivity timeout must be finite and positive")
        if isinstance(providers, Mapping):
            providers = _MappingProviderPool(runtime, providers)
        self.runtime, self.sandbox = runtime, sandbox
        self.providers: ProviderPool = providers
        self.mcp_url, self.execution_timeout = mcp_url, execution_timeout
        # Runtime collaborators pointed at this sandbox while the host is open, as
        # (owner, attribute, previous value, installed value), restored on release.
        self._hooks: list[tuple[object, str, object, object]] = []
        self._host_lock = None
        self._launches: dict[str, Future] = {}
        # Last streamed allowance event recorded per activation; a quiet run must
        # not re-record an older reading over a concurrent run's newer one.
        self._subscription_events: dict[str, str] = {}
        # Each activation's output as read so far, so a tick fetches only a log's new
        # tail instead of paging it from byte 0. Its length is the next read's offset.
        self._logs: dict[str, bytearray] = {}
        self._pool = None
        self._retired = set()
        self._retire_not_before = {}
        self._summary_runner = None
        self._next_journal_sweep = 0
        self._preflight_failures: frozenset[tuple[str, str, str]] | None = None
        # A tick whose probe failed recorded "unknown"; the next healthy one restores it.
        self._probe_failed = False

    def __enter__(self):
        if self._host_lock is not None:
            raise FirmError("dispatcher is already open")
        # One host per firm: held in the firm's lock directory for the host's life. A
        # dispatcher refused the lock acquired nothing, so it has nothing to release;
        # the runtime's Mac calls and GitHub tokens belong to the host that holds it.
        try:
            self._host_lock = hold(self.sandbox.config.locks, HOST_LOCK, timeout=0)
        except LockBusy:
            raise FirmError("another execution host owns this firm") from None
        try:
            with self.runtime.store.transaction() as db:
                config = self.runtime.store.config(db)
                existing = db.execute("SELECT * FROM execution_host WHERE singleton=1").fetchone()
                root, firm_id = str(self.sandbox.config.root), self.sandbox.config.firm_id
                identity = self.sandbox.identity()
                if existing is not None:
                    self._validate_binding(db, existing, root, firm_id, identity)
                    db.execute(
                        "UPDATE execution_host SET sandbox_root=? WHERE singleton=1", (root,)
                    )
                    # The previous runtime process owned those runs; reacquiring
                    # its host locks cannot resume them, so they are swept before new work.
                    db.execute(
                        "UPDATE sandbox_runs SET stop_cause='host_restart' "
                        "WHERE stop_cause IS NULL AND activation_id IN "
                        "(SELECT activation_id FROM activations "
                        "WHERE state IN ('admitted','running'))"
                    )
                else:
                    db.execute(
                        "INSERT INTO execution_host(singleton,sandbox_root,sandbox_firm_id,"
                        "sandbox_identity) VALUES(1,?,?,?)",
                        (root, firm_id, identity),
                    )
            self._pool = ThreadPoolExecutor(
                max_workers=config["max_active"], thread_name_prefix="firm-launch"
            )
            self._install(
                "lifecycle",
                "provision_role",
                lambda employee_id: provision_runtime_role(
                    self.runtime.store,
                    self.sandbox.config.root,
                    employee_id,
                    files=self.sandbox.file_server,
                ),
            )
            self._install("discovery", "files", self.sandbox.file_server)
            self._install("messaging", "files", self.sandbox.file_server)
            self._install("hosts", "sandbox", self.sandbox)
            self._install(
                "lifecycle",
                "layout_for",
                lambda employee_id: self.sandbox.layout(sandbox_role_id(employee_id)),
            )
            self._tool_catalog = role_tool_catalog(self.runtime)
            self.runtime.mac.open(
                acquire=lambda employee_id, activation_id, *, commit: self.sandbox.mac_acquire(
                    sandbox_role_id(employee_id), activation_id, commit=commit
                ),
                release=self.sandbox.mac_release,
                status=self.sandbox.mac_status,
                connect=self.sandbox.mac_connect,
                write_work_file=lambda employee_id, directory, name, data: (
                    self.sandbox.file_server.write_work_file(
                        sandbox_role_id(employee_id), directory, name, data
                    )
                ),
            )
            # Context summaries share this already-running sandbox host; they
            # do not admit a role, boot another VM, or receive role authority.
            self._summary_runner = self.providers.summary_runner(
                self.sandbox, mcp_url=self.mcp_url
            )
            if self._summary_runner is not None:
                self._install("summary_service", "provider", self._summary_runner)
            return self
        except BaseException:
            self._release()
            raise

    def _install(self, owner: str, name: str, value) -> None:
        target = getattr(self.runtime, owner)
        self._hooks.append((target, name, getattr(target, name), value))
        setattr(target, name, value)

    def _restore_hooks(self) -> None:
        """Put back what each hook held before this host, unless something replaced ours."""
        while self._hooks:
            target, name, previous, installed = self._hooks.pop()
            if getattr(target, name) is installed:
                setattr(target, name, previous)

    def _validate_binding(self, db, existing, root: str, firm_id: str, identity: str) -> None:
        if (existing["sandbox_firm_id"], existing["sandbox_identity"]) != (firm_id, identity):
            raise FirmError("firm is bound to a different sandbox identity")
        if existing["sandbox_root"] == root:
            return
        # A copied database or directory must not turn one firm into two hosts.
        # lstat semantics count even a dangling symlink as an occupied old path.
        previous = Path(existing["sandbox_root"])
        if os.path.lexists(previous):
            raise FirmError("cannot relocate firm while its previous sandbox root exists")
        active = db.execute(
            "SELECT 1 FROM activations WHERE state IN ('admitted','running') LIMIT 1"
        ).fetchone()
        if self.runtime.store.firm(db)["state"] != "stopped" or active is not None:
            raise FirmError("stop the firm and settle its executions before relocating it")
        if self.sandbox.infrastructure_status().get("running") is not False:
            raise FirmError("firm VMs must be confirmed stopped before relocating the firm")
        db.execute("UPDATE execution_host SET infrastructure_state='stopped' WHERE singleton=1")

    def _require_open(self):
        if self._host_lock is None:
            raise FirmError("execution host must own the firm and sandbox")

    def _infrastructure_state(self, value: str):
        with self.runtime.store.transaction() as db:
            db.execute("UPDATE execution_host SET infrastructure_state=?", (value,))

    def _records(self, *, active_only=False):
        with self.runtime.store.read() as db:
            sql = "SELECT s.*,a.state,a.started_at,a.launch_attempted_at,a.session_id "
            sql += "FROM sandbox_runs s JOIN activations a USING(activation_id)"
            if active_only:
                sql += " WHERE a.state IN ('admitted','running')"
            return [dict(r) for r in db.execute(sql)]

    def _inventory(self) -> dict[str, tuple[Run, dict]]:
        # Sandbox.inventory carries the current VM generation, so a run from a
        # discarded generation is simply absent rather than mismatched.
        return self.sandbox.inventory()

    def _summary_records(self, run_ids=()):
        with self.runtime.store.read() as db:
            query = "SELECT * FROM summary_runs WHERE kind!='llm' AND (state='running'"
            if run_ids:
                query += " OR run_id IN (" + ",".join("?" for _ in run_ids) + ")"
            query += ")"
            return [dict(row) for row in db.execute(query, tuple(run_ids))]

    def _save_run(self, activation_id: str, run: Run):
        with self.runtime.store.transaction() as db:
            row = db.execute(
                "SELECT * FROM sandbox_runs WHERE activation_id=?", (activation_id,)
            ).fetchone()
            if not row or (row["role_id"], row["run_id"]) != (run.role_id, run.run_id):
                raise FirmError("sandbox returned a mismatched invocation")
            if row["vm_generation"] and row["vm_generation"] != run.vm_generation:
                raise FirmError("sandbox invocation VM generation changed")
            db.execute(
                "UPDATE sandbox_runs SET vm_generation=? WHERE activation_id=?",
                (run.vm_generation, activation_id),
            )

    def start(self):
        """Boot the firm's VMs and open admission; whatever fails is raised as ``StartFailed``.

        A start that fails after the VMs booted leaves the infrastructure ``unknown``,
        so the host forces a stop and confirms VM shutdown before another start.
        """
        try:
            return self._start()
        except Exception as exc:
            raise StartFailed.of(exc) from exc

    def _start(self):
        from .guidance import catalog  # noqa: PLC0415 - tests patch guidance.catalog

        catalog()
        self._require_open()
        if self._launches or (self._summary_runner and self._summary_runner.pending_launches()):
            raise FirmError("finish pending launch calls before restarting the firm VMs")
        self._preflight()
        with self.runtime.store.transaction() as db:
            if self.runtime.store.firm(db)["state"] in {"draining", "stopping"}:
                raise FirmError("finish stopping current execution before starting")
            db.execute(
                "UPDATE execution_host SET infrastructure_state='starting' WHERE singleton=1"
            )
        try:
            self.sandbox.up()
            try:
                # The runtime is the record of the owner's grants; a restarted firm keeps
                # them. Roles never run against a policy that differs from the record.
                self.runtime.hosts.push()
            except (SandboxError, sqlite3.Error) as exc:
                # The sandbox did not take the record, or the record could not be read
                # under the write lock. Runs adopted from before a host restart are still
                # executing under a policy that is not the record; nothing may keep
                # running past this.
                try:
                    self.sandbox.down(force=True)
                except SandboxError:
                    LOGGER.exception("Could not power off the firm VMs after a failed start")
                raise FirmError(
                    f"the owner's granted hosts could not be applied to the sandbox: {exc}; "
                    "the firm VMs were powered off"
                ) from exc
            self.reconcile()
            # File-server boot replays its ledger, but employees hired while this
            # host was closed may not be recorded there yet. Finish their workspaces
            # before any guest can wait at its activation gate behind provisioning.
            with self.runtime.store.read() as db:
                employees = [row[0] for row in db.execute(
                    "SELECT employee_id FROM roles WHERE employment='active' "
                    "ORDER BY length(address),address"
                )]
            for employee_id in employees:
                with self.runtime.store.read() as db:
                    infrastructure = db.execute(
                        "SELECT infrastructure_state FROM execution_host WHERE singleton=1"
                    ).fetchone()[0]
                    if (infrastructure != "starting"
                            or self.runtime.store.firm(db)["state"] in {"draining", "stopping"}):
                        raise FirmError(
                            "firm startup was interrupted; finish stopping before starting"
                        )
                try:
                    ensure_runtime_role(
                        self.runtime.store,
                        self.sandbox.config.root,
                        employee_id,
                        files=self.sandbox.file_server,
                    )
                except BaseException:
                    # A reopened firm's durable state can already be running.
                    # Failed preparation must close admission there as well.
                    self.runtime.stop(force=True)
                    raise
            with self.runtime.store.transaction() as db:
                infrastructure = db.execute(
                    "SELECT infrastructure_state FROM execution_host WHERE singleton=1"
                ).fetchone()[0]
                if (infrastructure != "starting"
                        or self.runtime.store.firm(db)["state"] in {"draining", "stopping"}):
                    raise FirmError("firm startup was interrupted; finish stopping before starting")
                db.execute("UPDATE execution_host SET infrastructure_state='running'")
            self.runtime.start()
        except BaseException:
            self._infrastructure_state("unknown")
            raise
        return self.runtime.status()

    def _preflight(self):
        """Report newly observed local setup failures without spamming every tick."""
        report = self.providers.preflight()
        firm = shlex.quote(str(self.sandbox.config.root))
        failures = frozenset(
            (failure["scope"], failure["dependency"], failure["code"])
            for failure in report.get("failures", [])
        )
        previous = self._preflight_failures or frozenset()
        for scope, dependency, code in sorted(failures - previous):
            LOGGER.warning(
                "Provider preflight failed for %s %s (%s). Run `firm accounts %s` to "
                "inspect the hold and configured authentication path; repair it, then run "
                "`firm clear-hold %s INCIDENT_ID`.",
                scope,
                dependency,
                code,
                firm,
                firm,
            )
        if self._preflight_failures and not failures:
            LOGGER.info(
                "Provider preflight now passes. Existing holds remain until cleared with "
                "`firm clear-hold %s INCIDENT_ID`.",
                firm,
            )
        self._preflight_failures = failures
        return report

    def _sweep_expired_llm_runs(self):
        now = self.runtime.store.clock()
        with self.runtime.store.read() as db:
            stale = db.execute(
                "SELECT 1 FROM summary_runs t LEFT JOIN activations a "
                "ON a.activation_id=t.caller_activation_id "
                "LEFT JOIN sandbox_runs s ON s.activation_id=a.activation_id "
                "WHERE t.kind='llm' AND t.state='running' "
                "AND ((t.deadline IS NOT NULL AND t.deadline<=?) "
                "OR (t.lease_until IS NOT NULL AND t.lease_until<=?) "
                "OR a.activation_id IS NULL OR a.state!='running' OR s.stop_cause IS NOT NULL "
                "OR (s.deadline IS NOT NULL AND s.deadline<=?)) LIMIT 1",
                (now, now, now),
            ).fetchone()
        if stale is not None:
            with self.runtime.store.transaction() as db:
                self.runtime.llm_service.sweep_expired(db, self.runtime.store.clock())

    def reconcile(self):
        """Observe the sandbox, settle each run, then do the firm-wide duties.

        Missing runs count as exited only after a healthy inventory. Each run settles on
        its own: one that cannot (an unconfirmed stop or cleanup, or anything else its
        settlement raises) is held as stuck while the others are still polled, except
        that a sandbox which stops answering ends the polling, since no further run can
        be observed. Whatever happened, the firm-wide duties run, so ended activations
        free their Mac lease and GitHub tokens; then the first failure is raised.
        """
        self._require_open()
        failures = []
        inventory = None
        try:
            inventory = self._observe()
            self._settle_runs(inventory, failures)
        except Exception as exc:
            failures.append(exc)
        duties = [self._finish_orphans]
        if inventory is not None:
            duties.append(lambda: self._prune_run_journals(inventory))
        duties += [self.runtime.mac.refresh, self.runtime.github.settle]
        self._perform(duties, failures)
        self._raise_first(failures)
        return inventory

    @staticmethod
    def _perform(duties, failures):
        """Run every duty in order; one that fails is recorded and never skips the next."""
        for duty in duties:
            try:
                duty()
            except Exception as exc:
                failures.append(exc)

    @staticmethod
    def _raise_first(failures):
        if failures:
            first = failures[0]
            if len(failures) > 1:
                first.add_note(
                    f"{len(failures) - 1} more failure(s) in this pass: "
                    + "; ".join(f"{type(exc).__name__}: {exc}" for exc in failures[1:])
                )
            raise first

    def _observe(self):
        """The sandbox's inventory, with summary runs reconciled against it.

        Raises before any run is settled when execution this firm did not register is
        active, since no run in that inventory can then be trusted to be this firm's.
        """
        self._sweep_expired_llm_runs()
        ingest_public_profiles(
            self.runtime.store,
            files=self.sandbox.file_server,
        )
        summary_candidates = {row["run_id"] for row in self._summary_records()}
        summary_protected = self.runtime.summary_service.inflight()
        if self._summary_runner:
            summary_protected |= self._summary_runner.pending_launches()
        inventory = self._inventory()
        summary_records = self._summary_records(inventory)
        for row in summary_records:
            entry = inventory.get(row["run_id"])
            if entry is not None:
                run, info = entry
                if (run.role_id == summary_role_id(row["run_id"], row["stateless_slot"])
                        and not info.get("running")):
                    self._record_settlement(run, info)
        summary_protected |= {row["run_id"] for row in summary_records} - summary_candidates
        if self._summary_runner:
            active_summaries = self._summary_runner.reconcile(
                inventory,
                summary_records,
                now=self.runtime.store.clock(),
                stopping=self.runtime.status()["state"] == "stopping",
                protected=summary_protected,
            )
            self.runtime.summary_service.reconcile(
                active_summaries | summary_protected,
                candidate_ids=summary_candidates,
            )
        registered = {r["run_id"] for r in self._records()}
        registered |= {r["run_id"] for r in summary_records}
        for run_id, (_run, info) in inventory.items():
            if run_id not in registered and info["running"]:
                raise FirmError("sandbox has active execution not registered to this firm")
        return inventory

    def _settle_runs(self, inventory, failures):
        """Settle each registered run against ``inventory``; record what could not settle."""
        hard_stopping = self.runtime.status()["state"] == "stopping"
        for row in self._records():
            try:
                self._settle_run(row, inventory.get(row["run_id"]), hard_stopping)
            except SandboxUnavailable as exc:
                failures.append(exc)
                return  # Nothing more of any run can be observed in this pass.
            except Exception as exc:
                failures.append(exc)

    def _settle_run(self, row, entry, hard_stopping):
        if row["state"] not in {"admitted", "running"}:
            if entry is not None and entry[1]["running"]:
                raise FirmError("a completed activation still has active sandbox execution")
            return
        # A hard stop may act on a deterministically identified run even
        # while its sandbox call is unresolved. Keep the Future reservation
        # until it resolves so the VM cannot shut down ahead of a late create.
        if row["activation_id"] in self._launches and (
            entry is None or not (hard_stopping or row["stop_cause"] == "owner_stop")
        ):
            return
        if entry is None:
            self._missing(row)
            return
        run, info = entry
        self._save_run(row["activation_id"], run)
        self._poll_run(row, run, info)

    def _finish_orphans(self):
        """End activations admitted without a launch record: no process was ever started.

        During a hard stop that is the owner's stop, as for a run gone with its VM;
        otherwise a crash left them.
        """
        with self.runtime.store.read() as db:
            orphans = [
                r[0]
                for r in db.execute(
                    "SELECT activation_id FROM activations WHERE state IN ('admitted','running') "
                    "AND activation_id NOT IN (SELECT activation_id FROM sandbox_runs)"
                )
            ]
        stopping = self.runtime.status()["state"] == "stopping"
        for aid in orphans:
            self.runtime.finish(
                aid, "interrupted", category="owner_stop" if stopping else "host_restart"
            )

    def _record_settlement(self, run, info):
        with self.runtime.store.transaction() as db:
            db.execute(
                "INSERT INTO sandbox_run_settlements "
                "(run_id,role_id,vm_generation,recorded_at,usage_json) "
                "VALUES(?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                "usage_json=excluded.usage_json "
                "WHERE usage_json IS NOT excluded.usage_json",
                (run.run_id, run.role_id, run.vm_generation, self.runtime.store.clock(),
                 json.dumps(info.get("usage"))),
            )

    def _prune_run_journals(self, inventory):
        now = self.runtime.store.clock()
        if now < self._next_journal_sweep:
            return
        self._next_journal_sweep = now + RUN_JOURNAL_SWEEP_INTERVAL
        cutoff = now - RUN_JOURNAL_RETENTION
        with self.runtime.store.read() as db:
            roles = {row["run_id"]: dict(row) for row in db.execute(
                "SELECT s.*,a.session_id FROM sandbox_runs s "
                "JOIN activations a USING(activation_id) "
                "WHERE a.state NOT IN ('admitted','running') AND a.finished_at<?", (cutoff,),
            )}
            summaries = {row[0]: row[1] for row in db.execute(
                "SELECT run_id,stateless_slot FROM summary_runs WHERE kind!='llm' "
                "AND state!='running' AND finished_at<?",
                (cutoff,),
            )}
        protected = self.runtime.summary_service.inflight()
        if self._summary_runner:
            protected |= self._summary_runner.pending_launches()
        for run_id, (run, info) in inventory.items():
            ended = info.get("ended")
            if (info.get("running") or info.get("unresolved") or run_id in protected
                    or (ended is not None and ended >= cutoff)
                    or (ended is None and not info.get("interrupted"))):
                continue
            row = roles.get(run_id)
            if row is None and run_id not in summaries:
                continue  # Operator journals and unknown execution are never ours to discard.
            if row is None and run.role_id != summary_role_id(run_id, summaries[run_id]):
                continue
            if row is not None and (row["role_id"], row["vm_generation"]) != (
                run.role_id, run.vm_generation,
            ):
                continue
            try:
                if row is not None:
                    logs = self._read_logs(row, run, info)
                    if logs is None:
                        continue
                    self._record_tool_calls(row, logs, strict=True)
                    self._observe_usage(row, logs, historical=True, strict=True)
                    self._record_usage(row["activation_id"], info.get("usage"))
                self._record_settlement(run, info)
                self.sandbox.remove(run)
            except SandboxUnavailable:
                LOGGER.warning("Run journal sweep deferred: the sandbox stopped answering")
                break
            except (RequestRefused, *STORE_REFUSALS) as exc:
                # A journal the guest will not remove, or a record the store refused, is
                # kept for a later sweep; it never fails the tick that found it.
                LOGGER.warning("Run journal %s retained (%s)", run_id, type(exc).__name__)
            finally:
                if row is not None:
                    self._forget_log(row["activation_id"])

    def _missing(self, row):
        if row["stop_cause"] == "owner_stop" or self.runtime.status()["state"] == "stopping":
            self.runtime.finish(
                row["activation_id"],
                "interrupted",
                category="owner_stop",
                check_provider_session=True,
            )
        else:
            self.runtime.finish(
                row["activation_id"],
                "interrupted",
                category="host_restart",
                failure="sandbox invocation is absent from healthy inventory",
                check_provider_session=True,
            )
        self._forget_log(row["activation_id"])

    def _provider(self, row) -> ExecutionProvider:
        return self.providers.for_session(row["session_id"])

    def _remember_session(self, row, parsed):
        """Record the run's native conversation; False when the session already holds another.

        The role writes the log the ID comes from, so a mismatch is that run's own
        failure, never an error of the tick collecting it.
        """
        native = parsed.provider_session_id
        if native:
            with self.runtime.store.transaction() as db:
                old = db.execute(
                    "SELECT * FROM provider_sessions WHERE session_id=?", (row["session_id"],)
                ).fetchone()
                if old and (old["execution_profile"], old["native_session_id"]) != (
                    row["execution_profile"],
                    native,
                ):
                    return False
                db.execute(
                    "INSERT OR IGNORE INTO provider_sessions VALUES(?,?,?)",
                    (row["session_id"], row["execution_profile"], native),
                )
        return True

    def _parse_result(self, row, logs, exit_code):
        """The run's outcome as its provider reads it.

        The provider's parsers are total over any log a role can write: a log they cannot
        read is an ordinary failed result of that run. A run whose provider binding is
        gone (its profile removed from the configuration) cannot be read at all; that is
        the firm's configuration, not the role's output, so it raises and the run is
        held unsettled until the owner restores the profile, rather than failed and
        charged to the role.
        """
        return self._provider(row).parse_result(logs, exit_code)

    def _observe_usage(self, row, logs, *, historical=False, strict=False):
        provider = self._provider(row)
        # Advisory telemetry must not fail otherwise valid role execution: a reading the
        # store refuses leaves usage unrecorded.
        usage = provider.parse_usage(logs)
        try:
            self.runtime.record_usage(row["activation_id"], usage, historical=historical)
        except STORE_REFUSALS as exc:
            if strict or isinstance(exc, FirmError):
                raise
            LOGGER.warning(
                "Usage for %s not recorded (%s)", row["activation_id"], type(exc).__name__
            )
        if historical:
            return  # Old journal windows must never become fresh subscription readings.
        reading = provider.parse_subscription(logs)
        aid = row["activation_id"]
        if reading is None or self._subscription_events.get(aid) == reading.event_id:
            return
        with self.runtime.store.read() as db:
            binding = self.runtime.accounts.binding(db, row["session_id"])
        if binding:
            try:
                self.runtime.accounts.record_subscription(
                    binding["account_id"],
                    list(reading.windows),
                    status=reading.status,
                    warning=reading.warning,
                )
            except STORE_REFUSALS as exc:
                if strict or isinstance(exc, FirmError):
                    raise
                LOGGER.warning(
                    "Subscription reading for %s not recorded (%s)", aid, type(exc).__name__
                )
        self._subscription_events[aid] = reading.event_id

    def _read_logs(self, row, run, info):
        """The run's full output so far, fetched only past what was already read.

        ``info["log_bytes"]`` is the guest's own stat of the log file, taken at the
        same moment as ``info["running"]``, so a size equal to what is already
        buffered means nothing new was written and costs no call at all. A run's
        log only ever grows.

        ``None`` when the guest refused this one run's log: the next pass reads it
        again. A sandbox that does not answer is raised, which ends the pass, as for
        any other call.
        """
        buffer = self._logs.setdefault(row["activation_id"], bytearray())
        size = info["log_bytes"]
        if size > len(buffer):
            try:
                buffer.extend(self.sandbox.logs(run, offset=len(buffer), until=size))
            except RequestRefused as exc:
                LOGGER.warning(
                    "Log snapshot unavailable for %s (%s)", run.run_id, type(exc).__name__
                )
                return None
        if len(buffer) < size:
            LOGGER.warning("Log snapshot incomplete for %s", run.run_id)
            return None
        return bytes(buffer)

    def _forget_log(self, activation_id):
        self._logs.pop(activation_id, None)
        self._subscription_events.pop(activation_id, None)

    def _record_usage(self, activation_id, usage):
        """What the role's slice used, as the guest read it before stopping the slice.

        Unknown stays NULL: the peak is an upper bound (it counts page cache), and a
        run whose slice was already gone has no reading at all.
        """
        if not usage:
            return
        with self.runtime.store.transaction() as db:
            db.execute(
                "UPDATE sandbox_runs SET memory_peak_bytes=?,cpu_usec=?,oom_kills=? "
                "WHERE activation_id=?",
                (
                    usage.get("memory_peak_bytes"),
                    usage.get("cpu_usec"),
                    usage.get("oom_kills"),
                    activation_id,
                ),
            )

    def _record_tool_calls(self, row, logs, *, strict=False):
        """Tally what the period called, from the log this collection already holds."""
        # A failed write leaves the period unmeasured, which coverage reports; it must not
        # fail an otherwise valid role execution or the tick collecting it.
        tally = self._provider(row).parse_tool_calls(logs)
        try:
            self.runtime.record_tool_calls(row["activation_id"], tally)
        except STORE_REFUSALS as exc:
            if strict or isinstance(exc, FirmError):
                raise
            LOGGER.warning("Tool calls for %s not recorded: %s", row["activation_id"], exc)

    def _finish_run(self, row, run, info, *, parsed=None, logs=None):
        # A pending sandbox call can still start its guest run after a concurrent stop.
        # Keep the role reservation until that launch call has also settled.
        if row["activation_id"] in self._launches:
            return
        self._record_usage(row["activation_id"], info.get("usage"))
        self._record_settlement(run, info)
        if info.get("unresolved"):
            raise FirmError("sandbox has not confirmed execution cleanup")
        with self.runtime.store.read() as db:
            activation = self.runtime.activation(db, row["activation_id"])
            row = {**row, "state": activation["state"], "started_at": activation["started_at"]}
        if row["stop_cause"] == "host_restart":
            self._finish_after_restart(row, run, info)
            return
        if parsed is None:
            logs = self._read_logs(row, run, info)
            if logs is not None:
                parsed = self._parse_result(row, logs, info["exit_code"])
            elif row["stop_cause"] not in {"owner_stop", "timeout"}:
                return  # Retry terminal collection; missing logs are not a provider outcome.
        if logs is not None:
            self._observe_usage(row, logs)
            self._record_tool_calls(row, logs)
        conflict = parsed is not None and not self._remember_session(row, parsed)
        if conflict:
            # A log naming a conversation other than the session's fails this run and
            # discards the session, so the next period starts a fresh conversation.
            parsed = ProviderResult(
                None,
                False,
                None,
                ProviderError(
                    kind="invalid_output",
                    category="unknown",
                    message="The provider log names a different conversation",
                    exit_code=info.get("exit_code"),
                    code="resume_id_mismatch",
                ),
            )
        # A run can finish its work in the instant between the last refresh and the stop:
        # it then exited by itself, successfully, and the claim does not make that a timeout.
        completed = (
            row["state"] == "running"
            and info.get("exit_code") == 0
            and parsed is not None
            and parsed.success
        )
        if row["stop_cause"] == "owner_stop":
            self.runtime.finish(
                row["activation_id"],
                "interrupted",
                category="owner_stop",
                check_provider_session=True,
                discard_session=conflict,
            )
        elif row["stop_cause"] == "timeout" and not completed:
            self.runtime.finish(
                row["activation_id"],
                "failed",
                failure="execution inactivity timeout expired",
                check_provider_session=True,
                discard_session=conflict,
            )
        elif parsed is not None and parsed.interrupted:
            self.runtime.finish(
                row["activation_id"],
                "interrupted",
                category="transient",
                check_provider_session=True,
            )
        elif row["state"] == "running" and parsed.success:
            # AGY can report SUCCESS after silently dropping its MCP server.
            # Check the current activation's receipt atomically with settlement;
            # missing MCP consumes the failure budget rather than a refunded yield.
            self.runtime.finish(
                row["activation_id"],
                require_mcp_catalog=self._provider(row).name == "agy",
                check_provider_session=True,
            )
        else:
            kind, category, retry_at, failure = self._provider_failure(parsed)
            self.runtime.finish(
                row["activation_id"],
                "failed",
                failure=failure,
                failure_code=parsed.error.code if parsed.error else None,
                category=category,
                retry_after=retry_at,
                check_provider_session=True,
                discard_session=conflict
                or (self._provider(row).name == "agy" and kind == "result_error"),
            )
        self._forget_log(row["activation_id"])

    def _finish_after_restart(self, row, run, info):
        """Settle a run a host restart interrupted, backfilling what its log still shows."""
        logs = self._read_logs(row, run, info)
        if logs is not None:
            self._observe_usage(row, logs, historical=True)
            self._record_tool_calls(row, logs)
        # Runtime loss is established when the host locks are reacquired;
        # partial provider output is not needed to classify interruption.
        self.runtime.finish(
            row["activation_id"],
            "interrupted",
            category="host_restart",
            check_provider_session=True,
        )
        self._forget_log(row["activation_id"])

    def _provider_failure(self, parsed):
        """A failed result's kind, category, retry time and bounded failure text."""
        error = parsed.error
        if error is None:
            return "invalid_output", "unknown", None, "provider: invalid_output"
        retry_at = error.reset_at
        if error.retry_after_seconds is not None:
            retry_at = max(retry_at or 0, self.runtime.store.clock() + error.retry_after_seconds)
        # Raw provider text can contain secrets. Persist only the bounded
        # classification, plus the bounded provider code and configured model
        # when the adapter supplied them - e.g. "provider: result_error
        # not_found_error model=claude-x" names exactly what was rejected.
        failure = f"provider: {error.kind}"
        if error.code:
            failure += f" {error.code}"
        if error.model:
            failure += f" model={error.model}"
        return error.kind, error.category, retry_at, failure

    def _stop(self, run, failure):
        """Stop the run; a stop or cleanup the guest did not confirm leaves only it stuck.

        ``RunUnsettled`` is this run's state, raised as ``failure`` for ``reconcile`` to
        hold, with what the guest said. Any other sandbox error propagates as itself and
        names its own cause: a VM, channel or controller that did not answer, or a
        refusal the host met on the way (an unsafe runtime directory, say).
        """
        try:
            return self.sandbox.stop(run)
        except RunUnsettled as exc:
            raise FirmError(f"{failure}: {exc}") from exc

    def _poll_run(self, row, run, info):
        if info.get("unresolved"):
            self._record_usage(row["activation_id"], info.get("usage"))
            self._record_settlement(run, info)
            if row["stop_cause"] != "host_restart":
                info = self._stop(run, "sandbox has not confirmed execution cleanup")
        if row["stop_cause"] == "host_restart":
            # An unsettled launch retains its reservation and ownership until
            # its sandbox call settles, even when a restart stop is pending.
            if row["activation_id"] in self._launches:
                return
            info = self._stop(run, "interrupted execution has not confirmed cleanup")
            self._finish_run(row, run, info)
            return
        logs = self._read_activity(row, run, info)
        if not info["running"]:
            self._finish_exited_run(row, run, info, logs)
            return
        with self.runtime.store.read() as db:
            session = db.execute(
                "SELECT 1 FROM provider_sessions WHERE session_id=?", (row["session_id"],)
            ).fetchone()
        if not session and logs is not None:
            parsed = self._parse_result(row, logs, 0)
            self._remember_session(row, parsed)
        # One reading of the clock decides both whether a stop may be due and, below,
        # whether the deadline passed, so no timeout is claimed that was not refreshed for.
        now = self.runtime.store.clock()
        if (
            row["stop_cause"] is None
            and now < row["deadline"]
            and self.runtime.status()["state"] != "stopping"
        ):
            return
        # The inventory this tick polled from is a snapshot taken before this run was
        # read; a run that wrote its last output and exited since then is still seen here
        # as running and silent. Refresh status and activity before claiming any
        # termination from that snapshot: a run that turns out to have already exited is
        # settled by its own exit, and output the refresh picks up can still push the
        # deadline past the claim that follows.
        info = self.sandbox.status(run)
        logs = self._read_activity(row, run, info)
        if not info["running"]:
            self._finish_exited_run(row, run, info, logs)
            return
        # Read the refreshed deadline and claim termination in one transaction,
        # serialized with concurrent role tool calls. Once claimed, new output
        # cannot revoke a stop already in progress.
        with self.runtime.store.transaction() as db:
            current = db.execute(
                "SELECT deadline,stop_cause FROM sandbox_runs WHERE activation_id=?",
                (row["activation_id"],),
            ).fetchone()
            # A cause already claimed (a timeout, a host restart) is kept: a later
            # owner stop does not rewrite why the run was stopped.
            cause = current["stop_cause"]
            if cause is None:
                if self.runtime.store.firm(db)["state"] == "stopping":
                    cause = "owner_stop"
                elif now >= current["deadline"]:
                    cause = "timeout"
                if cause:
                    db.execute(
                        "UPDATE sandbox_runs SET stop_cause=? "
                        "WHERE activation_id=? AND stop_cause IS NULL",
                        (cause, row["activation_id"]),
                    )
        if cause:
            info = self._stop(run, "sandbox has not confirmed execution termination")
            self._finish_run({**row, "stop_cause": cause}, run, info)

    def _read_activity(self, row, run, info):
        """Read the run's log and record any output as activity and usage; return the log."""
        logs = self._read_logs(row, run, info)
        if logs is not None:
            record_activity(self.runtime.store, row["activation_id"], output=logs)
            self._observe_usage(row, logs)
        return logs

    def _finish_exited_run(self, row, run, info, logs):
        """Settle a run whose status already shows it not running, by its own exit."""
        if logs is None:
            if row["stop_cause"] in {"owner_stop", "timeout"}:
                self._finish_run(row, run, info)
            return
        parsed = self._parse_result(row, logs, info["exit_code"])
        state = self.runtime.status()["state"]
        if (
            row["stop_cause"] is None
            and row["state"] == "admitted"
            and state in {"draining", "stopping"}
        ):
            # Admission closure itself causes this specific prestart exit.
            # Other exits during drain remain genuine provider/host failures.
            if parsed.error is not None and parsed.error.kind == "activation_gate":
                with self.runtime.store.transaction() as db:
                    # A cause claimed since this tick's snapshot (a timeout, a restart)
                    # stands; only an unclaimed run becomes an owner stop.
                    db.execute(
                        "UPDATE sandbox_runs SET stop_cause='owner_stop' "
                        "WHERE activation_id=? AND stop_cause IS NULL",
                        (row["activation_id"],),
                    )
                    cause = db.execute(
                        "SELECT stop_cause FROM sandbox_runs WHERE activation_id=?",
                        (row["activation_id"],),
                    ).fetchone()[0]
                row = {**row, "stop_cause": cause}
        self._finish_run(row, run, info, parsed=parsed, logs=logs)

    def _hard_stop(self):
        # Power off first: guest inventory and SSH may be unavailable precisely
        # when an owner needs this control. No activation settles before proof.
        # Close new starts and make a bounded attempt to settle pending
        # summary launches before the host-only hard stop. A failed guest stop is
        # intentionally tolerated; VM shutdown and inventory reconciliation are
        # the authoritative exit proof.
        self.runtime.levels.close()
        self.runtime.summary_service.close()
        if self._summary_runner:
            self._summary_runner.cancel_all()
        summary_before = self._summary_runner.pending_launches() if self._summary_runner else set()
        self._power_off("firm VM shutdown is not confirmed")
        summary_pending = self._summary_runner.pending_launches() if self._summary_runner else set()
        if summary_before - summary_pending:
            # A summary launch may have settled after the first power-off. No late
            # create can follow this second proof once all launches are settled.
            self._power_off("firm VM shutdown is not confirmed after summary launch settled")
        for aid, future in list(self._launches.items()):
            if not future.done():
                continue
            # A late sandbox result is not proof of termination. Reassert the
            # host boundary after it settles, before releasing its reservation.
            self._power_off("firm VM shutdown is not confirmed after launch settled")
            del self._launches[aid]
            try:
                run = future.result()
            except SandboxError:
                continue  # Whatever it started is gone with the VM and settles as missing.
            self._save_run(aid, run)
        self._settle_powered_off(pending_summaries=summary_pending)
        return []

    def _power_off(self, unconfirmed):
        """Force the firm's VMs off and prove it; ``FirmError(unconfirmed)`` without proof."""
        self.sandbox.down(force=True)
        if self.sandbox.infrastructure_status()["running"] is not False:
            raise FirmError(unconfirmed)

    def _cleanup_activation(self, db, employee_id):
        row = db.execute(
            "SELECT activation_id,clean_up,cleaned_up_at FROM activations "
            "WHERE employee_id=? AND state='completed' AND next_intent IS NOT NULL "
            "ORDER BY rowid DESC LIMIT 1",
            (employee_id,),
        ).fetchone()
        if row and row["clean_up"] and row["cleaned_up_at"] is None:
            return row["activation_id"]
        return None

    def _clean_up(self, invocation):
        if invocation.context.get("handoff_notes") is None:
            return False
        with self.runtime.store.read() as db:
            return self._cleanup_activation(db, invocation.employee_id) is not None

    def _expired_cleanup_activation(self, db, employee_id):
        activation = db.execute(
            "SELECT a.activation_id,a.state,a.failure_category,a.cleaned_up_at,s.stop_cause "
            "FROM activations AS a "
            "JOIN appointments AS p USING(employee_id) "
            "LEFT JOIN sandbox_runs AS s ON s.activation_id=a.activation_id WHERE a.employee_id=? "
            "AND p.kind='temporary' AND p.remaining_periods=0 AND a.finished_at IS NOT NULL "
            "ORDER BY a.finished_at DESC,a.rowid DESC LIMIT 1",
            (employee_id,),
        ).fetchone()
        if (
            activation
            and activation["cleaned_up_at"] is None
            and activation["stop_cause"] is None
            and (
                activation["state"] == "completed"
                or (
                    activation["state"] == "failed"
                    and activation["failure_category"] in {"unknown", "refusal"}
                )
            )
        ):
            return activation["activation_id"]
        return None

    def _clean_idle_roles(self, inventory):
        now = self.runtime.store.clock()
        busy = {run.role_id for run, info in inventory.values()
                if info.get("running") or info.get("unresolved")}
        with self.runtime.store.read() as db:
            roles = []
            for row in db.execute(
                "SELECT employee_id,employment,handoff_notes FROM roles WHERE "
                "(employment='retired' OR handoff_notes IS NOT NULL OR "
                "(employment='active' AND employee_id IN (SELECT employee_id FROM appointments "
                "WHERE kind='temporary' AND remaining_periods=0))) AND employee_id NOT IN "
                "(SELECT employee_id FROM activations WHERE state IN ('admitted','running')) "
                "ORDER BY rowid"
            ):
                cleanup = (self._cleanup_activation(db, row["employee_id"])
                           if row["handoff_notes"] is not None else None)
                expired = cleanup is None and row["employment"] == "active"
                if expired:
                    cleanup = self._expired_cleanup_activation(db, row["employee_id"])
                if row["employment"] == "retired" or cleanup is not None:
                    roles.append((row["employee_id"], row["employment"] == "retired",
                                  cleanup, expired))
            busy |= {sandbox_role_id(row[0]) for row in db.execute(
                "SELECT employee_id FROM activations WHERE activation_id IN "
                f"({','.join('?' for _ in self._launches)})", tuple(self._launches),
            )}
        if not roles:
            return
        retired = self.sandbox.file_server.retired_roles()
        for employee_id, retiring, cleanup, expired in roles:
            role_id = sandbox_role_id(employee_id)
            if (role_id in busy or now < self._retire_not_before.get(role_id, 0)
                    or (retiring and role_id in retired | self._retired)):
                continue
            try:
                if expired:
                    with self.runtime.store.read() as db:
                        if not db.execute(
                            "SELECT 1 FROM roles JOIN appointments USING(employee_id) "
                            "WHERE employee_id=? AND employment='active' "
                            "AND kind='temporary' AND remaining_periods=0", (employee_id,),
                        ).fetchone():
                            continue
                receipt = self.sandbox.dispose(role_id)
                if retiring:
                    self.sandbox.retire(role_id)
                    self._retired.add(role_id)
                else:
                    with self.runtime.store.transaction() as db:
                        db.execute(
                            "UPDATE activations SET cleaned_up_at=? WHERE activation_id=?",
                            (self.runtime.store.clock(), cleanup),
                        )
                    LOGGER.info("Idle-role cleanup for %s (%s): %s", role_id, cleanup, receipt)
            except (SandboxError, sqlite3.Error):
                LOGGER.warning("Idle-role cleanup failed for %s; retrying in 15 minutes", role_id,
                               exc_info=True)
                self._retire_not_before[role_id] = now + 15 * 60
            return

    def tick(self):
        """One pass of the execution host; whatever fails in it is raised as ``TickFailed``.

        A pass settles each run on its own and always does the firm-wide duties, so
        what one run or one duty raised has not cost the others; the first failure
        then ends the pass as its cause, and the next pass retries.
        """
        self._require_open()
        try:
            return self._tick()
        except Exception as exc:
            raise TickFailed.of(exc) from exc

    def _tick(self):
        if self.runtime.status()["state"] == "stopping":
            return self._hard_stop()
        summary_before = self._summary_runner.pending_launches() if self._summary_runner else set()
        observed = self.sandbox.infrastructure_status()
        if observed.get("state") == "recovery_required" or observed["running"] is None:
            self._infrastructure_state("unknown")
            self._probe_failed = True
            raise FirmError("Sandbox state needs recovery; execution ownership remains unresolved")
        if observed["running"] is False:
            state = self.runtime.status()["state"]
            if state == "stopped":
                return []
            if (
                self._launches
                or summary_before
                or (self._summary_runner and self._summary_runner.pending_launches())
            ):
                raise FirmError(
                    "firm VMs stopped while a launch was in flight; ownership is unresolved"
                )
            self._settle_powered_off()
            if state == "running":
                raise FirmError("firm VMs stopped unexpectedly; restart the execution host")
            return []
        if self._probe_failed:
            self._infrastructure_state("running")
            self._probe_failed = False
        self._harvest_launches()
        # Reconciliation also sweeps expired guest LLM runs before anything else, and
        # frees the Mac lease of each activation it ended before a graceful drain or
        # the next admission.
        inventory = self.reconcile()
        state = self.runtime.status()
        if state["state"] in {"draining", "stopping"}:
            self.runtime.levels.close()
            self.runtime.summary_service.close()
            if not state["active"] and not self._launches and not self._summary_records():
                self.runtime.levels.close(wait=True)
                if self._summary_records():
                    return []
                inventory = self._inventory()
                owned = tuple(
                    inventory[r["run_id"]][0]
                    for r in self._records()
                    if r["run_id"] in inventory
                )
                self.runtime.mac.drain()
                self.sandbox.down(expected_runs=owned)
                if self.sandbox.infrastructure_status()["running"] is not False:
                    raise FirmError("firm VM shutdown is not confirmed")
                with self.runtime.store.transaction() as db:
                    db.execute("UPDATE execution_host SET infrastructure_state='stopped'")
                    self.runtime.settle_stop(db)
            return []
        if state["state"] != "running":
            return []
        self._clean_idle_roles(inventory)
        self._preflight()
        # Pending hire levels run as isolated turns off this thread; admission
        # skips those roles until a decision or the fallback is recorded.
        self.runtime.levels.tick()
        launched = []
        while invocation := self.runtime.admit():
            try:
                role_id, run_id, profile, spec = self._build_launch(invocation)
            except Exception as exc:
                self._launch_setup_failed(invocation, exc)
                continue
            if not self._reserve_launch(invocation, role_id, run_id, profile):
                continue
            self._launches[invocation.activation_id] = self._pool.submit(self.sandbox.start, spec)
            launched.append(invocation)
        return launched

    def _settle_powered_off(self, *, pending_summaries=frozenset()):
        """End every active run of VMs confirmed off, then close the firm's execution.

        The one way a set of runs is settled once power-off is proved, by a hard stop
        or by finding the VMs stopped. Power-off proves each run is gone, so each
        settles as missing on its own, except one whose launch call has not returned:
        it keeps its reservation. While such a launch or a summary launch is pending
        the firm's execution stays open; once none is, activations that never got a
        run are ended and the firm is closed. The closing duties run whatever any run
        raised, GitHub tokens of ended activations are always revoked, and the first
        failure is raised last. Mac leases wait for the next start: releasing one needs
        the Mac.
        """
        failures = []
        settled = not self._launches and not pending_summaries

        def settle_llm_runs():
            with self.runtime.store.transaction() as db:
                self.runtime.llm_service.settle_all(db, reason="cancelled")

        def settle_stop():
            with self.runtime.store.transaction() as db:
                self.runtime.settle_stop(db)

        duties = [
            settle_llm_runs,
            *(
                lambda row=row: self._missing(row)
                for row in self._records(active_only=True)
                if row["activation_id"] not in self._launches
            ),
            self.runtime.levels.close,
            self.runtime.summary_service.close,
        ]
        if self._summary_runner:
            duties.append(
                lambda: self._summary_runner.confirm_host_stop(exclude=pending_summaries)
            )
        duties.append(
            lambda: self.runtime.summary_service.reconcile(
                set(pending_summaries), host_stopped=True
            )
        )
        if settled:
            duties += [
                self._finish_orphans,
                lambda: self._infrastructure_state("stopped"),
                lambda: self.runtime.levels.close(wait=True),
                settle_stop,
            ]
        duties.append(self.runtime.github.settle)
        self._perform(duties, failures)
        self._raise_first(failures)

    def _harvest_launches(self):
        """Take finished launch calls: save each run, or log the failure for reconciliation."""
        for aid, future in list(self._launches.items()):
            if not future.done():
                continue
            del self._launches[aid]
            try:
                run = future.result()
            except SandboxError as exc:
                # A failed sandbox call does not establish that creation/launch failed.
                # The reconciliation below settles the deterministic run ID against a
                # healthy engine. Only the kind is logged: the message may carry secrets.
                LOGGER.warning(
                    "Sandbox launch call for %s failed (%s); reconciling its run",
                    aid,
                    type(exc).__name__,
                )
            else:
                self._save_run(aid, run)

    def _build_launch(self, invocation):
        """Assemble an admitted invocation's launch spec and record its inputs.

        Returns ``(role_id, run_id, profile, spec)``; any exception is a setup failure.
        """
        ensure_runtime_role(
            self.runtime.store,
            self.sandbox.config.root,
            invocation.employee_id,
            files=self.sandbox.file_server,
        )
        role_id, run_id = (
            sandbox_role_id(invocation.employee_id),
            sandbox_run_id(invocation.activation_id),
        )
        layout = self.sandbox.layout(role_id)
        grants = grants_for(self.runtime.store, invocation.employee_id, layout)
        invocation.context["workspace_references"] = grants.references
        with self.runtime.store.read() as db:
            role = self.runtime.store.role(db, invocation.employee_id)
            config = self.runtime.store.config(db)
            session = db.execute(
                "SELECT * FROM provider_sessions WHERE session_id=?",
                (invocation.session_id,),
            ).fetchone()
            binding = self.runtime.accounts.binding(db, invocation.session_id)
        invocation.context["capabilities"] = {
            "mac": self.sandbox.mac is not None,
            "github": bool(config.get("github")),
            "llm": self.runtime.llm_service.enabled_clis(config),
            "llm_max_concurrent": config.get("llm", {}).get("max_concurrent", 2),
        }
        offered = _offered_catalog(self._tool_catalog, invocation.context["capabilities"])
        profile = binding["profile"] if binding else role["execution_profile"]
        if session and session["execution_profile"] != profile:
            raise FirmError("retained conversation cannot silently change providers")
        adapter = self.providers.for_session(invocation.session_id)
        spec = adapter.build_spec(
            RoleLaunchRequest(
                invocation=invocation,
                role_id=role_id,
                run_id=run_id,
                mcp_url=self.mcp_url,
                provider_session_id=session["native_session_id"] if session else None,
                offered_tools=tuple(tool["name"] for tool in offered),
            ),
            layout=layout,
        )
        spec = replace(
            spec,
            organization=grants.organization,
            clean_up=self._clean_up(invocation),
        )
        for settings in (
            self.runtime.github.launch_settings(
                invocation.employee_id,
                activation_url(self.mcp_url).replace("/activation/start", "/github/token"),
            ),
            (
                self.runtime.llm_service.launch_settings(
                    activation_url(self.mcp_url).replace("/activation/start", "/llm")
                )
                if "accounts" in config
                else None
            ),
        ):
            if settings is None:
                continue
            env, secrets, secret_env = settings
            spec = replace(
                spec,
                env={**spec.env, **env},
                secrets={**spec.secrets, **secrets},
                secret_env={**spec.secret_env, **secret_env},
            )
        record_inputs(
            self.runtime.store.path.parent / "inputs",
            invocation.activation_id,
            spec,
            kind="activations",
            metadata={
                "activation_id": invocation.activation_id,
                "employee_id": invocation.employee_id,
                "session_id": invocation.session_id,
                "native_session_id": session["native_session_id"] if session else None,
                "execution_profile": profile,
                "offered_role_tools": offered,
            },
        )
        return role_id, run_id, profile, spec

    def _launch_setup_failed(self, invocation, exc):
        """Return a reservation whose launch could not be built to its wake state.

        A managed role retries on its own; otherwise admission closes and this raises.
        """
        with self.runtime.store.read() as db:
            managed = self.runtime.accounts.binding(db, invocation.session_id) is not None
            released = (
                self.runtime.store.firm(db)["state"] != "running"
                or self.runtime.store.role(db, invocation.employee_id)["employment"] != "active"
            )
        if released:
            # A stop or firing that arrived while the launch was assembled fails the
            # workspace checks, which refuse an inactive employee. It is released as
            # _reserve_launch releases one, never counted as a setup failure.
            self.runtime.finish(invocation.activation_id, "interrupted", category="owner_stop")
            return
        if managed:
            if isinstance(exc, ProviderSetupError):
                # A setup error's code is Firm's own bounded token, never provider
                # text; its category says which shared dependency needs repair.
                code = exc.code
                category = (
                    exc.category
                    if exc.category in {"auth", "config", "transient"}
                    else "config"
                )
            else:
                # Anything else (a full disk, a failed input record) says nothing
                # about a shared account or profile, so it holds none: the role
                # retries within its own bounded budget. Only the kind is logged.
                LOGGER.warning(
                    "Launch setup for %s failed (%s); the role will retry",
                    invocation.activation_id,
                    type(exc).__name__,
                )
                code, category = None, "transient"
            self.runtime.finish(
                invocation.activation_id,
                "interrupted",
                category=category,
                failure=f"setup: {code}" if code else None,
                failure_code=code,
            )
            return
        # Owner/configuration repair is required. Close admission before
        # returning the unlaunched reservation to its durable wake state.
        self.runtime.stop()
        self.runtime.finish(
            invocation.activation_id, "interrupted", category="host_restart"
        )
        # Only Firm's own errors carry owner-facing text; any other
        # exception may hold credential material, so only its kind is named.
        detail = str(exc) if isinstance(exc, FirmError) else type(exc).__name__
        raise FirmError(
            f"provider setup failed ({detail}); firm admission is closed until the "
            "owner corrects the configuration and explicitly restarts it"
        ) from None

    def _reserve_launch(self, invocation, role_id, run_id, profile):
        """Record the launch reservation; False when a stop or firing released it instead."""
        with self.runtime.store.transaction() as db:
            # Stop can arrive while credentials and the launch spec are assembled.
            # No external call has occurred yet, so release this reservation directly.
            if (
                self.runtime.store.firm(db)["state"] != "running"
                or self.runtime.store.role(db, invocation.employee_id)["employment"] != "active"
            ):
                self.runtime.finish(
                    invocation.activation_id, "interrupted", category="owner_stop"
                )
                return False
            db.execute(
                "UPDATE activations SET context_json=? WHERE activation_id=?",
                (encoded(invocation.context), invocation.activation_id),
            )
            self.runtime.mark_launch_attempted(invocation.activation_id)
            db.execute(
                "INSERT INTO sandbox_runs(activation_id,role_id,run_id,execution_profile,"
                "deadline,idle_timeout) VALUES(?,?,?,?,?,?)",
                (
                    invocation.activation_id,
                    role_id,
                    run_id,
                    profile,
                    self.runtime.store.clock() + self.execution_timeout,
                    self.execution_timeout,
                ),
            )
        return True

    def stop(self, force=False):
        """Close admission to drain the firm, or with ``force`` to stop it; ``StopFailed``."""
        try:
            self._require_open()
            return self.runtime.stop(force)
        except Exception as exc:
            raise StopFailed.of(exc) from exc

    def _release(self):
        # Pending launch calls settle before anything they were issued is revoked.
        if self._pool is not None:
            self._pool.shutdown(wait=True)
            self._pool = None
        self.runtime.mac.close()
        # The token endpoint closes with this host; nothing it issued should outlive it.
        self.runtime.github.revoke_all()
        # Offline hiring and messaging return to what they used before this host.
        self._restore_hooks()
        self._summary_runner = None
        if self._host_lock is not None:
            self._host_lock.release()
            self._host_lock = None
        # A reopened dispatcher must not retain another activation's buffered output.
        self._logs.clear()
        self._subscription_events.clear()

    def __exit__(self, exc_type, exc, traceback):
        try:
            self.runtime.levels.close()
            self.runtime.summary_service.close()
            if self._summary_runner:
                self._summary_runner.close()
            self.runtime.levels.close(wait=True)
        finally:
            self._release()
