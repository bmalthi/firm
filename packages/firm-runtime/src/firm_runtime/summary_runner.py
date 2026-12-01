"""The sandbox runner for isolated summary and LLM turns: start, bounded wait, confirmed stop."""

from __future__ import annotations

import subprocess
import threading
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from typing import Any

from .errors import FirmError
from .summaries import (
    SummaryLaunch,
    SummaryTimedOut,
    SummaryUnavailable,
    check_prompt_size,
    summary_role_id,
)

MAX_SUMMARY_LOG_BYTES = 256 * 1024


@dataclass
class _SummaryHandle:
    request: SummaryLaunch
    result: Future = field(default_factory=Future)
    cancel: threading.Event = field(default_factory=threading.Event)
    run: Any = None
    launch_pending: bool = True
    exit_confirmed: bool = False


class SandboxSummaryRunner:
    """Bound the caller's wait while retaining unresolved external execution.

    Container creation and log streaming can block independently of provider work.
    Each admitted summary gets one sandbox thread. A timeout cancels it without
    pretending that its container exited. The dispatcher reconciles the same run
    IDs and retains pending launches through host shutdown.
    """

    def __init__(self, sandbox, build_spec, parse_output, *, start_allowed=None, start_url=None):
        self.sandbox = sandbox
        self.build_spec = build_spec
        self.parse_output = parse_output
        self.start_allowed = start_allowed
        self.start_url = start_url
        self._handles: dict[str, _SummaryHandle] = {}
        self._maintenance: dict[tuple[str, str], threading.Thread] = {}
        self._retired: set[str] = set()
        self._lock = threading.RLock()

    def start(self, request: SummaryLaunch):
        if request.tools_enabled or request.workspace_grants or request.mcp_url is not None:
            raise ValueError("summary runs cannot receive tools, workspaces, or MCP authority")
        check_prompt_size(request.prompt, request.max_input_bytes)
        handle = _SummaryHandle(replace(request, start_url=self.start_url))
        with self._lock:
            self._handles[request.run_id] = handle
            threading.Thread(
                target=self._execute, args=(handle,), daemon=True, name="firm-summary"
            ).start()
        return handle

    def _execute(self, handle):
        attempted = False
        try:
            request = handle.request
            if handle.cancel.is_set() or (
                self.start_allowed is not None and not self.start_allowed()
            ):
                raise SummaryUnavailable("summary admission is closed")
            spec = self.build_spec(request)
            if request.stateless_slot is not None and (
                not spec.stateless
                or spec.role_id != summary_role_id(request.run_id, request.stateless_slot)
            ):
                raise ValueError("summary RunSpec must use its reserved stateless slot")
            if spec.organization is not None:
                raise ValueError("summary RunSpec cannot grant organization authority")
            if "FIRM_ACTIVATION_TOKEN" in spec.env or "FIRM_ACTIVATION_TOKEN" in spec.secret_env:
                raise ValueError("summary RunSpec cannot receive activation authority")
            if handle.cancel.is_set():
                raise SummaryTimedOut
            attempted = True
            run = None
            try:
                run = self.sandbox.start(spec)
            finally:
                with self._lock:
                    handle.run = run
                    handle.launch_pending = False
            if handle.cancel.is_set():
                raise SummaryTimedOut
            logs = bytearray()
            stream = self.sandbox.follow(run)
            try:
                for chunk in stream:
                    if handle.cancel.is_set():
                        raise SummaryTimedOut
                    if len(logs) + len(chunk) > MAX_SUMMARY_LOG_BYTES:
                        raise SummaryUnavailable("output_limit")
                    logs.extend(chunk)
            finally:
                stream.close()
            status = self.sandbox.status(run)
            if status["running"] or status.get("unresolved"):
                raise SummaryUnavailable("provider_exit_unconfirmed")
            with self._lock:
                handle.exit_confirmed = True
            output = self.parse_output(request, bytes(logs), status["exit_code"])
            handle.result.set_result(output)
        except BaseException as exc:
            if not attempted:
                with self._lock:
                    handle.exit_confirmed = True
            handle.result.set_exception(exc)
        finally:
            with self._lock:
                handle.launch_pending = False
                run, confirmed = handle.run, handle.exit_confirmed
            if run is not None:
                if confirmed:
                    self._maintain("retire", run)
                else:
                    self.stop(handle)

    def _maintain(self, action, run):
        """Keep cancellation/cleanup off the request and host-power-off paths."""
        if action == "retire" and run.role_id.startswith("s-slot-"):
            # The guest wipes before publishing resolved exit. The account remains
            # reusable; retiring it could race the next call using the same slot.
            return
        key = (action, run.run_id)
        with self._lock:
            if key in self._maintenance:
                return
            # Completed journals remain in inventory for a week. Retire each only
            # once per host, and drain a restart's backlog one at a time; the next
            # reconciliation retries anything deferred or failed. Stops are independent.
            if action == "retire" and (
                run.run_id in self._retired
                or any(pending == "retire" for pending, _ in self._maintenance)
            ):
                return

            def perform():
                try:
                    if action == "stop":
                        status = self.sandbox.stop(run)
                        if not status["running"] and not status.get("unresolved"):
                            with self._lock:
                                handle = self._handles.get(run.run_id)
                                if handle:
                                    handle.exit_confirmed = True
                                settled = handle is None or (
                                    not handle.launch_pending and handle.result.done()
                                )
                            if settled:
                                self._maintain("retire", run)
                    else:
                        self.sandbox.retire(run.role_id)
                        with self._lock:
                            self._retired.add(run.run_id)
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                    # A later healthy inventory retries incomplete cleanup.
                    pass
                finally:
                    with self._lock:
                        self._maintenance.pop(key, None)

            thread = threading.Thread(target=perform, daemon=True, name=f"summary-{action}")
            self._maintenance[key] = thread
            thread.start()

    def wait(self, handle, timeout: float):
        try:
            return handle.result.result(timeout=timeout)
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            raise SummaryTimedOut from exc

    def stop(self, handle) -> bool:
        handle.cancel.set()
        with self._lock:
            run, confirmed = handle.run, handle.exit_confirmed
        if run is not None and not confirmed:
            self._maintain("stop", run)
        with self._lock:
            return handle.exit_confirmed and not handle.launch_pending

    def cancel_all(self):
        with self._lock:
            handles = tuple(self._handles.values())
        for handle in handles:
            self.stop(handle)

    def close(self):
        self.cancel_all()
        with self._lock:
            pending = [handle for handle in self._handles.values() if handle.launch_pending]
        for handle in pending:
            try:
                handle.result.result()
            except BaseException:
                pass

    def pending_launches(self) -> set[str]:
        with self._lock:
            return {key for key, value in self._handles.items() if value.launch_pending}

    def confirm_host_stop(self, *, exclude=frozenset()) -> set[str]:
        """Host-off proves process death, but pooled homes still need guest cleanup."""
        with self._lock:
            pending = self.pending_launches() | set(exclude)
            for key, handle in self._handles.items():
                handle.cancel.set()
                if key not in pending and handle.request.stateless_slot is None:
                    handle.exit_confirmed = True
            return pending

    def reconcile(
        self, inventory, records, *, now: float, stopping=False, protected=()
    ) -> set[str]:
        """``inventory`` carries each run's status from the same healthy fetch the
        dispatcher already reconciled against, so absence from it is already
        confirmed and no per-run status call is needed to double-check it.
        """
        active = self.pending_launches()
        for row in records:
            entry = inventory.get(row["run_id"])
            if entry is None:
                with self._lock:
                    handle = self._handles.get(row["run_id"])
                    if (
                        handle
                        and handle.result.done()
                        and not handle.launch_pending
                        and row["run_id"] not in protected
                    ):
                        handle.exit_confirmed = True
                continue
            run, status = entry
            if run.role_id != summary_role_id(row["run_id"], row["stateless_slot"]):
                raise FirmError("summary sandbox identity does not match its reservation")
            if status["running"] or status.get("unresolved"):
                active.add(run.run_id)
                with self._lock:
                    handle = self._handles.get(run.run_id)
                if (status.get("unresolved") or stopping or row["deadline"] <= now
                        or handle is None or handle.cancel.is_set()):
                    self._maintain("stop", run)
            else:
                with self._lock:
                    handle = self._handles.get(run.run_id)
                    if handle:
                        handle.exit_confirmed = True
                # The collector still needs logs until its result is ready.
                if handle is None or handle.result.done():
                    self._maintain("retire", run)
        with self._lock:
            for key, handle in tuple(self._handles.items()):
                if key not in active and handle.result.done() and handle.exit_confirmed:
                    del self._handles[key]
        return active
