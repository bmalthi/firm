"""Offline simulation of the runtime contract: an in-memory executor and dispatcher.

This executor has no child processes or provider sessions. A production adapter must
supply process reconciliation and confirmed termination before using these transitions.
"""

from dataclasses import dataclass

from firm_runtime.errors import FirmError
from firm_runtime.provider_contract import Invocation
from firm_runtime.runtime import Runtime
from firm_sandbox.firm_paths import HOST_LOCK
from firm_sandbox.locking import LockBusy, hold


@dataclass(frozen=True)
class Exit:
    outcome: str = "completed"
    failure: str | None = None
    category: str = "unknown"
    retry_after: float | None = None


class ControlledExecutor:
    def __init__(self):
        self.running: dict[str, Invocation] = {}
        self.exits: dict[str, Exit] = {}

    def launch(self, invocation: Invocation) -> None:
        self.running[invocation.activation_id] = invocation

    def complete(self, activation_id: str, result: Exit | None = None) -> None:
        if activation_id not in self.running:
            raise FirmError("controlled execution is not running")
        del self.running[activation_id]
        self.exits[activation_id] = result or Exit()

    def terminate(self, activation_id: str) -> None:
        # There is no external process: removing the invocation confirms its exit.
        self.running.pop(activation_id, None)
        self.exits.pop(activation_id, None)


class SimulationDispatcher:
    """An execution host of the firm whose store ``runtime`` holds; all execution is offline.

    It holds the firm's one host lock (``HOST_LOCK`` in its ``locks/``) for its whole
    life, as ``SandboxDispatcher`` does, so a real host, an export or a removal meets it.
    Scratch state is no firm's and has no host.
    """

    def __init__(self, runtime: Runtime, executor: ControlledExecutor):
        self.runtime = runtime
        self.executor = executor
        self._lock = None

    def __enter__(self):
        if self._lock is not None:
            raise FirmError("dispatcher is already open")
        firm = self.runtime.store.directory
        if firm is None:
            raise FirmError("an execution host serves a firm's store, not scratch state")
        try:
            self._lock = hold(firm.locks, HOST_LOCK, timeout=0)
        except LockBusy:
            raise FirmError("another execution host owns this firm") from None
        try:
            # Controlled executions cannot survive their host; terminate any same-instance
            # handles before reconciling the durable reservations left by an earlier host.
            for activation in self.runtime.status()["active"]:
                aid = activation["activation_id"]
                self.executor.terminate(aid)
                intentional = self.runtime.status()["state"] == "stopping"
                self.runtime.finish(
                    aid, "interrupted", category="owner_stop" if intentional else "host_restart"
                )
        except BaseException:
            self._release()
            raise
        return self

    def _require_open(self):
        if self._lock is None:
            raise FirmError("dispatcher must own the firm before controlling execution")

    def tick(self) -> list[Invocation]:
        self._require_open()
        for aid, result in list(self.executor.exits.items()):
            self.runtime.finish(
                aid,
                result.outcome,
                failure=result.failure,
                category=result.category,
                retry_after=result.retry_after,
            )
            del self.executor.exits[aid]
        launched = []
        # Controlled execution decides pending hire levels inline before admission.
        self.runtime.levels.tick(background=False)
        while invocation := self.runtime.admit():
            # Serialize the final admission gate check with launch. Controlled launch is
            # immediate; a provider adapter needs explicit in-flight launch cancellation.
            with self.runtime.store.transaction():
                try:
                    self.runtime.mark_started(invocation.activation_id)
                except FirmError:
                    self.runtime.finish(
                        invocation.activation_id, "interrupted", category="owner_stop"
                    )
                    continue
                self.executor.launch(invocation)
            launched.append(invocation)
        return launched

    def stop(self, force: bool = False) -> dict:
        self._require_open()
        self.runtime.stop(force)
        if force:
            for activation in self.runtime.status()["active"]:
                aid = activation["activation_id"]
                # Completed executions retain their successful handoff, even if the
                # dispatcher has not yet collected the completion when stop arrives.
                result = self.executor.exits.pop(aid, None)
                if result is not None:
                    self.runtime.finish(
                        aid,
                        result.outcome,
                        failure=result.failure,
                        category=result.category,
                        retry_after=result.retry_after,
                    )
                else:
                    self.executor.terminate(aid)
                    self.runtime.finish(aid, "interrupted", category="owner_stop")
        return self.runtime.status()

    def _release(self):
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    def __exit__(self, exc_type, exc, traceback):
        try:
            self.stop(force=True)
        finally:
            self._release()
