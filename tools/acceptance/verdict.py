"""The verdict every acceptance check writes: `result.json`, false until the run ended well.

Not itself a check. A check runs its preflight first, so that a refused run leaves no
evidence behind and the same command can be retried, and then opens its evidence
directory with `Verdict`, which writes `"passed": false` before anything else happens:

    with Verdict(args.evidence, CHECKS, root=str(args.root)) as report:
        try:
            ...                                  # the check: report[...] = ..., report.check()
        finally:
            shut_down(report, box, force=True)   # every cleanup step through report.cleanup

The run passes only when the block ends without an exception of any kind, every declared
check passed or was skipped, and every cleanup step succeeded; `"passed": true` is then
the last thing written. Anything else leaves `"passed": false` with what went wrong, and
the process still fails: the block's own exception propagates, an interrupt caught during
cleanup is raised again once the verdict is saved, and any other failure exits with 1.
"""

import json
import threading
from pathlib import Path

from firm_sandbox.host_paths import atomic_write_text

PASS, FAIL, SKIPPED = "PASS", "FAIL", "SKIPPED"
# What the verdict itself writes; a check's own evidence uses other names.
RESERVED = frozenset({"passed", "checks", "error", "cleanup_errors"})


def describe(error):
    """An exception as evidence: its type and message, bounded."""
    return f"{type(error).__name__}: {error}"[:2000]


class Verdict:
    """One run's `result.json`: evidence fields, declared checks and the verdict.

    Creating it creates the evidence directory (owner-only; an existing one is refused
    unless `exist_ok`) and saves `"passed": false`. Every change is saved at once, each
    save replacing the file whole, so the file on disk is never a partial document and
    never says `true` before the run has ended well. Steps a check runs in parallel
    threads may share it: each change is made and saved under one lock.
    """

    def __init__(self, evidence, checks=(), *, exist_ok=False, **fields):
        refused = RESERVED.intersection(fields)
        if refused:
            raise KeyError(f"Reserved verdict fields: {sorted(refused)}")
        self.evidence = Path(evidence)
        self.path = self.evidence / "result.json"
        self.names = tuple(checks)
        self.passed = False
        self._interrupt = None
        self._lock = threading.RLock()
        self._value = {**fields, "passed": False}
        if self.names:
            self._value["checks"] = {}
        self.evidence.mkdir(mode=0o700, parents=True, exist_ok=exist_ok)
        self.save()

    def save(self):
        with self._lock:
            atomic_write_text(self.path, json.dumps(self._value, indent=2) + "\n")

    # ---- evidence ------------------------------------------------------------------

    def __getitem__(self, name):
        return self._value[name]

    def __contains__(self, name):
        return name in self._value

    def get(self, name, default=None):
        return self._value.get(name, default)

    def __repr__(self):
        return f"Verdict({self._value!r})"

    def __setitem__(self, name, value):
        self.update({name: value})

    def update(self, values=(), /, **fields):
        values = {**dict(values), **fields}
        refused = RESERVED.intersection(values)
        if refused:
            raise KeyError(f"Reserved verdict fields: {sorted(refused)}")
        with self._lock:
            self._value.update(values)
            self.save()

    # ---- declared checks -----------------------------------------------------------

    def _record(self, name, status, evidence):
        if name not in self.names:
            raise KeyError(f"Undeclared check: {name}")
        with self._lock:
            self._value["checks"][name] = {"status": status, **(evidence or {})}
            self.save()
        print(f"{status} {name}", flush=True)

    def check(self, name, passed, evidence=None):
        self._record(name, PASS if passed else FAIL, evidence)
        return bool(passed)

    def skip(self, name, reason):
        self._record(name, SKIPPED, {"reason": reason})

    def attempt(self, name, step):
        """Run `step`, which returns `(passed, evidence)`; an exception is this check's FAIL."""
        try:
            passed, evidence = step()
        except Exception as error:
            return self.check(name, False, {"error": describe(error)})
        return self.check(name, passed, evidence)

    # ---- cleanup and the verdict ---------------------------------------------------

    def cleanup(self, name, step, *args, **kwargs):
        """Run one cleanup step now; its failure, of any kind, fails the verdict.

        The failure is recorded and the caller goes on to its next step, so every step
        is attempted and none hides the check's own failure. An interrupt is raised
        again when the verdict has been saved. Returns the step's result, or None.
        """
        try:
            return step(*args, **kwargs)
        except BaseException as error:
            with self._lock:
                self._value.setdefault("cleanup_errors", []).append(f"{name}: {describe(error)}")
                self.save()
                if not isinstance(error, Exception) and self._interrupt is None:
                    self._interrupt = error
            return None

    def __enter__(self):
        return self

    def __exit__(self, kind, error, traceback):
        for name in self.names:
            if name not in self._value["checks"]:
                self.check(name, False, {"reason": "Not reached"})
        if error is not None:
            self._value["error"] = describe(error)
        self.passed = (
            error is None
            and self._interrupt is None
            and "cleanup_errors" not in self._value
            and all(row["status"] != FAIL for row in self._value.get("checks", {}).values())
        )
        self._value["passed"] = self.passed
        self.save()
        print(f"{'PASS' if self.passed else 'FAIL'} {self.path}", flush=True)
        if error is not None:
            return False
        if self._interrupt is not None:
            raise self._interrupt
        if not self.passed:
            raise SystemExit(1)
        return False


def shut_down(report, box, *, force=False, name="stop VMs"):
    """Stop the firm's VMs as the cleanup step `name`; the verdict fails unless both stop.

    A graceful stop that fails is followed by a forced one, and still fails the verdict.
    """

    def stop():
        try:
            box.down(force=force)
        except Exception:
            if not force:
                box.down(force=True)
            raise
        state = box.state()
        if state != "stopped":
            raise RuntimeError(f"The VMs are {state} after cleanup")

    report.cleanup(name, stop)
